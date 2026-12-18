"""Causal MCT features and guarded pilot overlays. One state per physical tool life."""
import hashlib
import json
import math
from pathlib import Path
from statistics import median

KEYS = {
    "mct_nasa": ["smcAC","smcDC","vib_table","vib_spindle","AE_table","AE_spindle"],
    "mct_hmotp": [k+"_rms" for k in ("F_x","F_y","F_z","M_z","A_x","A_y","A_z")],
    "mct_stiehl": [k+"_rms" for k in ("force_x","force_y","force_z","torque_spindle")],
}
SCHEMA = 1
COMMON = 7


def observe(proc, row, state, step):
    """Reference is a relative anchor only, never a certified good cycle."""
    if type(step) is not int or step != state.get("step",0)+1:
        raise ValueError("tool_step must start at 1 and follow the last accepted cycle")
    keys = KEYS[proc]
    x = [float(row[k]) for k in keys]
    if any(not math.isfinite(t) or t<0 or t>1e9 for t in x):
        raise ValueError("Invalid MCT RMS signal")
    anchor = state.get("anchor",x)
    ratio = [max(-3.,min(3.,math.log((a+1e-6)/(b+1e-6)))) for a,b in zip(x,anchor)]
    level = median(ratio)
    last = state.get("recent",[])
    trend = level - median(last) if last else 0.
    spread = max(ratio)-min(ratio)
    load = state.get("load",0.)+math.exp(level)
    mean = state.get("mean",0.) + (level-state.get("mean",0.))/step
    stuck = [n+1 if a==b else 1 for a,b,n in zip(x,state.get("x",x),state.get("runs",[0]*len(x)))]
    suspects = [k for k,n in zip(keys,stuck) if n>=4]
    next_state = dict(step=step,anchor=anchor,x=x,runs=stuck,load=load,mean=mean,recent=(last+[level])[-4:])
    features = [math.log(step),math.log1p(load),level,trend,mean,spread,max(ratio)]+ratio
    return next_state, features, dict(step=step,relative_load=round(load,4),trend=round(trend,5),
        flat_channels=suspects,anchor="first_observation",unit="relative_exposure")


def shifted(values):
    # DC level shift warning only. A change of load can also cause this pattern.
    if len(values)<12:
        return False
    a,b=median(values[-12:-6]),median(values[-6:])
    return a>0 and b>1.30*a and sum(v>1.2*a for v in values[-6:])>=5


def probability(fit,values):
    if len(fit["coef"])!=len(values):
        raise ValueError("MCT feature schema changed")
    z=fit["intercept"]+sum(a*b for a,b in zip(fit["coef"],values))
    return 1/(1+math.exp(-max(-60.,min(60.,z))))


def blend(bundle,features,base):
    local=probability(bundle["local"],features)
    common=probability(bundle["common"],features[:COMMON])
    a,b,c=bundle["weights"]
    return a*base+b*local+c*common


def read_bundle(state,release_sha):
    pointer=Path(state)/"mct-active.json"
    if not pointer.is_file():
        return {}
    ref=json.loads(pointer.read_text(encoding="utf8"))
    if ref["release"]!=release_sha:
        return {}
    key=ref["sha256"]
    if len(key)!=64 or any(ch not in "0123456789abcdef" for ch in key):
        raise ValueError("Invalid MCT bundle id")
    raw=(Path(state)/"mct-overlays"/(key+".json")).read_bytes()
    if hashlib.sha256(raw).hexdigest()!=key:
        raise ValueError("MCT overlay integrity check failed")
    bundle=json.loads(raw)
    if bundle["schema"]!=SCHEMA or bundle["release"]!=release_sha:
        raise ValueError("MCT release mismatch")
    return bundle


def ratio_flag(ac,dc):
    # Fixed for NASA sensor scaling only. Not an engineering tolerance.
    return ac>0 and dc>4.6*ac


def ratio_watch(window):
    return len(window)>=5 and sum(window[-5:])>=3


def annotate(rows):
    states,window={},[]
    for row in rows:
        if row["alert"] is None:
            window=[]
            continue
        t=row["tool"]
        reference=states.get(t,{})
        v=row["sensors"]
        states[t],_,diag=observe("mct_nasa",v,reference,reference.get("step",0)+1)
        window=(window+[ratio_flag(v["smcAC"],v["smcDC"])])[-5:]
        diag["dc_shift"]=ratio_watch(window)
        row["watch"]=diag


def augment(db,engine,payload,result,scope):
    proc=result["process"]
    comparison=proc=="mct_stiehl" and payload.get("mct_comparison") is not None
    if comparison:
        result["mct_shadow"]={"status":"field_model_active" if result.get("field_model_id") or result.get("field_model_status") else "missing_tool"}
    if proc not in KEYS or result.get("field_model_id") or result.get("field_model_status"):
        return
    policy=read_bundle(engine.state,engine.release_sha256)
    monitor=(proc=="mct_nasa" and policy.get("dc_watch") and
             policy.get("dc_base_sha")==result.get("model_sha256"))
    candidate=policy.get("processes",{}).get(proc)
    tool=payload.get("tool_run_id")
    step=payload.get("tool_step")
    tracks=tool is not None or step is not None
    if not tracks and not monitor:
        return
    if tracks and (type(tool)!=str or not tool.strip() or len(tool)>120):
        raise ValueError("Supply a unique tool_run_id for each physical replacement")
    raw=payload["rows"][0]
    if "signals" in raw:
        from .pilot import mct_waveform
        raw=mct_waveform(raw)
    identity=json.dumps([engine.release_sha256,proc,scope,payload.get("demo",False)])
    db.execute("CREATE TABLE IF NOT EXISTS mct_trace(scope TEXT, tool TEXT, history TEXT, PRIMARY KEY(scope,tool))")
    def get(k,default):
        old=db.execute("SELECT history FROM mct_trace WHERE scope=? AND tool=?",(identity,k)).fetchone()
        return json.loads(old[0]) if old else default
    def save(k,v):
        db.execute("INSERT OR REPLACE INTO mct_trace VALUES(?,?,?)",(identity,k,json.dumps(v,allow_nan=False)))
    diag={}
    if tracks:
        observed=raw
        if candidate and proc!="mct_nasa":
            raw={k:max(lo,min(hi,float(raw[k]))) for k,(lo,hi) in candidate["bounds"].items()}
        previous=get(tool,{})
        state,x,diag=observe(proc,raw,previous,step)
        if comparison:
            from .mct_shadow import compare
            compare(db,engine,payload,result,scope,observed,previous,state)
        save(tool,state)
    if monitor:
        window=(get("",[])+[ratio_flag(float(raw["smcAC"]),float(raw["smcDC"]))])[-5:]
        save("",window)
        diag["dc_shift"]=ratio_watch(window)
    if tracks or diag.get("dc_shift"):
        result["mct_watch"]=diag
    if not tracks:
        return
    if not candidate or candidate.get("passed") is not True or candidate["base_sha"]!=result.get("model_sha256"):
        return
    row=result["rows"][0]
    if row.get("p") is None:
        return
    score=blend(candidate,x,row["p"])
    result["reference_rows"]=[dict(row)]
    row.update(p=score,risk=score,alert=score>candidate["threshold"],benchmark_alert=score>candidate["threshold"])
    result.update(decision_status="experimental_alert",mode="mct_temporal_pilot")
    diag.update(policy="temporal-v1",threshold=candidate["threshold"],base_score=result["reference_rows"][0]["p"])
