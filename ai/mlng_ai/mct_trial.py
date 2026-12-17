"""Offline comparison. No test labels are used to create or select candidates."""
from pathlib import Path
import argparse
import hashlib
import json
import tempfile
import numpy as np
import joblib
from sklearn.linear_model import LogisticRegression
from threadpoolctl import threadpool_limits

from .adapters import standardize
from .evaluate_processes import metrics
from .mct import hmotp_table, nasa_table, stiehl_table
from .mct_watch import observe, shifted, blend, probability, COMMON, SCHEMA
from .mct_benchmark import load_engine
from .pilot import write_json

# Pilot assumptions, not measured factory economics.
WEIGHTS=((1,0,0),(.75,.25,0),(.5,.5,0),(.25,.75,0),(0,1,0),(.5,.25,.25),(.25,.5,.25),(0,.5,.5))
MISS=20000
CHECK=4000
GATE=dict(min_auc=.75,min_recall=.50,max_fpr=.05,min_normals=19,min_positives=10,
          max_auc_drop=.02,noninferior_recall_and_fpr=True,require_lower_test_loss=True)


def dataset(engine,proc,table,raw):
    manifest=engine.manifest["mct_evaluation"][proc]
    route=engine.router.routes()[proc]
    model_path=engine.release/route["model"]
    if hashlib.sha256(model_path.read_bytes()).hexdigest()!=route["sha256"]:
        raise ValueError("Active model integrity failure")
    artifact=joblib.load(model_path)
    if proc=="mct_stiehl":
        groups=raw.machine_id.to_numpy(str)
    else:
        groups=raw.tool_id.to_numpy(str)
    split={s:np.isin(groups,g) for s,g in manifest["groups"].items()}
    if not np.all(sum(v.astype(int) for v in split.values())==1):
        raise ValueError("Invalid partition")
    cols=route["feature_columns"]
    frame=table.df[cols]
    y=table.df.tool_ng.to_numpy(int)
    valid=np.isfinite(frame.to_numpy(float)).all(1)
    base=artifact["model"].predict_proba(standardize(frame,artifact["preprocessing"]))[:,1]
    threshold=artifact["threshold"]
    match=True
    for s in ("validation","test"):
        mask=split[s]
        original=engine.manifest["processes"][proc][s]
        replay=metrics(y[mask],base[mask],threshold)
        match &= all(original[k]==replay[k] for k in ("rows","tp","tn","fp","fn")) and abs(original["auc"]-replay["auc"])<1e-6
    life=raw.tool_id.to_numpy(str)
    states={}
    features=[]
    for t,row,good in zip(life,frame.to_dict("records"),valid):
        state=states.get(t,{})
        if not good:
            features.append(None)
            continue
        states[t],x,_=observe(proc,row,state,state.get('step',0)+1)
        features.append(x)
    bounds={k:[mu+min(artifact["preprocessing"]["clip"])*sd,mu+max(artifact["preprocessing"]["clip"])*sd]
            for k,mu,sd in zip(cols,artifact["preprocessing"]["mean"],artifact["preprocessing"]["std"])}
    return dict(bounds=bounds,x=np.array([x for x in features if x is not None]),base=base[valid],y=y[valid],life=life[valid],
                threshold=threshold,base_sha=route["sha256"],split={s:m[valid] for s,m in split.items()},
                match=bool(match),missing=int((~valid).sum()),groups=manifest["groups"])


def fit(x,y,sample_weight=None):
    center=x.mean(0)
    scale=x.std(0)
    scale[scale<1e-8]=1
    m=LogisticRegression(C=.25,max_iter=2000,random_state=42)
    m.fit((x-center)/scale,y,sample_weight=sample_weight)
    coef=m.coef_[0]/scale
    return dict(coef=coef.tolist(),intercept=float(m.intercept_[0]-center@coef))


def assess(y,p,t):
    m=metrics(y,p,t)
    m["loss"]=m["fn"]*MISS+(m["tp"]+m["fp"])*CHECK
    return m


def choose(y,scores,base,old_t):
    # Minimize assumed inspection + miss costs, constrained by a validation-only FPR ceiling.
    options=[]
    for w in WEIGHTS:
        p=scores@w
        thresholds=[v for v in np.unique(p) if v>=np.quantile(p[y==0],.95,method="higher")]
        if w[0]==1:thresholds.append(old_t)
        auc=metrics(y,p,0.)["auc"]
        for t in thresholds:
            alert=p>t
            fp=int(alert[y==0].sum())
            if fp>(y==0).sum()*.05:continue
            fn=int((~alert[y==1]).sum())
            options.append(((fn*MISS+int(alert.sum())*CHECK,fp,-auc,-w[0],float(t)),w))
    key,w=min(options,key=lambda v:v[0])
    return w,key[-1]


