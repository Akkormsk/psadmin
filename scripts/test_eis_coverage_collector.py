import datetime as dt
import tempfile
import threading
import time
import unittest
import uuid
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
        self.assertEqual(c.summary(self.db)["requests_last_minute"],1)
        self.assertEqual(c.summary(self.db)["requests_last_hour"],1)
        again=c.Limiter(80,3600,self.db)
        self.assertEqual(len(again.events),1)
    def test_region_directory_is_complete_and_normalized(self):
        options=["<option value='01'>Region 1</option>",
                 "<option value='02000000000'>Region 2</option>"]
        options.extend(f"<option value='{code:02d}'>Region {code}</option>" for code in range(3,81))
        regions=c.parse_regions("<select>"+"".join(options)+"</select>")
        self.assertEqual(regions[0]["code"],"01")
        self.assertEqual(regions[1]["code"],"02")
        self.assertEqual(len(regions),80)
        unclosed="<select>"+"".join(option.rsplit("</option>",1)[0] for option in options)+"</select>"
        self.assertEqual(len(c.parse_regions(unclosed)),80)
        region_items="".join(f"<li id='{code:02d}000000000'>Region {code}</li>" for code in range(1,81))
        self.assertEqual(len(c.parse_regions("<ul>"+region_items+"</ul>")),80)
        with self.assertRaises(ValueError):
            c.parse_regions("<select><option value='01'>Only one</option></select>")
    def test_dynamic_nsi_filters_actual_public_priz(self):
        xml=b"""<export>
        <item><documentType>notice44</documentType><documentName>Notice</documentName><subsystem>PRIZ</subsystem><actual>true</actual><distributedPublicly>true</distributedPublicly></item>
        <nsiDocumentTypes><documentType>privateNotice</documentType><documentName>Private</documentName><subsystemType>PRIZ</subsystemType><isActual>true</isActual><isDistributedPublicly>false</isDistributedPublicly></nsiDocumentTypes>
        <nsiDocumentTypes><documentType>oldNotice</documentType><documentName>Old</documentName><subsystemType>PRIZ</subsystemType><isActual>false</isActual><isDistributedPublicly>true</isDistributedPublicly></nsiDocumentTypes>
        <nsiDocumentTypes><documentType>otherLaw</documentType><documentName>Other</documentName><subsystemType>RI223</subsystemType><isActual>true</isActual><isDistributedPublicly>true</isDistributedPublicly></nsiDocumentTypes>
        </export>"""
        self.assertEqual(c.parse_public_priz_types(xml),{"notice44":"Notice"})
    def test_nsi_response_correlation_and_error(self):
        request_id=str(uuid.uuid4())
        response=f"""<s:Envelope xmlns:s="{c.p.SOAP}" xmlns:w="{c.p.WS}"><s:Body>
        <w:getNsiResponse><index><refId>{request_id}</refId></index>
        <dataInfo><archiveUrl>https://int.zakupki.gov.ru/archive.zip</archiveUrl><nsiVersion>current</nsiVersion></dataInfo>
        </w:getNsiResponse></s:Body></s:Envelope>""".encode()
        urls,error=c.decode_nsi_response(response,request_id)
        self.assertEqual(urls,["https://int.zakupki.gov.ru/archive.zip"])
        self.assertIsNone(error)
        mismatch=response.replace(request_id.encode(),str(uuid.uuid4()).encode())
        with self.assertRaises(c.p.SafeError):
            c.decode_nsi_response(mismatch,request_id)
        failed=f"""<s:Envelope xmlns:s="{c.p.SOAP}" xmlns:w="{c.p.WS}"><s:Body>
        <w:getNsiResponse><index><refId>{request_id}</refId></index>
        <dataInfo><errorInfo><code>13</code><message>Quota</message></errorInfo></dataInfo>
        </w:getNsiResponse></s:Body></s:Envelope>""".encode()
        self.assertEqual(c.decode_nsi_response(failed,request_id),([], "13"))
    def test_oversized_daily_cell_splits_and_block_stops(self):
        c.plan(self.db,self.cfg,dt.datetime(2026,12,2,12,tzinfo=c.UTC))
        key=self.db.execute("SELECT day,hour,region,target FROM cells WHERE hour='day' LIMIT 1").fetchone()
        c.finish(self.db,key,(None,"EIS code 33",1),now=100)
        self.assertEqual(self.db.execute("SELECT status FROM cells WHERE day=? AND hour='day' AND region=? AND target=?",(key[0],key[2],key[3])).fetchone()[0],"split")
        self.assertEqual(self.db.execute("SELECT count(*) FROM cells WHERE day=? AND hour!='day' AND region=? AND target=?",(key[0],key[2],key[3])).fetchone()[0],24)
        hourly=(key[0],"0",key[2],key[3])
        c.finish(self.db,hourly,(None,"EIS code 24",1),now=100)
        self.assertEqual(c.summary(self.db)["collector_status"],"blocked")
        self.assertTrue(c.Limiter(80,3600,self.db).stopped)
    def test_archive_stats_persist(self):
        c.record_archive_stats(self.db,{"bytes":1024,"xml":2,"notices":3})
        c.record_archive_stats(self.db,{"bytes":512,"xml":1,"notices":4})
        status=c.summary(self.db)
        self.assertEqual(status["archives"],2)
        self.assertEqual(status["archive_bytes"],1536)
        self.assertEqual(status["xml_files"],3)
        self.assertEqual(status["archive_notice_occurrences"],7)
    def test_archive_records_survive_incomplete_cell(self):
        records=set()
        def partial_fetch(url,request_id,target,found):
            found.add(("123","archive-digest"))
            raise RuntimeError("archive failed after parsing")
        fetch=c.persist_fetch_progress(partial_fetch,self.db,threading.Lock())
        with self.assertRaises(RuntimeError):
            fetch("url","request","target",records)
        c.plan(self.db,self.cfg,dt.datetime(2026,12,2,12,tzinfo=c.UTC))
        key=self.db.execute("SELECT day,hour,region,target FROM cells LIMIT 1").fetchone()
        c.finish(self.db,key,(None,"preparation timeout",1),now=100)
        status=c.summary(self.db)
        self.assertEqual(status["unique_tenders"],1)
        self.assertEqual(status["unique_notices"],1)
    def test_restart_requeues_interrupted_cells(self):
        c.plan(self.db,self.cfg,dt.datetime(2026,12,2,12,tzinfo=c.UTC))
        key=self.db.execute("SELECT day,hour,region,target FROM cells LIMIT 1").fetchone()
        self.db.execute("UPDATE cells SET status='in_progress' WHERE day=? AND hour=? AND region=? AND target=?",key)
        self.db.commit()
        c.recover_interrupted_cells(self.db)
        row=self.db.execute("SELECT status,attempts,error FROM cells WHERE day=? AND hour=? AND region=? AND target=?",key).fetchone()
        self.assertEqual(row,("retry",1,"interrupted"))
    def test_http_rate_limit_pauses_global_limiter(self):
        limiter=c.Limiter(80,3600,self.db)
        original=c.p.cell
        def rate_limited(*args):
            raise c.p.SafeError("HTTP 429")
        c.p.cell=rate_limited
        try:
            c.process(("2026-12-01","day","77","epNotificationEF2020"),limiter)
        finally:
            c.p.cell=original
        self.assertGreaterEqual(limiter.pause-time.time(),3599)

if __name__=="__main__":
    unittest.main()
