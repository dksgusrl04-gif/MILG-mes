"""MCT transfer trial. Offline, no field writes or threshold fitting on evaluation tools."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import tempfile
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.io import loadmat
from scipy.special import expit, logit
from sklearn.linear_model import Ridge
from threadpoolctl import threadpool_limits

from .mct import nasa_table, stiehl_table
from .mct_benchmark import CHANNELS, WEB, load_engine
from .mct_trial import CHECK, GATE, MISS, assess, dataset, fit, gate, probability
from .pilot import write_json

ST_SIGNALS = ["torque_spindle_rms", "force_x_rms", "force_y_rms", "force_z_rms"]
CONFIG = {
    "anchor_cycles": 20,
    "smoothing": 15,
    "alpha": 0.25,
    "max_fpr": 0.05,
    "release": GATE,
    "cost_miss": MISS,
    "cost_inspection": CHECK,
}


def relative(x, life):
    """Per-tool, past-and-present only. No division by the eventual tool lifetime."""
    x = np.asarray(x, float)
    life = np.asarray(life)
    if x.ndim != 2 or len(x) != len(life):
        raise ValueError("Mismatched signals and tool IDs")
    if not np.isfinite(x).all() or (x < 0).any():
        raise ValueError("Valid RMS required")
    out = np.zeros((len(life), x.shape[1] * 2))
    for tool in np.unique(life):
        ix = np.flatnonzero(life == tool)
        log = np.log(x[ix] + 1e-8)
        # Prefix is for anchoring, never trained as 'known normal'.
        w = CONFIG["anchor_cycles"]
        if len(ix) <= w:
            continue
        anchor = np.median(log[:w], axis=0)
        delta = log - anchor
        avg = pd.DataFrame(delta).rolling(CONFIG["smoothing"], min_periods=1).median().to_numpy()
        out[ix[w:]] = np.hstack([avg[w:], avg[w:] - avg[:-w]])
    return out


def cut(y, scores, max_fpr):
    if not 0 <= max_fpr < 1 or not np.isfinite(scores).all():
        raise ValueError("Invalid calibration")
    normal = scores[y == 0]
    if not len(normal):
        raise ValueError("No validation normals")
    # Strict >. A normal score tie remains on the non-alert side.
    k = int(max_fpr * len(normal))
    return float(np.sort(normal)[-1 - k])


def select(truth, candidates, allowed):
    def quality(item):
        name, s = item
        t = cut(truth, s, allowed)
        m = assess(truth, s, t)
        return (m["loss"], m["fp"], -(m["auc"] or 0), name)

    name, s = min(candidates.items(), key=quality)
    return name, cut(truth, s, allowed)


def raw_nasa(source):
    """Verify NASA case/run alignment and derive robust summaries of the central 60%."""
    from .mct import VB_MM

    with zipfile.ZipFile(source) as z:
        records = loadmat(io.BytesIO(z.read("mill.mat")))["mill"].ravel()
    cycles = json.loads((WEB / "data" / "demo.json").read_text(encoding="utf8"))["mach"]["runs"]
    lookup = {(int(r["case"].item()), int(r["run"].item())): r for r in records}
    if len(lookup) != len(cycles) or len(lookup) != len(records):
        raise ValueError("NASA IDs differ")
    rows = []
    for b in cycles:
        k = (int(b["tool"][1:]), b["run"])
        r = lookup.pop(k)
        vb = float(r["VB"].item())
        if (
            not np.isclose(vb, b["vb"] if b["vb"] is not None else np.nan, equal_nan=True)
            or b["minute"] != r["time"].item()
        ):
            raise ValueError("NASA label/time mismatch")
        if not np.isfinite(vb) or b["bad"]:
            continue
        out = {
            "life": b["tool"],
            "run": b["run"],
            "time": b["minute"],
            "material": int(r["material"].item()),
            "feed": float(r["feed"].item()),
            "depth": float(r["DOC"].item()),
            "vb": vb,
            "label": int(vb >= VB_MM),
        }
        for key in CHANNELS:
            x = r[key].ravel().astype(float)
            if not np.isfinite(x).all() or np.max(np.abs(x)) > 1e6:
                raise ValueError("Sensor range error")
            x = x[len(x) // 5 : len(x) * 4 // 5]
            out[key] = float(np.log(np.sqrt(np.mean(x * x)) + 1e-8))
            out[key + "_span"] = float(np.log(np.quantile(x, 0.95) - np.quantile(x, 0.05) + 1e-8))
        rows.append(out)
    return pd.DataFrame(rows).sort_values(["life", "time", "run"]).reset_index(drop=True)


def conditions(df):
    if not np.isfinite(df[["depth", "feed", "time"]]).all().all() or (df.time < 0).any():
        raise ValueError("Invalid cutting conditions")
    if not df.material.isin([1, 2]).all() or not (df[["depth", "feed"]] > 0).all().all():
        raise ValueError("Missing cutting conditions")
    return np.column_stack(
        [df.material.to_numpy() - 1, np.log2(df.depth / 0.75), np.log2(df.feed / 0.25)]
    )


def learn_onset(train):
    # Derive a label only from the training lives that bracket a measured crossing.
    points = []
    for _, g in train.groupby("life"):
        hit = g[g.label == 1]
        if not len(hit):
            continue
        first = hit.iloc[0]
        prior = g[(g.time < first.time) & (g.label == 0)]
        if prior.empty:
            continue
        t = (first.time + prior.iloc[-1].time) / 2
        if t > 0:
            points.append((conditions(g)[0], t))
    if len(points) < 3:
        raise ValueError("Not enough measured crossings")
    X, t = zip(*points)
    model = Ridge(alpha=CONFIG["alpha"]).fit(X, np.log(t))
    return {"coef": model.coef_.tolist(), "intercept": float(model.intercept_), "tools": len(t)}


def nasa_scores(df, train):
    onset = learn_onset(df[train])
    expected = np.exp(conditions(df) @ onset["coef"] + onset["intercept"])
    age = np.log(np.maximum(0.1, df.time.to_numpy()) / expected)
    physical = np.column_stack(
        [conditions(df), age, df[list(CHANNELS)], df[[k + "_span" for k in CHANNELS]]]
    )
    linear = fit(physical[train], df.label.to_numpy()[train])
    signal = np.array([probability(linear, x) for x in physical])
    # Reference alarm remains active; decisions are the union of current and rescue rules.
    return {
        "time": age,
        "conditions_wave": signal,
        "combined": 0.5 * expit(3 * age) + 0.5 * signal,
    }, {"onset": onset, "linear": linear}


def nasa_predict(df, train, val, base, t):
    y = df.label.to_numpy()
    scores, models = nasa_scores(df, train)
    allowed = min(0.05, float(np.mean(base[val & (y == 0)] > t)))
    name, thr = select(y[val], {k: v[val] for k, v in scores.items()}, allowed)
    # Estimate a conservative safety margin on whole omitted training lives.
    guard = thr
    for k in sorted(set(df.life[train])):
        inner = train & (df.life.to_numpy() != k)
        held = train & ~inner & (y == 0)
        if not held.any():
            continue
        try:
            oof, _ = nasa_scores(df, inner)
        except ValueError as err:
            if "Not enough measured crossings" not in str(err):
                raise
            guard = None
            break
        guard = max(guard, float(oof[name][held].max()))
    models.update(name=name, rescue_cut=thr, guard=guard)
    margin = rescue_margin(base, t, scores[name], thr)
    protected = rescue_margin(base, t, scores[name], guard)
    return margin, 0.0, models, protected


def rescue_margin(base, t, score, cutoff):
    if not 0 < t < 1 or not np.isfinite(base).all() or ((base < 0) | (base > 1)).any():
        raise ValueError("Invalid baseline")
    old = logit(np.clip(base, np.nextafter(0.0, 1.0), np.nextafter(1.0, 0.0))) - logit(t)
    old = np.where((base > t) & (old <= 0), np.finfo(float).eps, old)
    if cutoff is None:
        return old
    if not np.isfinite(score).all() or not np.isfinite(cutoff):
        raise ValueError("Invalid rescue score")
    return np.maximum(old, 3 * (score - cutoff))


def wear_regression(raw, life, tr, val, allowed):
    """Predict continuous wear using absolute axial force and relative torque.
    Preserve the sign of axial force; an RMS alone discards direction."""
    from sklearn.preprocessing import StandardScaler

    from .mct import STIEHL_UM

    torque = relative(raw[["torque_spindle_rms"]].to_numpy(), life)[:, 0]
    fz = (
        raw.groupby("tool_id", sort=False)
        .force_z_mean.transform(lambda s: s.rolling(CONFIG["smoothing"], min_periods=1).median())
        .to_numpy()
    )
    x = np.column_stack([torque, fz])
    if not np.isfinite(x).all():
        raise ValueError("Invalid axial force")
    trans = StandardScaler().fit(x[tr])
    model = Ridge(alpha=1.0).fit(trans.transform(x[tr]), raw.wear_um.to_numpy()[tr])
    coef = model.coef_ / trans.scale_
    intercept = float(model.intercept_ - trans.mean_ @ coef)
    score = x @ coef + intercept
    cutoff = max(float(STIEHL_UM), cut(raw.tool_ng.to_numpy()[val], score[val], allowed))
    return score, cutoff, {"name": "axial_torque", "coef": coef.tolist(), "intercept": intercept}


def stiehl_predict(x, y, life, tr, val, allowed):
    # Cross-machine candidate set fixed before inspection of evaluation scores.
    data = relative(x, life)
    candidates = {}
    models = {}
    for name, cols in (("torque", [0]), ("forces", [1, 2, 3]), ("all", list(range(8)))):
        f = data[:, cols]
        m = fit(f[tr], y[tr])
        candidates[name] = np.array([probability(m, r) for r in f])
        models[name] = {"model": m, "cols": cols}
    name, t = select(y[val], {k: v[val] for k, v in candidates.items()}, allowed)
    return candidates[name], t, dict(name=name, **models[name])


def compare(d, pred, threshold, selection):
    before, after, per_tool = {}, {}, {}
    y = d["y"]
    for s in ("validation", "test"):
        mask = d["split"][s]
        before[s] = assess(y[mask], d["base"][mask], d["threshold"])
        after[s] = assess(y[mask], pred[mask], threshold)
    for t in sorted(set(d["life"][d["split"]["test"]])):
        q = d["life"] == t
        per_tool[str(t)] = {
            "before": assess(y[q], d["base"][q], d["threshold"]),
            "after": assess(y[q], pred[q], threshold),
        }
    reasons = gate(before, after, d["match"])
    if any(v["after"]["fn"] > v["before"]["fn"] for v in per_tool.values()):
        reasons.append("tool_miss_regression")
    return {"selected": selection, "before": before, "after": after, "tools": per_tool, "hold": reasons}


def calibrated_clock(elapsed, delta, labels, train, val):
    # A separate *local* setting, not a zero-shot prediction. Use only old tools.
    elapsed = np.asarray(elapsed, float)
    if not np.isfinite(elapsed).all() or (elapsed <= 0).any():
        raise ValueError("Bad service clock")
    if (train & val).any():
        raise ValueError("Calibration overlap")

    def fit_clock(mask):
        worn = mask & (labels == 1)
        normal = mask & (labels == 0)
        if not worn.any() or not normal.any():
            raise ValueError("Measured wear crossing required")
        limit = float(elapsed[normal].max())
        # Require a sustained, positive torque rise as well as sufficient exposure.
        rise = float(np.quantile(delta[worn], 0.05))
        if rise <= 0:
            raise ValueError("No sustained torque rise")
        return limit, rise

    clock, rise = fit_clock(train)
    # Only the second tool can make the time cutoff stricter.
    limit = max(clock, fit_clock(val)[0])

    def score(c):
        return np.minimum(elapsed / c, delta / rise)

    return score(clock), score(limit), {"initial_limit": clock, "limit": limit, "min_log_rise": rise}


def commissioned(st, y, life, base, t, elapsed):
    """Within each machine, first tool for training, second for calibration, third for testing."""
    out = {}
    x = relative(st, life)
    for machine in sorted({k.split("T")[0] for k in life}):
        tools = sorted(t for t in set(life) if t.startswith(machine + "T"))
        if len(tools) != 3:
            raise ValueError("Need three tool lives per machine")
        tr, val, test = [life == k for k in tools]
        count = pd.Series(life).groupby(life).cumcount().to_numpy() + 1
        features = np.column_stack([x, count])
        model = fit(features[tr], y[tr])
        score = np.array([probability(model, r) for r in features])
        # No new false positives allowed in commissioning validation.
        threshold = cut(y[val], score[val], 0)
        early, local, params = calibrated_clock(elapsed, x[:, 0], y, tr, val)
        out[machine] = {
            "clock_params": params,
            "clock_validation": assess(y[val], early[val], 1.0),
            "clock_test": assess(y[test], local[test], 1.0),
            "time_only": assess(y[test], elapsed[test], params["limit"]),
            "tools": list(map(str, tools)),
            "validation": assess(y[val], score[val], threshold),
            "test": assess(y[test], score[test], threshold),
            "reference": assess(y[test], base[test], t),
            "training_overlap_with_reference": bool(machine == "M1"),
        }
    return out


def rotate_local(st, y, life, elapsed):
    # Sensitivity check only. Cyclic order is not chronological or independent.
    torque = relative(st, life)[:, 0]
    results = []
    for machine in sorted({k.split("T")[0] for k in life}):
        tools = sorted(t for t in set(life) if t.startswith(machine + "T"))
        for i, tool in enumerate(tools):
            train, val, test = (life == tools[j] for j in (i - 2, i - 1, i))
            _, score, params = calibrated_clock(elapsed, torque, y, train, val)
            results.append(
                {
                    "test": str(tool),
                    "train": str(tools[i - 2]),
                    "validation": str(tools[i - 1]),
                    "time_only": assess(y[test], elapsed[test], params["limit"]),
                    "confirmed": assess(y[test], score[test], 1.0),
                }
            )
    return results


def uniwear(file):
    # Distinct target, fixed within this method check; never used as a NASA/Stiehl label.
    raw = pd.read_csv(file)
    result = {}
    for name, g in raw.groupby("dataset_tag"):
        g = g.sort_values(["experiment_tag", "timestamp"])
        # Reduce repeated sensor samples to non-overlapping blocks, one experiment stays intact.
        j = g.groupby("experiment_tag").cumcount() // 10
        blocks = (
            g.groupby(["experiment_tag", j])
            .agg(force=("force_z", lambda x: np.sqrt(np.mean(x * x))), wear=("tool_wear", "last"))
            .reset_index(drop=False)
        )
        life = blocks.experiment_tag.to_numpy()
        y = (blocks.wear.to_numpy() >= 0.15).astype(int)
        x = blocks.force.to_numpy().reshape(-1, 1)
        rel = relative(x, life)
        tags = sorted(set(life))
        folds = []
        for i, test_tag in enumerate(tags):
            val_tag = tags[i - 1]
            te = life == test_tag
            val = life == val_tag
            tr = ~(te | val)
            if min(len(set(y[tr])), len(set(y[val])), len(set(y[te]))) < 2:
                continue
            res = {"test_tool": test_tag, "validation_tool": val_tag}
            for method, a in (("absolute", x), ("relative", rel)):
                model = fit(a[tr], y[tr])
                score = np.array([probability(model, z) for z in a])
                res[method] = assess(y[te], score[te], cut(y[val], score[val], 0.05))
            folds.append(res)
        result[name] = {"rows": len(g), "tools": len(tags), "folds": folds}
    return result


def transfer_folds(d, x, group, nasa=None, stiehl=None):
    from sklearn.linear_model import LogisticRegression

    from .strict_evaluation import TrainTransform

    folds = []
    groups = sorted(set(group))
    y = d["y"]
    for index, tag in enumerate(groups):
        test = group == tag
        val = group == groups[index - 1]
        train = ~(val | test)
        if not all(len(set(y[m])) == 2 for m in (train, val, test)):
            raise ValueError("Both classes required in every fold")
        prep = TrainTransform().fit(x.loc[train])
        X = prep.transform(x)
        model = LogisticRegression(max_iter=2000, random_state=42).fit(X[train], y[train])
        ref = model.predict_proba(X)[:, 1]
        t = cut(y[val], ref[val], 0.05)
        if nasa is not None:
            score, thr, info, safe = nasa_predict(nasa, train, val, ref, t)
        else:
            cap = min(0.05, float(np.mean(ref[val & (y == 0)] > t)))
            score, thr, info = stiehl_predict(x[ST_SIGNALS].to_numpy(), y, d["life"], train, val, cap)
        folds.append(
            {
                "test": str(tag),
                "validation": str(groups[index - 1]),
                "choice": info["name"],
                "before": assess(y[test], ref[test], t),
                "after": assess(y[test], score[test], thr),
            }
        )
        if stiehl is not None:
            p, c, _ = wear_regression(stiehl, d["life"], train, val, cap)
            folds[-1]["axial_torque"] = assess(y[test], p[test], c)
        if nasa is not None:
            folds[-1]["guarded"] = assess(y[test], safe[test], 0.0)
    return folds


def rotation_check(summary, folds, key="after"):
    summary["rotation_flags"] = [
        r["test"]
        for r in folds
        if (
            r[key]["recall"] < max(0.50, r["before"]["recall"])
            or r[key]["false_positive_rate"] > min(0.05, r["before"]["false_positive_rate"])
            or r[key]["auc"] < max(0.75, r["before"]["auc"] - 0.02)
        )
    ]
    if summary["rotation_flags"]:
        summary["hold"].append("rotation_regression")
    summary["independent_confirmation"] = False


def verify_stiehl(raw, reference):
    filelist = pd.read_csv(reference)
    cols = ["file", "machine", "tool", "run", "contact_min", "wear_um"]
    ids = ["machine", "tool", "run"]
    filelist = filelist.rename(
        columns={"filename": "file", "cumulated_tool_contact_time": "contact_min", "wear": "wear_um"}
    )
    if raw.duplicated(ids).any() or not np.array_equal(
        raw[cols].to_numpy(), filelist.sort_values(ids)[cols].to_numpy()
    ):
        raise ValueError("Mismatched Stiehl reference")
    if (raw.groupby("tool_id").contact_min.diff() <= 0).any():
        raise ValueError("Non-increasing clock")


def nasa_replay(df, model, base, threshold):
    """Reapply the saved weights without reading wear labels or knowing tool duration."""
    expected = np.exp(conditions(df) @ model["onset"]["coef"] + model["onset"]["intercept"])
    age = np.log(np.maximum(0.1, df.time.to_numpy()) / expected)
    physical = np.column_stack(
        [conditions(df), age, df[list(CHANNELS)], df[[k + "_span" for k in CHANNELS]]]
    )
    signal = np.array([probability(model["linear"], x) for x in physical])
    score = {"time": age, "conditions_wave": signal, "combined": 0.5 * expit(3 * age) + 0.5 * signal}[
        model["name"]
    ]
    return rescue_margin(base, threshold, score, model["guard"])


def lab_fallback(site, model):
    # The lab's simulated summary lacks waveform spans and machining metadata.
    # Only check the safe fallback. This cannot validate the rescue model.
    runs = cycles = missing = changed = 0
    for seed in range(42, 52):
        for mode in ("standard", "wear", "drift", "offline"):
            src = "standard" if mode == "offline" else mode
            data = json.loads((site / f"{src}-{seed}.json").read_text())
            if (
                data["sha"] != model["base"]
                or data["threshold"] != model["parameters"]["base_threshold"]
            ):
                raise ValueError("Lab model mismatch")
            for cap in (12, 20):
                runs += 1
                age = 0
                for i, batch in enumerate(data["rows"]):
                    row = batch[age]
                    age += 1
                    cycles += 1
                    offline = mode == "offline" and 24 <= i < 28
                    if offline:
                        missing += 1
                        alarm = None
                    else:
                        alarm = bool(
                            rescue_margin(np.array([row[7]]), data["threshold"], None, None)[0] > 0
                        )
                        changed += int(alarm != row[8])
                    if age >= cap or (alarm is not False and row[0] >= data["limit"]):
                        age = 0
    if changed:
        raise ValueError("Fallback changes lab alarm decisions")
    return {
        "runs": runs,
        "cycles": cycles,
        "missing": missing,
        "changed": changed,
        "rescue_evaluated": False,
    }


def unique_source(folder, name):
    paths = list(folder.rglob(name))
    if len(paths) != 1:
        raise ValueError(f"Expected exactly one {name}, found {len(paths)}")
    return paths[0]


def run(directory, out):
    directory = Path(directory)
    source = directory / "transfer/input"
    nasa_file = unique_source(source, "NASA_Milling_Wear_mill.zip")
    uni_file = unique_source(source, "uniwear.csv")
    sources = [
        nasa_file,
        uni_file,
        directory / "stiehl_runs.csv",
        directory / "filelist.csv",
        WEB / "data" / "demo.json",
    ]
    fingerprints = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}
    with tempfile.TemporaryDirectory() as tmp, threadpool_limits(limits=3):
        engine = load_engine(Path("state").resolve(), Path(tmp))
        report = {
            "release": engine.release_sha256,
            "rules": CONFIG,
            "field_validated": False,
            "source_sha256": fingerprints,
            "installed": False,
        }
        models = {}
        for proc, (tab, raw) in (
            ("mct_nasa", nasa_table()),
            ("mct_stiehl", stiehl_table(directory / "stiehl_runs.csv")),
        ):
            d = dataset(engine, proc, tab, raw)
            if not d["match"]:
                raise ValueError("Baseline no longer matches release")
            tr, val, test = [d["split"][k] for k in ("train", "validation", "test")]
            x = tab.df[engine.router.routes()[proc]["feature_columns"]].dropna().reset_index(drop=True)
            if len(x) != len(d["life"]):
                raise ValueError("Misaligned signals")
            if proc == "mct_nasa":
                n = raw_nasa(nasa_file)
                base_meta = raw.dropna(subset=list(CHANNELS)).reset_index(drop=True)
                if not (
                    np.array_equal(n.life, d["life"])
                    and np.array_equal(n.label, d["y"])
                    and np.array_equal(n.time, base_meta.cut_minutes)
                    and np.array_equal(n.feed, base_meta.feed)
                    and np.array_equal(n.depth, base_meta.depth_of_cut)
                    and np.array_equal(
                        n.material, base_meta.work_material.map({"주철": 1, "스테인리스강": 2})
                    )
                ):
                    raise ValueError("Raw NASA case/run alignment failed")
                score, thr, model, safe = nasa_predict(n, tr, val, d["base"], d["threshold"])
                report["nasa_guarded"] = compare(d, safe, 0.0, model["name"] + "_guard")
                # Each block holds out four complete tool IDs.
                block = np.array([(int(t[1:]) - 1) // 4 + 1 for t in d["life"]])
                folds = transfer_folds(d, x, block, n)
                rotation_check(report["nasa_guarded"], folds, "guarded")
                replay = nasa_replay(
                    n.drop(columns=["label", "vb"]),
                    json.loads(json.dumps(model)),
                    d["base"],
                    d["threshold"],
                )
                if not np.allclose(safe, replay, rtol=0, atol=1e-12):
                    raise ValueError("Replay mismatch")
                report["nasa_guarded"]["misses"] = n.loc[
                    test & (replay <= 0) & (d["y"] == 1), ["life", "run", "time", "vb"]
                ].to_dict("records")
                report["nasa_guarded"]["blind_replay_rows"] = len(replay)
                report["nasa_guarded"]["time_only"] = assess(
                    d["y"][test], n.time.to_numpy()[test], cut(d["y"][val], n.time.to_numpy()[val], 0)
                )
                model["base_threshold"] = d["threshold"]
            else:
                z = x[ST_SIGNALS].to_numpy()
                group = raw.machine_id.to_numpy(str)
                cap = min(0.05, float(np.mean(d["base"][val & (d["y"] == 0)] > d["threshold"])))
                score, thr, model = stiehl_predict(z, d["y"], d["life"], tr, val, cap)
                verify_stiehl(raw, directory / "filelist.csv")
                folds = transfer_folds(d, x, group, stiehl=raw)
                a, c, params = wear_regression(raw, d["life"], tr, val, cap)
                report["stiehl_axial"] = compare(d, a, c, params["name"])
                rotation_check(report["stiehl_axial"], folds, "axial_torque")
                models["stiehl_axial"] = {"parameters": params, "threshold": c, "base": d["base_sha"]}
                report["clock_rotations"] = rotate_local(
                    z, d["y"], d["life"], raw.contact_min.to_numpy()
                )
                report["commissioned"] = commissioned(
                    z, d["y"], d["life"], d["base"], d["threshold"], raw.contact_min.to_numpy()
                )
            summary = compare(d, score, thr, model["name"])
            summary["rotations"] = folds
            rotation_check(summary, folds)
            summary["groups"] = d["groups"]
            summary["missing"] = d["missing"]
            report[proc] = summary
            models[proc] = {"parameters": model, "threshold": thr, "base": d["base_sha"]}
            print(proc, summary["selected"], summary["hold"])
            for s in ("validation", "test"):
                print(s, summary["after"][s])
            print(
                "rotations",
                [
                    (r["test"], r["before"]["fn"], r["after"]["fn"], r["before"]["fp"], r["after"]["fp"])
                    for r in folds
                ],
            )
        report["lab_fallback"] = lab_fallback(WEB.parent / "factory-lab" / "data", models["mct_nasa"])
        report["supplement"] = uniwear(uni_file)
        for m, r in report["commissioned"].items():
            print(m, r["clock_test"], r["time_only"]["fn"])
        print(
            "NASA guarded",
            report["nasa_guarded"]["after"]["test"],
            [(r["guarded"]["fn"], r["guarded"]["fp"]) for r in report["mct_nasa"]["rotations"]],
        )
        print("Axial", report["stiehl_axial"]["after"]["test"], report["stiehl_axial"]["hold"])
        if json.loads(Path("state/pilot-active.json").read_text())["sha256"] != engine.release_sha256:
            raise ValueError("Release changed during evaluation")
        write_json(out / "transfer.json", report)
        write_json(
            out / "transfer-models.json",
            {
                "offline_only": True,
                "source_sha256": fingerprints,
                "channels": list(CHANNELS),
                "stiehl_signals": ST_SIGNALS,
                "release": engine.release_sha256,
                "rules": CONFIG,
                "models": models,
                "clock": {k: v["clock_params"] for k, v in report["commissioned"].items()},
            },
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--out", type=Path, default=Path("reports/mct-trial"))
    args = parser.parse_args()
    run(args.directory, args.out)
