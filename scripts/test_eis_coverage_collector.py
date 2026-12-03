import datetime as dt
import tempfile
import unittest
from pathlib import Path
import eis_coverage_collector as c

class CoverageTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.db=c.connect(Path(self.tmp.name)/"test.sqlite")
        c.init(self.db)
        self.cfg=dict(start="2026-11-18",regions=["06","77"],types=["epNotificationEF2020"],minute=80,hour=3600,workers=16)
    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()
    def test_plan_and_restart(self):
        now=dt.datetime(2026,12,2,12,tzinfo=c.UTC)
        c.plan(self.db,self.cfg,now)
        self.assertEqual(self.db.execute("SELECT count(*) FROM cells WHERE hour='day'").fetchone()[0],28)
        count=c.summary(self.db)["total"]
        c.plan(self.db,self.cfg,now)
        self.assertEqual(c.summary(self.db)["total"],count)
    def test_failure_and_dedup(self):
        c.plan(self.db,self.cfg,dt.datetime(2026,12,2,12,tzinfo=c.UTC))
        keys=self.db.execute("SELECT day,hour,region,target FROM cells LIMIT 2").fetchall()
        c.finish(self.db,keys[0],(None,"EIS code 0",1),now=100)
        self.assertEqual(c.summary(self.db)["states"]["retry"],1)
        for key in keys:
            c.finish(self.db,key,({("123","abc")},None,1))
        s=c.summary(self.db)
        self.assertEqual(s["unique_tenders"],1)
        self.assertEqual(s["unique_notices"],1)
        self.assertEqual(s["completed"],2)
    def test_midnight(self):
        c.plan(self.db,self.cfg,dt.datetime(2026,12,2,1,tzinfo=c.UTC))
        self.assertEqual(self.db.execute("SELECT max(day) FROM cells WHERE hour='day'").fetchone()[0],"2026-11-30")
        self.assertEqual(self.db.execute("SELECT max(day) FROM cells WHERE hour!='day'").fetchone()[0],"2026-12-01")
    def test_quota_validation(self):
        c.validate(self.cfg)
        with self.assertRaises(ValueError):
            c.validate(dict(self.cfg,hour=4001))
    def test_quota_persist(self):
        limiter=c.Limiter(80,3600,self.db)
        limiter.acquire("soap")
        self.assertEqual(c.summary(self.db)["requests"],{"soap":1})
        again=c.Limiter(80,3600,self.db)
        self.assertEqual(len(again.events),1)

if __name__=="__main__":
    unittest.main()
