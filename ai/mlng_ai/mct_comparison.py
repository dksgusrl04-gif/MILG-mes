"""Operator-only calibration and inspection review for the Stiehl comparison."""

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from .learning import parse_time
from .mct_false_alarm import gap, dispersion_guard
from .mct_lab_study import hybrid
from .mct_shadow import PROCESS, RMS, VERSION, UNITS, register, digest
from .mct_transfer import relative, CONFIG
from .mct_trial import assess, gate
from .pilot import PilotEngine, context_key, write_json

SCOPE = ["machine_id", "part_number", "program"]
FIELDS = SCOPE + [
    "tool_family",
    "tool_run_id",
    "tool_step",
    "cycle_id",
    "lot_id",
    "observed_at",
    "contact_time",
    "unit",
    "force_unit",
    "torque_unit",
    *RMS,
    "inspection_id",
    "wear_label",
    "criterion",
]


def required(df, columns):
    if df.empty or not set(columns) <= set(df) or df[columns].isna().any().any():
        raise ValueError("Expected complete columns: " + ",".join(columns))
    for key in columns:
        s = df[key].astype(str)
        if (s.str.strip() != s).any() or (s == "").any():
            raise ValueError("Invalid " + key)
    for key in ("cycle_id", "inspection_id"):
        if df[key].duplicated().any():
            raise ValueError("Duplicate " + key)
    if not df.wear_label.astype(str).isin(["0", "1"]).all():
        raise ValueError("Expected binary wear labels")


def prepare(engine, df, demo=False):
    required(df, FIELDS)
    if any(
        df[k].nunique() != 1
        for k in SCOPE + ["tool_family", "criterion", "unit", "force_unit", "torque_unit"]
    ):
        raise ValueError("Mixed context or units")
    row = df.iloc[0]
    if (
        (row.unit not in UNITS and not (demo and row.unit == "source"))
        or row.force_unit != "N"
        or row.torque_unit != "N*m"
    ):
        raise ValueError("Check units")
    times = [parse_time(t) for t in df.observed_at]
    if any(a >= b for a, b in zip(times, times[1:])):
        raise ValueError("Expected chronological history")
    tools = df.tool_run_id.unique().tolist()
    if len(tools) != 2 or (df.tool_run_id == tools[0]).astype(int).diff().gt(0).any():
        raise ValueError("Expected two complete successive tool lives")
    life = df.tool_run_id.to_numpy()
    tr = life == tools[0]
    val = ~tr
    if set(df.lot_id[tr]) & set(df.lot_id[val]):
        raise ValueError("Shared LOT")
    t = df.contact_time.to_numpy(float)
    y = df.wear_label.to_numpy(int)
    signals = df[list(RMS)].to_numpy(float)
    if (signals > 1e9).any() or CONFIG["anchor_cycles"] != 20 or CONFIG["smoothing"] != 15:
        raise ValueError("Unsupported signal or feature contract")
    for m in (tr, val):
        if not np.array_equal(df.tool_step[m].to_numpy(float), np.arange(1, m.sum() + 1)):
            raise ValueError("Incomplete sequence")
        if (y[m] == 0).sum() < 19 or y[m].sum() < 10:
            raise ValueError("Insufficient wear inspections")
    x = relative(signals, life)
    _, params, _ = hybrid(x, t, y, tr, val)
    delay = float(np.median([gap(t[m], y[m]) for m in (tr, val)]))
    enabled = dispersion_guard(t, y, tr, val, 15)
    return dict(
        params,
        delay=delay if enabled else 0.0,
        version=VERSION,
        scope=context_key(row[SCOPE].to_dict()),
        family=row.tool_family,
        unit=row.unit,
        tools=tools,
        lots=df.lot_id.unique().tolist(),
        cycles=df.cycle_id.tolist(),
        inspections=df.inspection_id.tolist(),
        criterion=row.criterion,
        demo=demo,
        end=times[-1].isoformat(),
        release=engine.release_sha256,
        base=engine.router.routes()[PROCESS]["sha256"],
    )


def disable(engine, key):
    with engine.db() as db:
        if not db.execute(
            "UPDATE mct_comparisons SET active=0 WHERE id=? AND active=1", (key,)
        ).rowcount:
            raise ValueError("No active comparison with this id")


