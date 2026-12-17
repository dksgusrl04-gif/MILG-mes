"""Offline MCT false-alarm study. Nothing in this module writes to the active routes."""

import argparse
import hashlib
import re
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.io import loadmat
from sklearn.linear_model import LogisticRegression
from threadpoolctl import threadpool_limits

from .mct import STIEHL_UM, nasa_table, stiehl_table
from .mct_benchmark import CHANNELS
from .mct_lab_study import hybrid, normal_limits, protected
from .mct_transfer import (
    CONFIG,
    cut,
    nasa_predict,
    raw_nasa,
    relative,
    unique_source,
    verify_stiehl,
)
from .mct_trial import assess, fit, gate, probability
from .pilot import write_json
from .strict_evaluation import TrainTransform

SOURCES = {
    "forces_xyz_raw.mat": "5e79551df62f31d99f7b8ccd6219cefc802de88c1c894def3506b74a533b4c2d",
    "labels_reg.csv": "b1b4a8316ecf5380c8778fc51e2b26f002ec61b05043fcbf2a9ebaaa6d65b261",
    "michigan.zip": "28d0fc48295e1872d012dae32c413dc415453663d46292f3a952399842265cf0",
}


def verify(folder):
    for name, expected in SOURCES.items():
        with (folder / name).open("rb") as f:
            h = hashlib.sha256()
            for part in iter(lambda: f.read(1048576), b""):
                h.update(part)
            if h.hexdigest() != expected:
                raise ValueError(f"Source changed: {name}")


def nonastreda(folder):
    # T,R,B = tool, round and blade. Repeated waveforms must not count as independent cuts.
    labels = pd.read_csv(folder / "labels_reg.csv").set_index("id")
    if not labels.index.is_unique:
        raise ValueError("Duplicate blade ID")
    samples = loadmat(folder / "forces_xyz_raw.mat", variable_names=["baseDatastore"])["baseDatastore"]
    seen = {}
    groups = {}
    for row in samples:
        key = Path(row[0].item()).stem
        match = re.fullmatch(r"T(\d+)R(\d+)B(\d+)", key)
        if not match:
            raise ValueError("Invalid sample ID")
        tool, cycle, blade = map(int, match.groups())
        k = (tool, cycle)
        wave = row[3]
        if wave.ndim != 2 or wave.shape[0] != 3 or not np.isfinite(wave).all():
            raise ValueError("Bad force")
        digest = hashlib.sha256(wave.tobytes()).digest()
        if seen.setdefault(digest, k) != k:
            raise ValueError("Repeated waveform crosses rounds")
        blades, signals = groups.setdefault(k, ({}, {}))
        if blade in blades:
            raise ValueError("Repeated blade")
        blades[blade] = float(labels.at[key, "flank_wear"])
        if digest not in signals:
            signals[digest] = np.r_[
                np.sqrt(np.mean(wave**2, axis=1)), np.quantile(np.abs(wave), 0.95, axis=1)
            ]
    if len(labels) != len(samples):
        raise ValueError("Extra wear labels")
    rows = []
    for (tool, cycle), (blades, signals) in sorted(groups.items()):
        if set(blades) != {1, 2, 3, 4} or not np.isfinite(list(blades.values())).all():
            raise ValueError("Incomplete blade measurements")
        rows.append([tool, cycle, max(blades.values()), *np.median(list(signals.values()), axis=0)])
    a = np.asarray(rows)
    tools, cycles = a[:, 0].astype(int), a[:, 1]
    y = (a[:, 2] >= STIEHL_UM).astype(int)
    signal = np.log1p(a[:, 3:])
    anchor = pd.DataFrame(signal).groupby(tools).transform("first").to_numpy()
    x = np.column_stack([cycles, signal, signal - anchor])
    # Fixed by tool number. Also rotate whole tools to avoid dependence on this one split.
    tr = tools <= 4
    val = (tools >= 5) & (tools <= 7)
    te = tools >= 8
    model = fit(x[tr], y[tr])
    p = np.array([probability(model, r) for r in x])
    result = {
        "blade_rows": len(samples),
        "unique_waves": len(seen),
        "rounds": len(a),
        "tools": len(set(tools)),
        "target": "max VB across four blades >= 120 um (research)",
        "source": "10.17632/m892d2wtzh.1",
    }
    for name, s in (("cycle", cycles), ("sensor", p)):
        threshold = cut(y[val], s[val], 0.05)
        result[name] = {k: assess(y[m], s[m], threshold) for k, m in [("validation", val), ("test", te)]}
    result["hold"] = gate(result["cycle"], result["sensor"], True)
    result["folds"] = []
    for tool in sorted(set(tools)):
        test = tools == tool
        valid = np.isin(tools, [(tool - i - 1) % 10 + 1 for i in range(1, 4)])
        train = ~(test | valid)
        reg = fit(x[train], y[train])
        pred = np.array([probability(reg, r) for r in x])
        fold = {"tool": int(tool)}
        for name, s in (("cycle", cycles), ("sensor", pred)):
            fold[name] = assess(y[test], s[test], cut(y[valid], s[valid], 0.05))
        result["folds"].append(fold)
    return result, {"model": model, "threshold": result["sensor"]["test"]["threshold"]}


