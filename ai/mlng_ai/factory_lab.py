"""Isolated MCT discrete-event experiment. No controller or production writes."""
import argparse
import csv
import io
import json
import math
import random
import secrets
import tempfile
import threading
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .mct_benchmark import HERE, WEB, PROCESS, CHANNELS, LIMIT, load_engine, measurement, replay, summarize
from .mct_watch import annotate

COLUMNS = ("cycle_id", "lot_id", "tool", "minute", *CHANNELS, "vb")
MODES = ("standard", "wear", "drift", "offline", "nasa", "csv")
DEFAULT = dict(mode="wear", seed=42, interval=12, maximum=12, jobs=72)
RANGES = {"seed": (0, 999999), "interval": (2, 40), "maximum": (2, 48), "jobs": (12, 96)}


def validate(config):
    if not isinstance(config, dict) or set(config) - set(DEFAULT):
        raise ValueError("설정 항목을 확인하세요.")
    c = {**DEFAULT, **config}
    if c["mode"] not in MODES:
        raise ValueError("지원하지 않는 시나리오입니다.")
    for k, (lo, hi) in RANGES.items():
        if type(c[k]) is not int or not lo <= c[k] <= hi:
            raise ValueError(f"{k} 범위는 {lo}~{hi} 정수입니다.")
    return c


def parse_csv(text):
    if not isinstance(text, str):
        raise ValueError("UTF-8 CSV가 필요합니다.")
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")), strict=True)
    if tuple(reader.fieldnames or ()) != COLUMNS:
        raise ValueError("제공된 CSV 양식의 열 순서를 확인하세요.")
    seen, records = set(), []
    for i, r in enumerate(reader, 2):
        if None in r or None in r.values() or any(not r[k].strip() or len(r[k]) > 80 for k in COLUMNS[:3]):
            raise ValueError(f"{i}행 열 수 또는 식별자 오류")
        if len(records) >= 1000 or r["cycle_id"] in seen:
            raise ValueError("중복 작업 ID 또는 1,000건 초과")
        seen.add(r["cycle_id"])
        minute = measurement(r["minute"])
        if minute is None or (records and minute <= records[-1]["minute"]):
            raise ValueError(f"{i}행은 이전 작업보다 늦은 누적 분이 필요합니다.")
        records.append(dict(ref=r["cycle_id"], lot=r["lot_id"], tool=r["tool"], minute=minute,
                            vb=measurement(r["vb"]), sensors={k: measurement(r[k]) for k in CHANNELS}))
    if not records:
        raise ValueError("작업 행이 없습니다.")
    return records


def score(engine, records):
    valid = []
    for r in records:
        r.update(alert=None, score=None, top=[])
        if all(r["sensors"].get(k) is not None for k in CHANNELS):
            valid.append(r)
    for at in range(0, len(valid), 100):
        part = valid[at:at+100]
        result = engine.predict(PROCESS, [r["sensors"] for r in part])
        for r, pred in zip(part, result["rows"], strict=True):
            if type(pred.get("alert")) is not bool or not math.isfinite(pred["p"]):
                raise ValueError("등록 엔진의 경보 판정이 비활성 상태입니다.")
            r.update(alert=pred["alert"], score=pred["p"], top=pred["top"])


