"""Reproduce Factory Lab's published Stiehl comparisons through the installed PilotEngine."""

import argparse
import json
import tempfile
from pathlib import Path

import pandas as pd

from .mct import stiehl_table, STIEHL_UM
from .mct_benchmark import load_engine
from .mct_comparison import prepare, disable
from .mct_shadow import PROCESS, register
from .mct_transfer import verify_stiehl
from .pilot import write_json


def replay(engine, folder, study):
    _, raw = stiehl_table(folder / "stiehl_runs.csv")
    verify_stiehl(raw, folder / "filelist.csv")
    # Only the ordering of these synthetic replay timestamps is used.
    raw["observed_at"] = pd.date_range("2000-01-01", periods=len(raw), freq="min", tz="UTC").astype(str)
    raw["cycle_id"] = raw.file
    raw["inspection_id"] = raw.file
    raw["wear_label"] = raw.tool_ng.astype(int)
    raw["tool_step"] = raw.groupby("tool_id").cumcount() + 1
    raw["contact_time"] = raw.contact_min
    raw["lot_id"] = raw["tool_run_id"] = raw.tool_id
    raw["criterion"] = f"Stiehl VB >= {STIEHL_UM} um"
    raw["part_number"] = "study"
    raw["program"] = "replay-v1"
    info = dict(tool_family="study", unit="source", force_unit="N", torque_unit="N*m")
    for k, v in info.items():
        raw[k] = v
    features = engine.contract(PROCESS)["required_features"]
    summary = []
    if len(study["machines"]) != 3 or len({m["machine"] for m in study["machines"]}) != 3:
        raise ValueError("Expected three machines")
    for m in study["machines"]:
        group = raw[raw.machine_id == m["machine"]]
        train = group[group.tool_id != m["tool"]]
        test = group[group.tool_id == m["tool"]]
        model = prepare(engine, train, demo=True)
        key = register(engine, model)
        context = dict(machine_id=m["machine"], part_number="study", program="replay-v1")
        counts = dict(
            machine=m["machine"],
            tool=m["tool"],
            cycles=0,
            positives=0,
            prior_tp=0,
            tp=0,
            prior_fp=0,
            fp=0,
            lost=0,
        )
        for row, ref, decision in zip(test.to_dict("records"), m["rows"], m["confirmed"], strict=True):
            payload = dict(
                process=PROCESS,
                demo=True,
                context=context,
                lot_id=row["lot_id"],
                cycle_id=row["cycle_id"],
                tool_run_id=row["tool_id"],
                tool_step=row["tool_step"],
                observed_at=row["observed_at"],
                rows=[{k: row[k] for k in features}],
                mct_comparison=dict(info, contact_time=row["contact_time"]),
            )
            before = engine.predict(PROCESS, payload["rows"], context)["rows"]
            r = engine.submit(payload)
            out = r["mct_shadow"]
            if before != r["rows"] or out["status"] != "shadow" or out["id"] != key:
                raise ValueError(f"Production or comparison mismatch {row['cycle_id']} {out}")
            if [
                row["run"],
                row["contact_time"],
                row["wear_um"],
                out["scheduled"],
                out["prior"],
                out["confirmed"],
            ] != [ref[0], ref[1], *ref[3:], decision]:
                raise ValueError(f"Factory Lab mismatch {row['cycle_id']} {out} {ref} {decision}")
            counts["cycles"] += 1
            counts["positives"] += row["wear_label"]
            category = "tp" if row["wear_label"] else "fp"
            counts["prior_" + category] += int(out["prior"])
            counts[category] += int(out["confirmed"])
            counts["lost"] += int(row["wear_label"] and out["prior"] and not out["confirmed"])
        disable(engine, key)
        print(counts, flush=True)
        summary.append(counts)
    if sum(c["cycles"] for c in summary) != 2175:
        raise ValueError("Unexpected coverage")
    return dict(release=engine.release_sha256, results=summary, production_changed=False, applied=False)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("folder", type=Path)
    p.add_argument("--state", type=Path, default=Path("state"))
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    study = json.loads(
        (Path(__file__).resolve().parents[2] / "factory-lab/study.json").read_text(encoding="utf8")
    )
    with tempfile.TemporaryDirectory() as tmp:
        write_json(args.out, replay(load_engine(args.state, Path(tmp)), args.folder, study))
