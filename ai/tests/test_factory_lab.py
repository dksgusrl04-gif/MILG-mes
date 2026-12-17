"""Regression checks for the isolated factory simulator."""
import tempfile
import unittest
from pathlib import Path

from mlng_ai import factory_lab as lab

STATE = Path(lab.HERE).parent / "state"
HEADER = ",".join(lab.COLUMNS) + "\n"
ROW = "A,L,T,1,1,3,.3,.3,.1,.1,0.14\n"


class InputTests(unittest.TestCase):
    def test_bad_csv(self):
        for bad in (ROW+ROW, ROW+ROW.replace('A','B'), ROW.replace('.3','inf'),
                    ROW.replace('A,',','), ROW.replace('.1','NaN'), ROW.replace('T,','')):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                lab.parse_csv(HEADER+bad)

    def test_settings(self):
        for case in ({"mode":"other"}, {"seed":True}, {"interval":0}, {"jobs":10000}, {"state":"live"}):
            with self.assertRaises(ValueError):
                lab.validate(case)

    def test_independent_denominators(self):
        rows = [dict(tool='T',minute=i,alert=a,vb=v) for i,(a,v) in enumerate(
            [(False,.1),(True,.1),(False,.2),(True,.3),(None,.4),(True,None)])]
        result = lab.summarize(rows)
        for k in ('tn','tp','fn','fp','unknown','unlabelled','lead','lead_tools'):
            self.assertEqual(result[k], 1, k)


@unittest.skipUnless((STATE/"pilot-active.json").exists(), "Local release required")
class InstalledEngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.engine = lab.load_engine(STATE, Path(tmp.name))

    def test_label_excluded_and_missing_sensor_abstains(self):
        rows = lab.parse_csv(HEADER+ROW+ROW.replace('A,L,T,1','B,L,T,2').replace('0.14','0.4')
                             +ROW.replace('A,L,T,1','C,L,T,3').replace(',.3,',',,'))
        lab.score(self.engine, rows)
        self.assertEqual(rows[0]["score"], rows[1]["score"])
        self.assertIsNone(rows[2]["alert"])
        self.assertIsNone(rows[2]["score"])

    def test_reproducible_and_unknown_checked(self):
        a,b = [lab.experiment(self.engine,dict(mode="offline")) for _ in range(2)]
        self.assertNotEqual(a["id"], b["id"])
        self.assertEqual(a["metrics"], b["metrics"])
        self.assertEqual(a["metrics"]["unknown"],4)
        self.assertEqual([r["score"] for r in a["rows"]],[r["score"] for r in b["rows"]])
        self.assertTrue(all(r["inspect"] for r in a["rows"] if r["alert"] is None))
        self.assertTrue(all(r["age"]<=12 for r in a["rows"]))

    def test_decisions_and_isolation(self):
        before = (STATE/"pilot-active.json").read_bytes()
        session = lab.Lab(self.engine)
        for decision in ("defer", "replace"):
            run = session.handle("/api/run", {})
            i = next(i for i,r in enumerate(run["rows"][:-1]) if r["alert"] and r["age"]<12)
            row, old = run["rows"][i:i+2]
            base = run["fixed"].copy()
            event = row["event"]
            req = dict(event_id=event,choice=decision)
            with self.assertRaises(ValueError):
                session.handle("/api/decision", req)
            pred = session.handle("/api/cycle", dict(cycle_id=event))
            self.assertEqual(row["score"], pred["rows"][0]["p"])
            review = session.handle("/api/review", dict(event_id=event,action="investigate",actor="lab"))
            req.update(review_id=review["review_id"])
            new = session.handle("/api/decision", req)
            self.assertEqual(new["fixed"],base)
            self.assertEqual(new["rows"][i+1]["tool"] == row["tool"], decision=="defer")
            self.assertEqual(new["rows"][i]["sensors"],row["sensors"])
            self.assertEqual(new["rows"][i+1]["minute"]-row["minute"],7 if decision=="defer" else 15)
            with self.assertRaises(ValueError):
                session.handle("/api/cycle",dict(cycle_id=old["event"]))
            with self.assertRaises(ValueError):
                session.handle("/api/decision",req)
        session.handle("/api/run", {"config":{"mode":"nasa"}})
        with self.assertRaises(ValueError):
            session.handle("/api/cycle",dict(cycle_id=event))
        weekly = self.engine.weekly_report()
        self.assertEqual(weekly["field_events"],0)
        self.assertGreaterEqual(weekly["demo_events"],2)
        self.assertEqual((STATE/"pilot-active.json").read_bytes(),before)