def simulate(engine, c, donors, assisted, decisions=None):
    decisions = decisions or {}
    # Common random numbers per job across policies. No wear/labels in the model request.
    rng = random.Random(c["seed"])
    draws = [(rng.uniform(.72, 1.28), rng.random(),
              [rng.uniform(.94, 1.06) for _ in CHANNELS]) for _ in range(c["jobs"])]
    rows, elapsed, serial = [], 0, 0
    while len(rows) < c["jobs"]:
        serial += 1
        vb, batch = 0., []
        for age in range(1, min(c["maximum"] if assisted else c["interval"], c["jobs"]-len(rows))+1):
            i = len(rows)+age
            wear, choice, jitter = draws[i-1]
            vb += .014*wear*(1.9 if c["mode"] == "wear" and i > c["jobs"]//3 else 1)
            # Resample entire observed vectors from nearby wear values, retaining channel covariance.
            nearest = sorted(donors, key=lambda d: abs(d["vb"]-vb))[:8]
            donor = nearest[int(choice*len(nearest))]
            sensors = {k: round(donor["sensors"][k]*j, 5) for k, j in zip(CHANNELS, jitter)}
            if c["mode"] == "drift" and i > c["jobs"]//3:
                sensors["smcDC"] *= 1.55
            if c["mode"] == "offline" and c["jobs"]//3 < i <= c["jobs"]//3+4:
                sensors["vib_spindle"] = None
            batch.append(dict(ref=f"OP-{i:03}", lot=f"SIM-{(i-1)//12+1:02}", tool=f"T{serial:02}",
                              age=age, vb=round(vb, 6), sensors=sensors, donor=donor["ref"]))
        score(engine,batch)
        for r in batch:
            elapsed += 5
            check = assisted and r["alert"] is not False
            # Perfect inspection is a scenario assumption only; decisions affect the next cut.
            due = r["age"] >= (c["maximum"] if assisted else c["interval"])
            replace = due or (check and r["vb"] >= LIMIT)
            r.update(inspect=check, replace=replace, minute=elapsed,
                     action="limit" if due else "change" if replace else "check" if check else "continue")
            choice = decisions.get(r["ref"])
            if choice:
                if due or not check or choice not in ("replace", "defer"):
                    raise ValueError("점검 시점에만 모의 결정을 바꿀 수 있습니다.")
                replace = choice == "replace"
                r.update(action=choice, replace=replace)
            elapsed += 2*int(check)+8*int(replace)
            rows.append(r)
            if replace:
                break
    return rows


def donors_with_wear():
    return [r for r in replay() if r["vb"] is not None and None not in r["sensors"].values()]


def experiment(engine, config, text=""):
    c = validate(config)
    scenario = c["mode"] not in ("csv","nasa")
    baseline = None
    if scenario:
        donors = donors_with_wear()
        baseline = simulate(engine,c,donors,False)
        rows = simulate(engine,c,donors,True)
    else:
        rows = parse_csv(text) if c["mode"]=="csv" else replay()
        score(engine,rows)
    contract = engine.contract(PROCESS)
    annotate(rows)
    uid = secrets.token_hex(8)
    for i,r in enumerate(rows):
        r["event"] = f"lab-{uid}-{i}"
    return dict(id=uid, config=c, simulated=scenario, source=c["mode"], field_validated=False,
                created=datetime.now(timezone.utc).isoformat(), release=contract["release"],
                model_sha256=engine.router.routes()[PROCESS]["sha256"], wear_limit=LIMIT,
                threshold=contract["capability"]["validation"]["threshold"],
                rows=rows, metrics=summarize(rows), baseline=baseline,
                fixed=summarize(baseline) if baseline else None)


class Lab:
    """One local simulation session. No production endpoint or arbitrary database writes."""
    def __init__(self, engine):
        self.engine = engine
        self.events = {}
        self.current = None
        self.last_review = None
        self.lock = threading.Lock()

    def handle(self, path, body):
        if not isinstance(body, dict):
            raise ValueError("요청 형식 오류")
        with self.lock:
            if path == "/api/run":
                result = experiment(self.engine, body.get("config", {}), body.get("csv", ""))
                self.current = result
                self.last_review = None
                self.reviewed_through = -1
                self.decisions = {}
                self.events = {r["event"]: r for r in result["rows"]}
                return result
            row = self.events.get(body.get("cycle_id" if path == "/api/cycle" else "event_id"))
            if not row or row["alert"] is None:
                raise ValueError("현재 실험에서 분석 가능한 작업을 선택하세요.")
            if path == "/api/cycle":
                result = self.engine.submit(dict(cycle_id=row["event"],lot_id=row["lot"],demo=True,
                    process=PROCESS, rows=[row["sensors"]],
                    context=dict(machine_id="LAB-MCT-01",part_number="LAB",program="LAB-01")))
                pred = result["rows"][0]
                if pred["alert"] != row["alert"] or not math.isclose(pred["p"], row["score"], abs_tol=1e-8):
                    raise ValueError("모델이 변경되었습니다. 실험을 다시 실행하세요.")
                result["mct_watch"]=row["watch"]
                return result
            if path == "/api/review":
                reply = self.engine.review(row["event"],body.get("action"),body.get("actor"),body.get("note",""))
                index = list(self.events).index(row["event"])
                self.reviewed_through = max(self.reviewed_through, index)
                self.last_review = (index, reply["review_id"])
                return dict(reply, created=datetime.now(timezone.utc).isoformat(),
                            actor=body.get("actor"), note=body.get("note",""))
            if path == "/api/decision":
                index = list(self.events).index(row["event"])
                choice = body.get("choice")
                if (not self.current["simulated"] or row["alert"] is not True
                        or self.last_review != (index, body.get("review_id"))
                        or index < self.reviewed_through or row["ref"] in self.decisions
                        or choice not in ("replace", "defer")):
                    raise ValueError("현재 경보의 조사 기록을 확인하세요. 이미 결정한 작업은 변경할 수 없습니다.")
                # Rebuild using the original draws. Retire future event IDs to avoid stale widget results.
                decisions = {**self.decisions, row["ref"]: choice}
                rows = simulate(self.engine, self.current["config"], donors_with_wear(), True, decisions)
                annotate(rows)
                uid = secrets.token_hex(8)
                for i, r in enumerate(rows):
                    r["event"] = self.current["rows"][i]["event"] if i <= index else f"lab-{uid}-{i}"
                self.decisions = decisions
                self.events = {r["event"]: r for r in rows}
                self.current.setdefault("automatic_metrics", self.current["metrics"])
                self.current.setdefault("decisions", []).append(dict(event_id=row["event"], ref=row["ref"],
                    review_id=body["review_id"], choice=choice, created=datetime.now(timezone.utc).isoformat()))
                self.current.update(rows=rows, metrics=summarize(rows))
                return self.current
            raise ValueError("알 수 없는 요청")


def handler(lab, token, state=None):
    pricefile=Path(state or HERE.parent/"state")/"factory-prices.json"
    config=json.loads(pricefile.read_text(encoding="utf-8-sig")) if pricefile.is_file() else {}
    price_values=[config.get(key,0) for key in ("setup","annual","supply")]
    if any(type(n) is not int or not 0<=n<=10**9 for n in price_values):
        raise ValueError("Invalid local price assumptions")
    prices=",".join(map(str,price_values)).encode("ascii")
    assets = {"/trial.json": (WEB.parent/"factory-lab"/"trial.json","application/json"),"/": (HERE/"factory_lab.html","text/html"),
              "/lab.js": (HERE/"factory_lab.js","text/javascript"),
              "/lab.css": (HERE/"factory_lab.css","text/css"),
              "/milg-widget.js": (WEB/"milg-widget.js","text/javascript")}

    for suffix, mime in (("html", "text/html"), ("js", "text/javascript"),
                         ("css", "text/css"), ("json", "application/json")):
        filename = "study." + suffix
        assets["/" + filename] = (WEB.parent / "factory-lab" / filename, mime)

    class Handler(BaseHTTPRequestHandler):
        def reply(self, code, data, kind="application/json"):
            if not isinstance(data,bytes):
                data=json.dumps(data,allow_nan=False,ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type",kind+"; charset=utf-8")
            self.send_header("Cache-Control","no-store")
            self.send_header("Content-Length",str(len(data)))
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("Content-Security-Policy","default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(data)

        def valid_host(self):
            return self.headers.get("Host")==f"127.0.0.1:{self.server.server_port}"

        def do_GET(self):
            if not self.valid_host() or self.path not in assets:
                return self.reply(404,{})
            file, kind = assets[self.path]
            data=file.read_bytes()
            if self.path=="/":
                data=data.replace(b"__LAB_KEY__",token.encode()).replace(b"__PRICES__",prices)
            self.reply(200,data,kind)

        def do_POST(self):
            if (not self.valid_host() or self.headers.get("Origin")!="http://"+self.headers["Host"]
                    or not secrets.compare_digest(self.headers.get("Authorization","").encode(),("Bearer "+token).encode())):
                return self.reply(403,{"error":"실험실 페이지를 다시 열어 주세요."})
            try:
                size=int(self.headers.get("Content-Length",0))
                if not 1<=size<=1500000:
                    raise ValueError("입력 크기는 1.5MB 이하여야 합니다.")
                body=json.loads(self.rfile.read(size))
                self.reply(200,lab.handle(self.path,body))
            except (ValueError,TypeError,csv.Error,KeyError) as e:
                self.reply(400,{"error":str(e)[:180]})
            except Exception:
                self.reply(500,{"error":"엔진 실행 실패. 모델 등록 상태를 확인하세요."})

        def log_message(self,*args):
            pass
    return Handler


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--state",type=Path,default=HERE.parent/"state")
    parser.add_argument("--port",type=int,default=None)
    parser.add_argument("--open",action="store_true")
    parser.add_argument("--benchmark",type=Path)
    args=parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="milg-lab-") as scratch:
        engine=load_engine(args.state.resolve(),Path(scratch))
        if args.benchmark:
            runs=[]
            for mode in MODES[:4]:
                for seed in range(42,52):
                    for maximum in (12,20):
                        r=experiment(engine,dict(mode=mode,seed=seed,maximum=maximum))
                        runs.append({k:r[k] for k in ("config","metrics","fixed","model_sha256","threshold")})
            args.benchmark.write_text(json.dumps(runs,indent=2),encoding="utf8")
            return
        experiment(engine,{"jobs":12})
        serve=handler(Lab(engine),secrets.token_hex(32),args.state)
        try:
            listener=ThreadingHTTPServer(("127.0.0.1",8797 if args.port is None else args.port),serve)
        except OSError:
            if args.port is not None:
                raise
            listener=ThreadingHTTPServer(("127.0.0.1",0),serve)
        with listener as server:
            url=f"http://127.0.0.1:{server.server_port}/"
            print("MILG Factory Lab",url,flush=True)
            if args.open:
                webbrowser.open(url)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__=="__main__":
    main()