def michigan(file):
    # One label per experiment. Do not turn thousands of sensor rows into extra wear labels.
    counts = []
    with zipfile.ZipFile(file) as z:
        meta = pd.read_csv(z.open("train.csv"))
        for item in meta.itertuples():
            d = pd.read_csv(z.open(f"experiment_{item.No:02}.csv"))
            valid = (
                d.Machining_Process.str.startswith("Layer", na=False)
                & (d.M1_CURRENT_FEEDRATE != 50)
                & (d.X1_ActualPosition != 198)
                & (d.M1_CURRENT_PROGRAM_NUMBER == 0)
            )
            counts.append(int(valid.sum()))
    return {
        "source": "Michigan SMART Lab CNC Mill Tool Wear",
        "usable_rows": counts,
        "hold": ["insufficient coverage after README program and signal checks", "different target"],
    }


def gap(clock, y):
    # Resolution in contact-time units at a previously measured crossing.
    idx = np.flatnonzero(y == 1)
    if not len(idx) or idx[0] == 0 or not np.all(np.diff(clock) > 0):
        raise ValueError("Expected ordered wear crossing")
    i = idx[0]
    return float(clock[i] - clock[i - 1])


def sustained(clock, alert, delay, hard):
    """Hold only additional sensor alerts for one historical measurement interval."""
    if (
        not np.isfinite(delay)
        or delay <= 0
        or not np.isfinite(clock).all()
        or np.any(np.diff(clock) <= 0)
    ):
        raise ValueError("Invalid clock")
    if len(clock) != len(alert) or len(alert) != len(hard):
        raise ValueError("Misaligned alarms")
    start = None
    out = []
    for t, a, scheduled in zip(clock, alert, hard):
        if not a:
            start = None
        elif start is None:
            start = t
        out.append(bool(scheduled or (start is not None and t - start >= delay)))
    return np.array(out)


def check_decisions(y, old, new):
    if not set(new) <= {True, False}:
        raise ValueError("Boolean decision required")
    lost = int(np.sum((y == 1) & old & ~new))
    return {
        "old": assess(y, old.astype(float), 0.5),
        "new": assess(y, new.astype(float), 0.5),
        "lost_detections": lost,
        "false_removed": int(np.sum((y == 0) & old & ~new)),
    }


def dispersion_guard(clock, labels, tr, val, window):
    # If the early alarm interval is shorter than one sensor smoothing window,
    # delaying again can hide a real crossing. Use prior histories only.
    limits = [float(clock[m & (labels == 0)].max()) for m in (tr, val)]
    widths = []
    for m in (tr, val):
        c = clock[m]
        if len(c) <= window:
            raise ValueError("Short calibration history")
        widths.append(float(np.median(c[window:] - c[:-window])))
    return max(limits) - min(limits) > max(widths)


