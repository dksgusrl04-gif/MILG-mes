"""Local offline calibration by equipment, versioned program and tool family.
Input must contain independently inspected, already scored, post-training cycles.
"""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd
from .mct_trial import assess, gate, CHECK, MISS
from .pilot import write_json

GROUP=["machine_id","part_number","program","tool_family","model_sha256"]
REQUIRED=GROUP+["cycle_id","observed_at","lot_id","tool_run_id","wear_label","score","old_threshold","inspection_id"]


def calibrate(frame):
    if not set(REQUIRED)<=set(frame):
        raise ValueError("Expected columns "+",".join(REQUIRED))
    df=frame[REQUIRED].copy()
    if df.isna().any().any() or any((df[k].astype(str).str.strip()=="").any() for k in REQUIRED):
        raise ValueError("Empty calibration fields")
    if df.cycle_id.duplicated().any() or df.inspection_id.duplicated().any():
        raise ValueError("Duplicate cycle or inspection")
    df.observed_at=pd.to_datetime(df.observed_at,utc=True,errors="raise")
    for col in ("wear_label","score","old_threshold"):
        df[col]=pd.to_numeric(df[col],errors="raise")
        if not df[col].between(0,1).all():raise ValueError("Invalid "+col)
    if not df.wear_label.isin([0,1]).all():raise ValueError("Invalid label")
    results=[]
    for key,g in df.groupby(GROUP):
        row=dict(scope=dict(zip(GROUP,map(str,key))),hold=[],applied=False)
        results.append(row)
        g=g.sort_values("observed_at")
        lots=g.lot_id.unique()
        if len(lots)<4 or g.old_threshold.nunique()!=1:
            row["hold"].append("need_four_lots_and_one_model_threshold")
            continue
        a=g[g.lot_id.isin(lots[:len(lots)//2])]
        b=g[~g.index.isin(a.index)]
        if a.observed_at.max()>=b.observed_at.min() or set(a.tool_run_id)&set(b.tool_run_id):
            row["hold"].append("time_or_tool_overlap")
            continue
        if any((v.wear_label==0).sum()<19 or (v.wear_label==1).sum()<10 for v in (a,b)):
            row["hold"].append("insufficient_confirmed_labels")
            continue
        scores=a.score.to_numpy()
        y=a.wear_label.to_numpy()
        ceiling=np.quantile(scores[y==0],.95,method="higher")
        eligible=np.unique(scores[scores>=ceiling])
        def objective(t):
            alarms=scores>t
            return (int(((y==1)&~alarms).sum())*MISS+int(alarms.sum())*CHECK,-t)
        threshold=float(min(eligible,key=objective))
        before,after={},{}
        for name,gp in (("validation",a),("test",b)):
            before[name]=assess(gp.wear_label,gp.score,float(gp.old_threshold.iloc[0]))
            after[name]=assess(gp.wear_label,gp.score,threshold)
        row.update(before=before,after=after,hold=gate(before,after,True),candidate_threshold=threshold)
    return results


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("csv",type=Path)
    p.add_argument("out",type=Path)
    args=p.parse_args()
    write_json(args.out,calibrate(pd.read_csv(args.csv,dtype=str)))