def report(engine, key, labels):
    """Use stored, pre-inspection scores only. No recomputation on future labels."""
    required(labels, ["cycle_id", "inspection_id", "wear_label", "criterion"])
    with engine.db() as db:
        found = db.execute("SELECT body FROM mct_comparisons WHERE id=?", (key,)).fetchone()
        if not found or digest(found[0]) != key:
            raise ValueError("Unverified comparison")
        model = json.loads(found[0])
        if (
            model["demo"]
            or model["release"] != engine.release_sha256
            or set(labels.criterion) != {model["criterion"]}
            or set(labels.inspection_id) & set(model["inspections"])
        ):
            raise ValueError("Demo, release, criterion or inspection mismatch")
        entries = []
        rejected = 0
        for event, request, result in db.execute(
            "SELECT id,request,result FROM events WHERE process=? AND scope=? ORDER BY rowid",
            (PROCESS, model["scope"]),
        ):
            req = json.loads(request)
            shadow = json.loads(result).get("mct_shadow", {})
            if shadow.get("id") == key and shadow.get("status") != "shadow":
                rejected += 1
            if shadow.get("id") == key and shadow.get("status") == "shadow" and not req.get("demo"):
                entries.append(
                    dict(
                        cycle_id=event,
                        tool=req["tool_run_id"],
                        step=req["tool_step"],
                        lot=req["lot_id"],
                        time=parse_time(req["observed_at"]),
                        **shadow,
                    )
                )
    if not entries or {r["cycle_id"] for r in entries} != set(labels.cycle_id):
        raise ValueError("Provide one inspection per recorded comparison")
    df = pd.DataFrame(entries).merge(
        labels[["cycle_id", "wear_label"]], on="cycle_id", validate="one_to_one"
    )
    if not df.time.is_monotonic_increasing or df.time.duplicated().any():
        raise ValueError("Overlapping event times")
    for _, group in df.groupby("tool"):
        if group.step.tolist() != list(range(1, len(group) + 1)):
            raise ValueError("Incomplete comparison")
    tools = df.tool.unique()
    if len(tools) < 2:
        raise ValueError("Need separate validation and test tools")
    # Lock validation to the first new tool. Later tools never change membership.
    split = df.tool == tools[0]
    if df.time[split].max() >= df.time[~split].min() or set(df.lot[split]) & set(df.lot[~split]):
        raise ValueError("Time or LOT overlap")
    metrics = {name: {} for name in ("clock_score", "prior_score", "score")}
    reasons = ["incomplete_observations"] if rejected else []
    for name, m in (("validation", split), ("test", ~split)):
        y = df.wear_label[m].to_numpy(int)
        for k in metrics:
            metrics[k][name] = assess(y, df[k][m].to_numpy(float), 0)
        if y.sum() < 10 or (y == 0).sum() < 19:
            reasons.append(name + "_support")
    if not any(reason.endswith("_support") for reason in reasons):
        for k in ("clock_score", "prior_score"):
            reasons.extend(k + "_" + x for x in gate(metrics[k], metrics["score"], True))
    lost = {}
    for tool, g in df.groupby("tool"):
        lost[tool] = int(
            ((g.wear_label.astype(int) == 1) & (g.prior | g.scheduled) & ~g.confirmed).sum()
        )
    if any(lost.values()):
        reasons.append("lost_detections")
    return dict(id=key, metrics=metrics, hold=reasons, lost=lost, rejected=rejected, applied=False)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True, type=Path)
    subs = parser.add_subparsers(dest="action", required=True)
    fit = subs.add_parser("prepare")
    fit.add_argument("csv")
    fit.add_argument("--enable-comparison", action="store_true")
    subs.add_parser("disable").add_argument("id")
    check = subs.add_parser("report")
    check.add_argument("id")
    check.add_argument("csv")
    check.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    engine = PilotEngine(args.state)
    if args.action == "disable":
        disable(engine, args.id)
        print("Comparison disabled")
        return
    df = pd.read_csv(args.csv, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    if args.action == "prepare":
        model = prepare(engine, df)
        print("Validated comparison for", model["scope"], model["criterion"])
        if args.enable_comparison:
            print("Comparison only:", register(engine, model))
    else:
        result = report(engine, args.id, df)
        write_json(args.out, result)
        print("Hold reasons:", result["hold"], "Production unchanged")


if __name__ == "__main__":
    main()
