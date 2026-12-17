"""Reconstruct input summaries for comparing against a pinned release (not raw waveforms)."""
import hashlib
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd
import joblib

from .delivery import inspect_release
from .mct import STIEHL_UM, WEAR_UM
from .mct_watch import KEYS

HASH="a9d974cdadf6a00a847dd8ac05bd6ef65a08f927e32fa7356b3ae982f896b5cb"


def recover(cache,folder,state):
    release,_,routes,_=inspect_release(state.resolve())
    hashes=json.loads((cache/"frozen.json").read_text())
    def verify(p,h):
        if hashlib.sha256(p.read_bytes()).hexdigest()!=h:
            raise ValueError("Source checksum failed: "+p.name)
    verify(cache/"candidate.json",hashes["candidate_sha256"])
    for k in ("mct_stiehl","mct_hmotp"):
        verify(cache/(k+".npz"),hashes["cache"][k])
        frozen=np.load(cache/(k+".npz"),allow_pickle=False)
        adapter=json.loads((cache/"candidate.json").read_text())["adapters"][k]["preprocessing"]
        route=routes[k]
        model=release/route["model"]
        verify(model,route["sha256"])
        base=joblib.load(model)["preprocessing"]
        frame={}
        for i,c in enumerate(base["columns"]):
            j=adapter["columns"].index(c)
            if any(base[b][i]!=adapter[b][j] for b in ("std","mean")) or base["clip"]!=adapter["clip"]:
                raise ValueError("Preprocessing changed")
            if frozen["inputs"][:,j+len(adapter["columns"])].any():
                raise ValueError("Missing contracted channel")
            frame[c]=frozen["inputs"][:,j].astype(float)*base["std"][i]+base["mean"][i]
        df=pd.DataFrame(frame)
        if k=="mct_stiehl":
            verify(folder/"filelist.csv",HASH)
            meta=pd.read_csv(folder/"filelist.csv").sort_values(["machine","tool","run"]).reset_index(drop=True)
            assert np.array_equal("M"+meta.machine.astype(str),frozen["groups"])
            assert np.array_equal(meta.wear>=STIEHL_UM,frozen["target"])
            df=df.assign(file=meta.filename,machine=meta.machine,tool=meta.tool,run=meta.run,
                         wear_um=meta.wear,contact_min=meta.cumulated_tool_contact_time)
            out=folder/"stiehl_runs.csv"
        else:
            frames=[]
            for tool in sorted(set(frozen["groups"])):
                t=pd.read_csv(folder/"HMoTP"/("ToolWear"+tool+".csv"))
                frames.append(t.assign(tool_id=tool,cut_no=range(1,len(t)+1)))
            meta=pd.concat(frames,ignore_index=True)
            assert np.array_equal(meta.tool_id,frozen["groups"])
            assert np.array_equal(meta.Mean>=WEAR_UM,frozen["target"])
            df=df.assign(tool_id=meta.tool_id,cut_no=meta.cut_no,cut_id=meta.index,wear_um=meta.Mean,
                         wear_flute1_um=meta.Flute1,wear_flute2_um=meta.Flute2)
            out=folder/"hmotp_cuts.csv"
        if not np.isfinite(df[KEYS[k]]).all().all():raise ValueError("Invalid RMS")
        df.to_csv(out,index=False)
        print(out.name,len(df))


if __name__=="__main__":
    recover(Path(sys.argv[1]),Path(sys.argv[2]),Path("state"))