def gate(before,after,match):
    reasons=[] if match else ["source_replay_mismatch"]
    for s in ("validation","test"):
        a,b=before[s],after[s]
        checks={"support":b["negatives"]>=19 and b["positives"]>=10,
                "recall":b["recall"]>=max(.50,a["recall"]),
                "fpr":b["false_positive_rate"]<=min(.05,a["false_positive_rate"]),
                "auc":b["auc"]>=max(.75,a["auc"]-.02),
                "loss":b["loss"]<=a["loss"] if s=="validation" else b["loss"]<a["loss"]}
        reasons.extend(s+"_"+k for k,ok in checks.items() if not ok)
    return reasons


def evaluate(d,common):
    x,y,base=d["x"],d["y"],d["base"]
    tr,val,test=(d["split"][s] for s in ("train","validation","test"))
    local=fit(x[tr],y[tr])
    design=np.column_stack((base,[probability(local,v) for v in x],[probability(common,v[:COMMON]) for v in x]))
    w,t=choose(y[val],design[val],base[val],d["threshold"])
    bundle=dict(local=local,common=common,threshold=t,weights=w,base_sha=d["base_sha"],bounds=d["bounds"])
    pred=np.array([blend(bundle,a,b) for a,b in zip(x,base)])
    before,after,tools={},{},{}
    for s,mask in (("validation",val),("test",test)):
        before[s]=assess(y[mask],base[mask],d["threshold"])
        after[s]=assess(y[mask],pred[mask],t)
    for tool in sorted(set(d["life"][test])):
        mask=test&(d["life"]==tool)
        tools[str(tool)]=dict(before=assess(y[mask],base[mask],d["threshold"]),after=assess(y[mask],pred[mask],t))
    hold=gate(before,after,d["match"])
    if any(m["after"]["fn"]>m["before"]["fn"] for m in tools.values()):
        hold.append("tool_miss_regression")
    report=dict(before=before,after=after,weights=w,tools=tools,hold=hold,
                source_match=d["match"],missing=d["missing"],groups=d["groups"])
    return report,bundle


def lab_pair(site,bundle):
    # Recompute the whole policy path because changing a tool changes all following sensor rows.
    from .mct_benchmark import CHANNELS, summarize
    from .mct_watch import ratio_flag, ratio_watch
    runs=[]
    for seed in range(42,52):
        normal=json.loads((site/f"standard-{seed}.json").read_text())
        for mode in ("standard","wear","drift","offline"):
            src=normal if mode in ("standard","offline") else json.loads((site/f"{mode}-{seed}.json").read_text())
            if src["sha"]!=bundle["base_sha"]:raise ValueError("Lab snapshots do not match installed model")
            for cap in (12,20):
                pair=dict(seed=seed,mode=mode,cap=cap)
                for version in ("before","after"):
                    age,serial,minute=0,1,0
                    state,dc,rows,flags={},[],[],[]
                    for i,batch in enumerate(src["rows"]):
                        v=batch[age]
                        age+=1
                        minute+=5
                        vb=v[0]
                        missing=mode=="offline" and 24<=i<28
                        dc.append(v[2])
                        flags=[] if missing else (flags+[ratio_flag(v[1],v[2])])[-5:]
                        if missing:
                            alarm=None
                        else:
                            state,x,_=observe("mct_nasa",dict(zip(CHANNELS,v[1:7])),state,state.get("step",0)+1)
                            alarm=v[8] if version=="before" else blend(bundle,x,v[7])>bundle["threshold"]
                        inspect=alarm is not False
                        change=age>=cap or (inspect and vb>=src["limit"])
                        rows.append(dict(tool=serial,minute=minute,alert=alarm,vb=vb,inspect=inspect,replace=change,
                                         shift=shifted(dc),bias=ratio_watch(flags)))
                        minute+=2*int(inspect)+8*int(change)
                        if change:
                            serial+=1
                            age=0
                            state={}
                    m=summarize(rows)
                    m.update(cost=m["checks"]*CHECK+m["replacements"]*62000+m["over"]*MISS,
                             ratio_warning=next((i+1 for i,r in enumerate(rows) if r["bias"]),None),
                             dc_warning=next((i+1 for i,r in enumerate(rows) if r["shift"]),None))
                    pair[version]=m
                runs.append(pair)
    return runs