def machine_trials(directory, reverse=False, stress=0):
    _, raw = stiehl_table(directory / "stiehl_runs.csv")
    verify_stiehl(raw, directory / "filelist.csv")
    life = raw.tool_id.to_numpy()
    elapsed = raw.contact_min.to_numpy()
    y = raw.tool_ng.to_numpy(int)
    x = relative(
        raw[["torque_spindle_rms", "force_x_rms", "force_y_rms", "force_z_rms"]].to_numpy(), life
    )
    if stress:
        # Apply a step after 200 observed cycles. No eventual lifetime used.
        seq = raw.groupby("tool_id").cumcount().to_numpy()
        changed = (
            raw[["torque_spindle_rms", "force_x_rms", "force_y_rms", "force_z_rms"]].to_numpy().copy()
        )
        changed[seq >= 200, 0] *= 1 + stress
        drifted = relative(changed, life)
    results = []
    exports = {}
    for machine in sorted(raw.machine_id.unique()):
        ids = sorted(set(life[raw.machine_id == machine]), reverse=reverse)
        for i, k in enumerate(ids):
            tr, val, test = (life == ids[j] for j in (i - 2, i - 1, i))
            signals = np.where(test[:, None], drifted, x) if stress else x
            score, params, check = hybrid(signals, elapsed, y, tr, val)
            delay = gap(elapsed[tr], y[tr])
            final = float(np.median([delay, gap(elapsed[val], y[val])]))
            enabled = dispersion_guard(elapsed, y, tr, val, CONFIG["smoothing"])
            fold = {
                "tool": str(k),
                "main": i == 2 and not reverse,
                "duration": final,
                "enabled": bool(enabled),
                "training": str(ids[i - 2]),
                "calibration": str(ids[i - 1]),
            }
            clock_scores = {}
            candidate_scores = {}
            for name, m, s, period, limit in [
                ("validation", val, check, delay, params["initial"]),
                ("test", test, score, final, params["limit"]),
            ]:
                scheduled = elapsed[m] > limit
                old = s[m] > 0
                naive = sustained(elapsed[m], old, period, scheduled)
                # Second tool cannot supply its own calibration history. Keep prior decisions until ready.
                new = naive if name == "test" and enabled else old
                fold[name] = check_decisions(y[m], old, new)
                fold[name]["unconditional"] = check_decisions(y[m], old, naive)
                clock_scores[name] = assess(y[m], elapsed[m], limit)
                # Suppressed alerts use the underlying scheduled score until confirmed.
                margin = np.where(old & ~new, elapsed[m] / limit - 1, s[m])
                if not np.array_equal(margin > 0, new):
                    raise ValueError("Policy replay changed")
                candidate_scores[name] = assess(y[m], margin, 0)
                fold[name]["clock"] = clock_scores[name]
                fold[name]["new"] = candidate_scores[name]
                fold[name]["old"] = assess(y[m], s[m], 0)
                if name == "test" and i == 2:
                    exports[str(k)] = new.astype(int).tolist()
            fold["hold_vs_clock"] = gate(clock_scores, candidate_scores, True)
            results.append(fold)
    return results, exports


def sensor_guard(n, train, val, base, t, model):
    known = train | val
    limits = normal_limits(n, known)
    blind = n.drop(columns=["label", "vb"])
    prior = protected(blind, base, t, model, limits)
    # For a time-only rescue, require independent signal evidence as strong as
    # the weakest prior positive. Existing alarms and physical-model scores never suppressed.
    flags = prior > 0
    if model["name"] != "time":
        return flags, flags
    x = n[[*CHANNELS, *[c + "_span" for c in CHANNELS]]].to_numpy()
    y = n.label.to_numpy()
    fit_signal = fit(x[train], y[train])
    evidence = np.array([probability(fit_signal, r) for r in x])
    floor = float(evidence[known & (y == 1)].min())
    return flags, (base > t) | (flags & (evidence >= floor))


