"""Generate anonymous, aggregate-only fixed Factory Lab comparisons."""
import json
from pathlib import Path

root=Path(__file__).resolve().parents[1]
report=json.loads((root/"ai/reports/mct-trial/report.json").read_text(encoding="utf8"))
snapshot=json.loads((root/"factory-lab/data/wear-42.json").read_text(encoding="utf8"))
runs=report["runs"]
assert len(runs)==80 and all(x["hold"] for x in report["results"].values())
assert report["dc_watch"]
assert all((r["mode"]=="drift")==bool(r["before"]["ratio_warning"]) for r in runs)
result={"sha":snapshot["sha"],"pairs":[],"guard":report["ratio_challenge"],"field_validated":False}
for mode in ("standard","wear","drift","offline"):
    for cap in (12,20):
        subset=[r for r in runs if r["mode"]==mode and r["cap"]==cap]
        assert sorted(t["seed"] for t in subset)==list(range(42,52))
        row=dict(mode=mode,cap=cap,count=len(subset))
        for v in ("before","after"):
            row[v]={k:sum(r[v][k] for r in subset) for k in ("over","checks","replacements","fp","tp","fn")}
        result["pairs"].append(row)
(root/"factory-lab/trial.json").write_text(json.dumps(result,indent=2)+"\n",encoding="utf8",newline="\n")