def challenge():
    """New paired perturbations, never used to adjust ratio, window or alarm rules."""
    import random
    from .mct_benchmark import replay
    from .mct_watch import ratio_flag,ratio_watch
    pool=[r["sensors"] for r in replay() if r["tool"]>="T13" and None not in r["sensors"].values()]
    hit=false=0
    delays=[]
    for seed in range(7100,7200):
        rng=random.Random(seed)
        start=rng.randint(14,42)
        factor=rng.choice([1.45,1.55,1.65])
        control,changed=[],[]
        for i in range(72):
            r=rng.choice(pool)
            ac=r["smcAC"]*rng.uniform(.92,1.08)
            dc=r["smcDC"]*rng.uniform(.92,1.08)
            control.append(ratio_flag(ac,dc))
            changed.append(ratio_flag(ac,dc*factor if start<=i<start+12 else dc))
        if any(ratio_watch(control[:i+1]) for i in range(72)):false+=1
        delay=next((j+1 for j in range(8) if ratio_watch(changed[:start+j+1])),None)
        if delay:
            hit+=1
            delays.append(delay)
    return dict(detected_within_eight=hit,false_runs=false,pairs=100,median_cycles=float(np.median(delays)) if delays else None)


def trial(state,folder,site,out,install=False):
    with tempfile.TemporaryDirectory() as tmp,threadpool_limits(limits=3):
        engine=load_engine(state.resolve(),Path(tmp))
        data={"mct_nasa":dataset(engine,"mct_nasa",*nasa_table())}
        for proc,fn,loader in (("mct_hmotp","hmotp_cuts.csv",hmotp_table),("mct_stiehl","stiehl_runs.csv",stiehl_table)):
            if (folder/fn).is_file():data[proc]=dataset(engine,proc,*loader(folder/fn))
        train=[(d["x"][d["split"]["train"],:COMMON],d["y"][d["split"]["train"]]) for d in data.values() if d["match"]]
        common=fit(np.vstack([x for x,y in train]),np.concatenate([y for x,y in train]),
                   np.concatenate([np.full(len(y),100/len(y)) for x,y in train]))
        results,models={},{}
        for proc,d in data.items():
            results[proc],models[proc]=evaluate(d,common)
        runs=lab_pair(site,models["mct_nasa"])
        if any(r["after"][k]>r["before"][k] for r in runs for k in ("over","cost")):
            results["mct_nasa"]["hold"].append("simulation_regression")
        # Watch is informational only. No change of classifier, threshold or operator decision.
        controls=[r for r in runs if r["mode"]!="drift"]
        dc=dict(detected=sum(25<=int(r["before"]["dc_warning"] or 0)<=36 for r in runs if r["mode"]=="drift"),
                false_runs=sum(bool(r["before"]["dc_warning"]) for r in controls))
        guard=challenge()
        monitor=guard["detected_within_eight"]>=90 and guard["false_runs"]<=5
        if not all(d["match"] for d in data.values()):raise ValueError("Cannot reproduce original scores")
        for proc,m in models.items():m["passed"]=not results[proc]["hold"]
        report=dict(schema=SCHEMA,gate=GATE,loss_assumptions=dict(miss=MISS,check=CHECK),
                    results=results,legacy_step_watch=dc,ratio_challenge=guard,dc_watch=monitor,runs=runs)
        write_json(out/"report.json",report)
        write_json(out/"candidates.json",models)
        print(json.dumps({p:[r["weights"],r["hold"],r["after"]["test"]] for p,r in results.items()}))
        print(dc,guard)
        if install:
            if not monitor or any((r["mode"]=="drift") != bool(r["before"]["ratio_warning"]) for r in runs):
                raise ValueError("Monitoring gate failed")
            if len(data)!=3:raise ValueError("Incomplete MCT sources; no installation")
            if json.loads((state/"pilot-active.json").read_text())["sha256"]!=engine.release_sha256:
                raise ValueError("Active release changed")
            passed={p:m for p,m in models.items() if m["passed"]}
            raw=json.dumps(dict(release=engine.release_sha256,schema=SCHEMA,dc_watch=monitor,dc_base_sha=data["mct_nasa"]["base_sha"],processes=passed),
                           sort_keys=True,allow_nan=False).encode()
            sha=hashlib.sha256(raw).hexdigest()
            path=state/"mct-overlays"/(sha+".json")
            path.parent.mkdir(exist_ok=True)
            if not path.exists():path.write_bytes(raw)
            if path.read_bytes()!=raw:raise ValueError("Bundle mismatch")
            active=state/"mct-active.json"
            if active.exists():
                previous=json.loads(active.read_text())
                if previous["sha256"]==sha:return
                raise ValueError("Existing overlay requires a separate approval")
            if passed:
                raise ValueError("Newly passing classifiers require full online equivalence validation before promotion")
            if monitor:
                write_json(active,dict(release=engine.release_sha256,sha256=sha))
                print("Installed",sha,list(passed),"dc_watch",monitor)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("folder",type=Path)
    parser.add_argument("--state",type=Path,default=Path("state"))
    parser.add_argument("--out",type=Path,default=Path("reports/mct-trial"))
    parser.add_argument("--install",action="store_true")
    args=parser.parse_args()
    trial(args.state,args.folder,Path(__file__).resolve().parents[2]/"factory-lab/data",args.out,args.install)