def nasa_trial(directory):
    n = raw_nasa(unique_source(directory / "transfer/input", "NASA_Milling_Wear_mill.zip"))
    tab, raw = nasa_table()
    frame = tab.df[list(CHANNELS)].dropna().reset_index(drop=True)
    aligned = raw.dropna(subset=list(CHANNELS)).reset_index(drop=True)
    if (
        not np.array_equal(n.life, aligned.tool_id)
        or not np.array_equal(n.time, aligned.cut_minutes)
        or not np.array_equal(n.vb, aligned.vb_mm)
    ):
        raise ValueError("Mismatched NASA rows")
    blocks = np.array([(int(k[1:]) - 1) // 4 for k in n.life])
    y = n.label.to_numpy()
    folds = []
    for i in range(4):
        test = blocks == i
        val = blocks == (i - 1) % 4
        train = ~(test | val)
        x = TrainTransform().fit(frame.loc[train]).transform(frame)
        clf = LogisticRegression(max_iter=2000, random_state=42).fit(x[train], y[train])
        base = clf.predict_proba(x)[:, 1]
        t = cut(y[val], base[val], 0.05)
        _, _, model, _ = nasa_predict(n, train, val, base, t)
        old, new = sensor_guard(n, train, val, base, t, model)
        res = check_decisions(y[test], old[test], new[test])
        res["test"] = int(i + 1)
        folds.append(res)
    return folds


def summary(groups):
    s = {}
    for key in ["clock", "old", "new"]:
        s[key] = {
            metric: sum(f["test"][key][metric] for f in groups) for metric in ["tp", "fp", "tn", "fn"]
        }
    s["lost"] = sum(f["test"]["lost_detections"] for f in groups)
    return s


def qualification(directory):
    folds, export = machine_trials(directory)
    reverse, _ = machine_trials(directory, reverse=True)
    report = {
        "primary": summary([f for f in folds if f["main"]]),
        "rotations": summary(folds),
        "reverse": summary(reverse),
        "folds": folds,
        "reverse_folds": reverse,
        "stress": {},
    }
    for drift in [-0.1, 0.1]:
        report["stress"][str(drift)] = summary(machine_trials(directory, stress=drift)[0])
    tests = [report[k] for k in ["primary", "rotations", "reverse"]] + list(report["stress"].values())
    report["research_replay_passed"] = all(
        s["lost"] == 0 and s["new"]["fp"] < s["old"]["fp"] for s in tests
    )
    report["release_holds"] = {f["tool"]: f["hold_vs_clock"] for f in folds if f["hold_vs_clock"]}
    return report, export


def attach_shadow(directory, traces):
    report, export = qualification(directory)
    if not report["research_replay_passed"]:
        raise ValueError("Alert comparison regression")
    for m in traces:
        values = export[m["tool"]]
        if len(values) != len(m["rows"]):
            raise ValueError("Length mismatch")
        for row, v in zip(m["rows"], values):
            if not row[4] <= v <= row[5] or (row[3] >= STIEHL_UM and v != row[5]):
                raise ValueError("Alarm preservation failed")
        m["confirmed"] = values


def run(directory, out):
    folder = directory / "extension/independent"
    verify(folder)
    report = {"source_sha256": SOURCES, "field_validated": False, "installed": False}
    with threadpool_limits(limits=3):
        report["stiehl"], _ = qualification(directory)
        report["nasa"] = nasa_trial(directory)
        report["michigan"] = michigan(folder / "michigan.zip")
        report["nonastreda"], model = nonastreda(folder)
    write_json(out / "false-alarm.json", report)
    write_json(out / "nonastreda-research.json", {"offline_only": True, **model})
    print(report["stiehl"]["primary"], report["stiehl"]["rotations"], report["stiehl"]["reverse"])
    print("Stiehl holds", report["stiehl"]["release_holds"])
    print("Nonastreda", report["nonastreda"]["hold"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--out", type=Path, default=Path("reports/mct-trial"))
    args = parser.parse_args()
    run(args.directory, args.out)
