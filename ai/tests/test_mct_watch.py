from pathlib import Path
from types import SimpleNamespace
import json
import sqlite3
import pandas as pd
import pytest

from mlng_ai import mct_watch as watch
from mlng_ai.mct_calibration import calibrate
from mlng_ai.mct_trial import challenge,gate
from mlng_ai.mct_benchmark import load_engine

def test_history_and_gaps():
    a=dict.fromkeys(watch.KEYS["mct_nasa"],1.)
    s={}
    for i in range(1,5):
        s,x,d=watch.observe("mct_nasa",a,s,i)
    assert len(d["flat_channels"])==6 and d["relative_load"]==4 and d["trend"]==0
    with pytest.raises(ValueError):watch.observe("mct_nasa",a,s,6)
    with pytest.raises(ValueError):watch.observe("mct_nasa",{**a,"smcAC":-1.},s,5)


def test_decoupled_signal_guard():
    assert not watch.ratio_watch([True]*4)
    assert watch.ratio_watch([False,False,True,True,True])
    assert not watch.ratio_flag(0.,12.)
    assert not watch.ratio_flag(1.,4.6)
    assert watch.ratio_flag(1.,4.7)
    r=challenge()
    assert r["detected_within_eight"]>=90 and r["false_runs"]<=5


def test_isolation(monkeypatch,tmp_path):
    db=sqlite3.connect(":memory:")
    engine=SimpleNamespace(state=tmp_path,release_sha256="v1")
    monkeypatch.setattr(watch,"read_bundle",lambda *a:dict(dc_watch=True,dc_base_sha="public"))
    def submit(tool,step,scope="A",demo=False,field=None):
        result=dict(process="mct_nasa",model_sha256="public",rows=[dict(p=.4,alert=False)],field_model_id=field)
        payload=dict(tool_run_id=tool,tool_step=step,demo=demo,rows=[{**dict.fromkeys(watch.KEYS["mct_nasa"],1.),"smcDC":6}])
        watch.augment(db,engine,payload,result,scope)
        assert result["rows"]==[dict(p=.4,alert=False)]
        return result.get("mct_watch")
    submit("A",1)
    submit("B",1)
    assert submit("A",2)["relative_load"]==2
    submit("A",3)
    assert not submit("A",1,"B")["dc_shift"]
    assert not submit("A",1,demo=True)["dc_shift"]
    assert submit("A",4)["dc_shift"]
    assert submit("A",5,field="local") is None
    with pytest.raises(ValueError):submit("A",6)


def test_pointer_fails_closed(tmp_path):
    (tmp_path/"mct-active.json").write_text(json.dumps(dict(release="v1",sha256="../bad")))
    assert watch.read_bundle(tmp_path,"v2")=={}
    with pytest.raises(ValueError):watch.read_bundle(tmp_path,"v1")


def test_calibration():
    rows=[]
    for i in range(100):
        y=int(i%5==0)
        rows.append(dict(machine_id="m1",program="R1",part_number="P",model_sha256="a"*64,tool_family="A",
                         lot_id=str(i//25),tool_run_id=str(i//25),cycle_id=str(i),inspection_id=str(i),
                         observed_at=f"2026-01-01T{i//60:02}:{i%60:02}:00Z",wear_label=y,
                         score=.7 if y else .2,old_threshold=.8))
    df=pd.DataFrame(rows)
    r=calibrate(df)[0]
    assert not r["hold"] and not r["applied"] and r["after"]["test"]["recall"]==1
    assert calibrate(df.assign(tool_run_id="same"))[0]["hold"]
    assert calibrate(df.assign(machine_id=df.lot_id))[0]["hold"]
    with pytest.raises(ValueError):calibrate(df.assign(inspection_id="same"))
    assert "source_replay_mismatch" in gate(r["before"],r["after"],False)


STATE=Path(__file__).resolve().parents[1]/"state"
@pytest.mark.skipif(not (STATE/"pilot-active.json").is_file(),reason="Installed pilot only")
def test_installed_release_replay(tmp_path):
    engine=load_engine(STATE,tmp_path)
    ctx=dict(machine_id="M",part_number="part",program="R1")
    req=dict(cycle_id="one",lot_id="L",context=ctx,rows=[dict.fromkeys(watch.KEYS["mct_nasa"],1.)],
             process="mct_nasa",tool_run_id="T01",tool_step=1,demo=True)
    a=engine.submit(req)
    assert a["mct_watch"]["step"]==1
    assert engine.submit(req)==a
    with pytest.raises(ValueError):engine.submit(dict(req,cycle_id="invalid",tool_step=3))
    assert engine.submit(dict(req,cycle_id="two",tool_step=2))["mct_watch"]["step"]==2
    assert engine.weekly_report()["field_events"]==0
