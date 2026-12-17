"""Shared NASA replay and isolated model loader for Factory Lab and offline trials."""
import json
import math
import shutil
import statistics
from pathlib import Path
from .delivery import inspect_release
from .pilot import PilotEngine

HERE = Path(__file__).resolve().parent
WEB = HERE.parents[1] / "web"
PROCESS = "mct_nasa"
CHANNELS = ("smcAC", "smcDC", "vib_table", "vib_spindle", "AE_table", "AE_spindle")
LIMIT = json.loads((HERE.parent/"profiles/evaluation_labels.json").read_text(encoding="utf8"))["nasa"]["threshold"]

def load_engine(state, scratch):
    """Only pin the verified release. Never copy field data, tokens or learning state."""
    release, manifest, routes, _ = inspect_release(state)
    if PROCESS not in routes or tuple(routes[PROCESS]["feature_columns"]) != CHANNELS:
        raise ValueError("MCT six-channel contract required")
    scratch.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(state/"pilot-active.json", scratch/"pilot-active.json")
    engine = PilotEngine(scratch)
    if engine.release.resolve() != release or engine.manifest != manifest:
        raise ValueError("Release changed. Restart the lab.")
    return engine



def measurement(value):
    if value is None or value == "":
        return None
    v = float(value)
    if not math.isfinite(v) or not 0 <= v <= 1e6:
        raise ValueError("음수, 비정상 크기 또는 무한대 측정값입니다.")
    return v



def replay():
    data = json.loads((WEB/"data/demo.json").read_text(encoding="utf8"))["mach"]
    records = []
    for r in data["runs"]:
        records.append(dict(ref=f"{r['tool']}-{r['run']}", lot="NASA-"+r["tool"], tool=r["tool"],
                            minute=r["minute"], vb=r["vb"],
                            sensors={k: None if r["bad"] else measurement(r["s"].get(k)) for k in CHANNELS}))
    return records



def summarize(rows):
    counts = dict(tp=0, fp=0, tn=0, fn=0, unknown=0, unlabelled=0, alerts=0,
                  replacements=0, checks=0, over=0, rows=len(rows))
    first, crossings, leads = {}, set(), []
    for r in rows:
        a, v, tool = r["alert"], r["vb"], r["tool"]
        counts["replacements"] += int(r.get("replace", False))
        counts["checks"] += int(r.get("inspect", False))
        counts["alerts"] += int(a is True)
        if a is True:
            first.setdefault(tool, r["minute"])
        if v is not None and v >= LIMIT:
            counts["over"] += 1
            if tool not in crossings:
                if tool in first:
                    leads.append(round(r["minute"]-first[tool], 3))
                crossings.add(tool)
        if a is None:
            counts["unknown"] += 1
        elif v is None:
            counts["unlabelled"] += 1
        else:
            counts[("t" if a == (v >= LIMIT) else "f")+("p" if a else "n")] += 1
    counts.update(lead=statistics.median(leads) if leads else None, lead_tools=len(leads),
                  crossed=len(crossings))
    return counts
