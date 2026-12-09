from datetime import timedelta
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.db import connection, transaction
from unittest.mock import patch
from django.utils import timezone
from .eis_intake_rules import LocalFilter, default_rules, region_directory, default_scope
from .models import EisIntakeSettings, EisWordPreset

class RulesTests(SimpleTestCase):
    def setUp(self):
        self.now = timezone.now()
        self.facts = dict(title="Поставка сувениров", item_names=["Термос", "Блокнот"], deadline=self.now+timedelta(days=3), price="15000", okpd2=["17.23.13"])
    def decide(self, **rules):
        return LocalFilter({**default_rules(), **rules}).decide(self.facts,self.now)[0]
    def test_empty_and_substring(self):
        self.assertEqual(self.decide(), "no_plus_match")
        self.assertEqual(self.decide(title_plus="СУВЕНИР"), "")
        self.assertEqual(self.decide(items_plus="термос"), "")
    def test_minus_priority_and_separate_scopes(self):
        self.assertEqual(self.decide(title_plus="сувенир", items_minus="блокнот"), "minus_words")
        self.assertEqual(self.decide(title_plus="сувенир", title_minus="термос"), "")
        self.assertEqual(self.decide(items_plus="термос+блокнот"), "no_plus_match")
    def test_price_code_deadline(self):
        self.assertEqual(self.decide(title_plus="сувенир", min_price="20000"), "price")
        self.assertEqual(self.decide(title_plus="сувенир", okpd2=["18"]), "okpd2")
        self.facts["deadline"]=self.now
        self.assertEqual(self.decide(title_plus="сувенир"), "expired")
    def test_scope(self):
        self.assertEqual(len(region_directory()),90)
        self.assertEqual(len(default_scope()["methods"]),4)

class SettingsTests(TestCase):
    def test_closed_defaults(self):
        config=EisIntakeSettings.load()
        self.assertFalse(config.enabled)
        self.assertEqual(config.rules["title_plus"],"")
        self.assertEqual(config.rules["items_plus"],"")
        self.assertEqual(config.rules["title_minus"],"")
        self.assertEqual(config.rules["items_minus"],"")

class ControllerTests(SimpleTestCase):
    def test_window_boundary_and_backfill(self):
        from datetime import datetime, timezone as utc
        from .eis_intake_controller import eligible_hour, plan_windows
        now=datetime(2026,12,4,12,tzinfo=utc.utc)
        self.assertEqual(eligible_hour(now).hour,9)
        self.assertEqual(eligible_hour(now+timedelta(seconds=1)).hour,10)
        windows=plan_windows(now,now,14)
        self.assertEqual(sum(p=="day" for _,p in windows),14)
        self.assertEqual(sum(p=="hour" for _,p in windows),10)
    def test_rolling_both_limits(self):
        from .eis_intake_transport import quota_wait,MINUTE_LIMIT,HOUR_LIMIT
        now=timezone.now()
        self.assertEqual(quota_wait(now,[]),0)
        self.assertEqual(quota_wait(now,[now-timedelta(seconds=30)]*MINUTE_LIMIT),30)
        self.assertEqual(quota_wait(now,[now-timedelta(minutes=20)]*HOUR_LIMIT),2400)

class DirectAdmissionTests(TestCase):
    def setUp(self):
        from .models import EisIntakeSettings
        self.config=EisIntakeSettings.load()
        self.config.enabled=True
        self.config.save(update_fields=["enabled"])
        self.facts={"number":"0123456789026000001","title":"Поставка сувениров","item_names":["Блокнот"],
                    "okpd2":["17.23"],"price":"15000","deadline":timezone.now()+timedelta(days=3),
                    "published":timezone.now(),"revision":1,"region":77,"purchase_type":"epNotificationEF2020",
                    "customer_inn":"","url":""}
    def test_no_card_then_local_replay_and_no_duplicates(self):
        from .eis_intake_store import observe,replay
        from .models import Tender,TenderHistory
        rule=LocalFilter(self.config.rules)
        self.assertEqual(observe(self.facts,{},rule),"excluded")
        self.assertEqual(Tender.objects.count(),0)
        self.assertEqual(TenderHistory.objects.filter(eis_observed_at__isnull=False).count(),1)
        self.assertEqual(observe(self.facts,{},rule),"duplicate")
        self.config.rules={**self.config.rules,"items_plus":"блокнот"}
        self.config.save(update_fields=["rules"])
        replay(LocalFilter(self.config.rules),self.config.scope)
        self.assertEqual(Tender.objects.count(),1)
        self.assertEqual(TenderHistory.objects.filter(eis_observed_at__isnull=False).count(),1)
        self.assertEqual(observe(self.facts,{},LocalFilter(self.config.rules)),"duplicate")
        self.assertEqual(Tender.objects.count(),1)
    def test_one_replay_updates_index_and_incoming_without_deleting_or_changing_work(self):
        from .eis_intake_store import observe,replay
        from .models import Tender,TenderHistory
        from .services import visible_incoming_tender_queryset
        self.config.rules={**self.config.rules,"title_plus":"сувенир","min_price":"10000"}
        self.config.save(update_fields=["rules"])
        rule=LocalFilter(self.config.rules)
        self.assertEqual(observe(self.facts,{},rule),"admitted")
        original=Tender.objects.get()
        working={**self.facts,"number":"0123456789026000002"}
        observe(working,{},rule)
        worked=Tender.objects.get(purchase_number=working["number"])
        worked.review=Tender.INTERESTING
        worked.save(update_fields=["review"])
        rejected={**self.facts,"number":"0123456789026000003","price":"5000"}
        observe(rejected,{},rule)
        expensive={**self.facts,"number":"0123456789026000004","price":"350000"}
        observe(expensive,{},rule)
        self.config.rules["min_price"]="300000"
        self.config.save(update_fields=["rules"])
        replay(LocalFilter(self.config.rules),self.config.scope)
        self.assertEqual(set(visible_incoming_tender_queryset().values_list("purchase_number",flat=True)),{expensive["number"]})
        original.refresh_from_db()
        self.assertEqual(original.status,Tender.NEW)
        self.assertEqual(original.history_record.reason_code,"price")
        self.assertFalse(original.history_record.filter_snapshot["intake"]["admitted"])
        worked.refresh_from_db()
        self.assertEqual(worked.review,Tender.INTERESTING)
        self.assertTrue(worked.history_record.filter_snapshot["intake"]["admitted"])
        self.config.rules["min_price"]="1000"
        self.config.save(update_fields=["rules"])
        replay(LocalFilter(self.config.rules),self.config.scope)
        self.assertEqual(set(visible_incoming_tender_queryset().values_list("purchase_number",flat=True)),
                         {original.purchase_number,rejected["number"],expensive["number"]})
        self.assertEqual(Tender.objects.get(purchase_number=original.purchase_number).pk,original.pk)
        self.assertEqual(TenderHistory.objects.count(),4)
        self.assertEqual(Tender.objects.count(),4)
        # The same action applies words, not only prices.
        self.config.rules["items_minus"]="блокнот"
        self.config.save(update_fields=["rules"])
        replay(LocalFilter(self.config.rules),self.config.scope)
        self.assertFalse(visible_incoming_tender_queryset().exists())
        self.assertEqual(Tender.objects.count(),4)

    def test_replay_prioritizes_existing_incoming_over_older_index_entries(self):
        from unittest.mock import patch
        from .eis_intake_store import observe, replay, replay_one
        from .models import TenderHistory
        from .services import visible_incoming_tender_queryset

        self.config.rules={**self.config.rules,"title_plus":"сувенир","min_price":"10000"}
        self.config.save(update_fields=["rules"])
        rule=LocalFilter(self.config.rules)
        # The rejected record deliberately has the oldest index ID.
        rejected={**self.facts,"number":"0123456789026000003","price":"5000"}
        observe(rejected,{},rule)
        observe(self.facts,{},rule)
        self.config.rules["min_price"]="300000"
        self.config.save(update_fields=["rules"])
        incoming=TenderHistory.objects.get(purchase_number=self.facts["number"])
        older=TenderHistory.objects.get(purchase_number=rejected["number"])
        order=[]
        def tracked(pk, current_rule):
            result=replay_one(pk,current_rule)
            order.append(pk)
            if pk==incoming.pk:
                self.assertFalse(visible_incoming_tender_queryset().exists())
            return result
        with patch("tender_selection.eis_intake_store.replay_one",side_effect=tracked):
            replay(LocalFilter(self.config.rules),self.config.scope)
        self.assertEqual(order,[incoming.pk,older.pk])

    def test_closed_settings_at_commit(self):
        from .eis_intake_store import observe
        from .models import Tender
        self.config.enabled=False
        self.config.rules={**self.config.rules,"title_plus":"сувенир"}
        self.config.save(update_fields=["enabled","rules"])
        self.assertEqual(observe(self.facts,{},LocalFilter(self.config.rules)),"excluded")
        self.assertEqual(Tender.objects.count(),0)

    def test_expired_index_is_trimmed_and_extended_version_is_admitted(self):
        from .eis_intake_store import observe,prune_expired_index,replay
        from .models import Tender,TenderHistory
        rule=LocalFilter(self.config.rules)
        self.assertEqual(observe(self.facts,{},rule),"excluded")
        history=TenderHistory.objects.get()
        original_reason=history.reason_code
        expired=timezone.now()-timedelta(seconds=1)
        TenderHistory.objects.filter(pk=history.pk).update(collecting_finished_at=expired)
        self.assertEqual(prune_expired_index(),1)
        self.assertEqual(prune_expired_index(),0)
        history.refresh_from_db()
        self.assertNotIn("item_names",history.eis_index)
        self.assertEqual(history.eis_index["revision"],1)
        self.assertEqual(history.reason_code,original_reason)
        self.assertEqual(history.title,self.facts["title"])
        self.assertEqual(observe(self.facts,{},rule),"duplicate")
        self.config.rules={**self.config.rules,"items_plus":"блокнот"}
        self.config.save(update_fields=["rules"])
        rule=LocalFilter(self.config.rules)
        replay(rule,self.config.scope)
        self.assertFalse(Tender.objects.exists())
        self.facts["revision"]=2
        self.facts["published"]+=timedelta(seconds=1)
        self.assertEqual(observe(self.facts,{},rule),"admitted")
        history.refresh_from_db()
        self.assertEqual(history.eis_index["item_names"],["Блокнот"])
        self.assertEqual(Tender.objects.count(),1)

    def test_active_older_than_initial_window_replayed_and_admitted_protected(self):
        from .eis_intake_store import observe,prune_expired_index,replay
        from .models import Tender,TenderHistory
        self.assertEqual(observe(self.facts,{},LocalFilter(self.config.rules)),"excluded")
        history=TenderHistory.objects.get()
        TenderHistory.objects.filter(pk=history.pk).update(last_seen_at=timezone.now()-timedelta(days=30))
        self.assertEqual(prune_expired_index(),0)
        self.config.rules={**self.config.rules,"items_plus":"блокнот"}
        self.config.save(update_fields=["rules"])
        replay(LocalFilter(self.config.rules),self.config.scope)
        self.assertEqual(Tender.objects.count(),1)
        TenderHistory.objects.filter(pk=history.pk).update(collecting_finished_at=timezone.now()-timedelta(seconds=1))
        self.assertEqual(prune_expired_index(),0)
        history.refresh_from_db()
        self.assertIn("item_names",history.eis_index)

    def test_expired_on_arrival_trimmed_and_unknown_deadline_preserved(self):
        from .eis_intake_store import observe,prune_expired_index
        from .models import TenderHistory
        rule=LocalFilter(self.config.rules)
        self.facts["deadline"]=timezone.now()-timedelta(seconds=1)
        self.assertEqual(observe(self.facts,{},rule),"excluded")
        history=TenderHistory.objects.get()
        self.assertNotIn("item_names",history.eis_index)
        self.facts["number"]="0123456789026000002"
        self.facts["deadline"]=None
        self.assertEqual(observe(self.facts,{},rule),"excluded")
        self.assertEqual(prune_expired_index(),0)
        self.assertIn("item_names",TenderHistory.objects.get(purchase_number=self.facts["number"]).eis_index)

    def test_manual_exclusions_preserved(self):
        from .eis_intake_store import observe,prune_expired_index
        from .models import TenderHistory
        self.assertEqual(observe(self.facts,{},LocalFilter(self.config.rules)),"excluded")
        history=TenderHistory.objects.get()
        TenderHistory.objects.filter(pk=history.pk).update(
            collecting_finished_at=timezone.now()-timedelta(seconds=1),decision_source="manual")
        self.assertEqual(prune_expired_index(),0)
        history.refresh_from_db()
        self.assertIn("item_names",history.eis_index)


class AdaptiveTests(SimpleTestCase):
    def test_adaptation_from_measured_resources(self):
        from .eis_intake_controller import Adaptive
        sample=dict(memory_used=100*1024**2,headroom=100*1024**2,rss_mb=100,cpu_busy=False,disk_free=1024**3)
        with patch("tender_selection.eis_intake_controller.resources",return_value=sample):
            a=Adaptive(12)
            for i in range(5):
                a.adjust({"requests":1,"elapsed":20},1,sample)
            self.assertGreater(a.target,1)
            old=a.target
            a.adjust({"requests":1,"elapsed":20},2,{**sample,"cpu_busy":True})
            self.assertLess(a.target,old)
            self.assertFalse(a.allowed(0,{**sample,"headroom":0},db_slots=12))
            self.assertFalse(a.allowed(0,sample,db_slots=0))
            self.assertFalse(a.allowed(0,{**sample,"disk_free":0},db_slots=12))

class SharedQuotaTests(TransactionTestCase):
    def test_receipts_shared_and_survive_rollback(self):
        if connection.vendor!="postgresql":
            self.skipTest("PostgreSQL integration test")
        from .models import EisRequestReceipt
        from .eis_intake_transport import acquire,SafeError,MINUTE_LIMIT
        cfg=EisIntakeSettings.load()
        with self.assertRaises(SafeError):
            acquire("primary_soap",timeout=0)
        cfg.enabled=True
        cfg.save(update_fields=["enabled"])
        try:
            with transaction.atomic():
                acquire("secondary_soap",require_enabled=False,timeout=0)
                raise ValueError("caller rolled back")
        except ValueError:
            pass
        self.assertEqual(EisRequestReceipt.objects.filter(kind="secondary_soap").count(),1)
        acquire("primary_soap",timeout=0)
        EisRequestReceipt.objects.bulk_create([EisRequestReceipt(at=timezone.now(),kind="secondary_get") for _ in range(MINUTE_LIMIT-2)])
        with self.assertRaises(SafeError):
            acquire("primary_get",timeout=0)
        self.assertEqual(EisRequestReceipt.objects.count(),MINUTE_LIMIT)

class SecondaryRoutingTests(SimpleTestCase):
    def test_test_uses_shared_transport_and_prod_unmodified(self):
        from .eis_docs import _open_eis
        from urllib.request import Request
        request=Request("https://int.zakupki.gov.ru/")
        with patch("tender_selection.eis_intake_rules.direct_mode",return_value=True), patch("tender_selection.eis_intake_transport.secondary_open") as direct:
            _open_eis(request,timeout=20,kind="secondary_soap")
            direct.assert_called_once_with(request,timeout=20,kind="secondary_soap")
        with patch("tender_selection.eis_intake_rules.direct_mode",return_value=False), patch("tender_selection.eis_docs.urlopen") as old:
            _open_eis(request,timeout=20,kind="secondary_get")
            old.assert_called_once_with(request,timeout=20)


class ArchiveMemoryTests(SimpleTestCase):
    def test_release_memory_closes_connections_and_trims(self):
        from tender_selection import eis_intake_controller as c
        with patch.object(c.connections,"close_all") as close, patch.object(c.gc,"collect") as collect, patch.object(c,"_malloc_trim") as trim:
            c.release_archive_memory()
            close.assert_called_once()
            collect.assert_called_once()
            trim.assert_called_once_with(0)

    def test_archive_is_closed_and_cleanup_runs_on_success_and_error(self):
        from types import SimpleNamespace
        from tender_selection import eis_intake_controller as c
        cell=SimpleNamespace(region="01",window_start=timezone.now(),period="day",document_type="epNotificationEF2020")
        class Client:
            def __init__(self, reserve): pass
            def manifest(self,*a): return "id",{"one":"url"}
            def download(self,url,request_id,tmp):
                tmp.write(b"test")
                return 4
        for failure in (False,True):
            opened=[]
            def scan(tmp,*args):
                opened.append(tmp)
                if failure: raise c.SafeError("synthetic failure")
                args[-1]["notices"]+=1
            def release():
                self.assertTrue(all(tmp.closed for tmp in opened))
            with patch.object(c,"scan_archive",side_effect=scan), patch.object(c,"release_archive_memory",side_effect=release) as clean:
                result=c.process_cell(cell,None,client_factory=Client)
                self.assertEqual(clean.call_count,2)
                self.assertEqual(result["archive_memory_samples"],1)
                self.assertEqual(bool(result["error"]),failure)

    def test_idle_memory_peak_does_not_permanently_block(self):
        from tender_selection.eis_intake_controller import Adaptive
        sample=dict(memory_used=100*1024**2,headroom=100*1024**2,rss_mb=100,cpu_busy=False,disk_free=1024**3)
        with patch("tender_selection.eis_intake_controller.resources",return_value=sample):
            a=Adaptive(12)
            a.memory_per_task=400*1024**2
            for _ in range(5):
                if a.allowed(0,sample,db_slots=12): break
            self.assertTrue(a.allowed(0,sample,db_slots=12))


class MonitorRefreshTests(TestCase):
    def test_live_status_and_stats_are_read_only_and_cached(self):
        from django.core.cache import cache
        from django.test import RequestFactory
        from .eis_intake_views import settings_page
        from .models import EisRequestReceipt,EisCollectionCell
        cache.clear()
        cfg=EisIntakeSettings.load()
        factory=RequestFactory()
        try:
            with patch("tender_selection.eis_intake_transport.Client.call",side_effect=AssertionError("EIS network forbidden")):
                r=settings_page(factory.get("/?tab=monitor&live=1"))
                self.assertEqual(r.status_code,200)
                import json
                data=json.loads(r.content)
                self.assertIn("status_html",data)
                self.assertNotIn("stats_html",data)
                with self.assertNumQueries(1):
                    r=settings_page(factory.get("/?tab=monitor&live=1"))
                r=settings_page(factory.get("/?tab=monitor&live=1&stats=1"))
                self.assertIn("stats_html",json.loads(r.content))
                self.assertEqual(r["Cache-Control"],"no-store")
            self.assertFalse(EisRequestReceipt.objects.exists())
            self.assertFalse(EisCollectionCell.objects.exists())
            cfg.refresh_from_db()
            self.assertFalse(cfg.enabled)
        finally:
            cache.clear()


class MixedWorkloadTests(SimpleTestCase):
    def test_empty_responses_do_not_collapse_parallelism(self):
        from tender_selection.eis_intake_controller import Adaptive
        pressure=dict(memory_used=100*1024**2,headroom=400*1024**2,rss_mb=100,cpu_busy=False,disk_free=1024**3)
        with patch("tender_selection.eis_intake_controller.resources",return_value=pressure):
            a=Adaptive(12)
            for _ in range(5):
                a.adjust({"requests":3,"elapsed":12},1,pressure)
                a.adjust({"requests":1,"elapsed":0.6},1,pressure)
            self.assertGreaterEqual(a.target,3)
            target=a.target
            for _ in range(20):
                a.adjust({"requests":1,"elapsed":0.6},1,pressure)
            self.assertEqual(a.target,target)
            a.adjust({"requests":1,"elapsed":0.6,"error":"EIS code 30"},1,pressure)
            self.assertEqual(a.target,target)
            a.adjust({"requests":1,"elapsed":1,"error":"EIS code 13"},1,pressure)
            self.assertLess(a.target,target)


class NoticeSchemaTests(SimpleTestCase):
    def test_ezt_direct_positions_and_no_fabricated_deadline(self):
        from xml.etree import ElementTree as ET
        from .eis_intake_store import notice_facts
        xml="""<epNotificationEZT2020><versionNumber>1</versionNumber><commonInfo><purchaseNumber>0337100008826000052</purchaseNumber><publishDTInEIS>2026-12-04T16:06:45.394+03:00</publishDTInEIS></commonInfo><notificationInfo><purchaseObjectsInfo><purchaseObject><KTRU><name>Крупа ячменная перловая</name><code>10.61.32.116-00000001</code><OKPD2><OKPDCode>10.61.32.116</OKPDCode></OKPD2></KTRU><name>Крупа ячменная перловая</name></purchaseObject></purchaseObjectsInfo></notificationInfo></epNotificationEZT2020>"""
        facts,_=notice_facts(ET.fromstring(xml),"40")
        self.assertEqual(facts["item_names"],["Крупа ячменная перловая"])
        self.assertEqual(facts["title"],"Крупа ячменная перловая")
        self.assertEqual(facts["okpd2"],["10.61.32.116"])
        self.assertIsNone(facts["deadline"])
    def test_drug_positions_and_okpd(self):
        from xml.etree import ElementTree as ET
        from .eis_intake_store import notice_facts
        xml="""<epNotificationEF2020><commonInfo><purchaseNumber>0137200001226009946</purchaseNumber><purchaseObjectInfo>Поставка лекарств</purchaseObjectInfo><publishDTInEIS>2026-12-04T16:02:11.448+03:00</publishDTInEIS></commonInfo><notificationInfo><procedureInfo><collectingInfo><endDT>2026-12-15T08:00:00+03:00</endDT></collectingInfo></procedureInfo><purchaseObjectsInfo><drugPurchaseObjectsInfo><drugPurchaseObjectInfo><objectInfoUsingReferenceInfo><drugsInfo><drugInfo><MNNInfo><MNNName>ПАРАЦЕТАМОЛ</MNNName></MNNInfo><OKPD2><OKPDCode>21.20.10.232</OKPDCode></OKPD2></drugInfo></drugsInfo></objectInfoUsingReferenceInfo><name>ПАРАЦЕТАМОЛ, РАСТВОР ДЛЯ ИНФУЗИЙ</name></drugPurchaseObjectInfo></drugPurchaseObjectsInfo></purchaseObjectsInfo></notificationInfo></epNotificationEF2020>"""
        facts,_=notice_facts(ET.fromstring(xml),"40")
        self.assertEqual(facts["item_names"],["ПАРАЦЕТАМОЛ, РАСТВОР ДЛЯ ИНФУЗИЙ"])
        self.assertEqual(facts["okpd2"],["21.20.10.232"])
        self.assertIsNotNone(facts["deadline"])

class IndexRepairTests(TestCase):
    def test_same_revision_fills_old_missing_index_and_reapplies_filter(self):
        from .eis_intake_store import observe
        from .models import TenderHistory,Tender
        cfg=EisIntakeSettings.load()
        cfg.enabled=True
        cfg.rules={**cfg.rules,"items_plus":"блокнот"}
        cfg.save(update_fields=["enabled","rules"])
        facts=dict(number="0123456789026000001",title="Поставка товаров",item_names=[],okpd2=[],price="10000",
                   deadline=timezone.now()+timedelta(days=2),published=timezone.now(),revision=1,region=77,
                   purchase_type="epNotificationEF2020",customer_inn="",url="")
        rule=LocalFilter(cfg.rules)
        self.assertEqual(observe(facts,{},rule),"excluded")
        row=TenderHistory.objects.get()
        old=row.eis_index.copy()
        old.pop("parser_version")
        TenderHistory.objects.filter(pk=row.pk).update(eis_index=old)
        fixed={**facts,"item_names":["Блокнот"]}
        self.assertEqual(observe(fixed,{},rule),"admitted")
        self.assertEqual(Tender.objects.count(),1)
        self.assertEqual(observe(fixed,{},rule),"duplicate")
    def test_repair_only_nonempty_affected_cells_once(self):
        from .eis_intake_controller import schedule_index_repair
        from .models import TenderHistory,Tender,EisCollectionCell
        cfg=EisIntakeSettings.load()
        cfg.enabled=True
        cfg.save(update_fields=["enabled"])
        TenderHistory.objects.create(source=Tender.EIS,law="fz44",purchase_number="0123456789026000002",region=77,
            purchase_type="epNotificationEZT2020",eis_observed_at=timezone.now(),eis_index={"item_names":[]})
        now=timezone.now()
        def cell(region,typ,notices):
            return EisCollectionCell.objects.create(region=region,document_type=typ,window_start=now,period="hour",state="done",stats={"notices":notices})
        a=cell("77","epNotificationEZT2020",3)
        b=cell("78","epNotificationEZT2020",3)
        d=cell("77","epNotificationEF2020",3)
        self.assertEqual(schedule_index_repair(),1)
        a.refresh_from_db();b.refresh_from_db();d.refresh_from_db()
        self.assertEqual(a.state,"retry")
        self.assertEqual(b.state,"done")
        self.assertEqual(d.state,"done")
        self.assertEqual(schedule_index_repair(),0)


class DirectoryFallbackTests(SimpleTestCase):
    def test_http_error_uses_last_verified_directory(self):
        from urllib.error import HTTPError
        from .eis_intake_controller import collection_directory
        rows=region_directory()
        extra=next(code for code in (str(i).zfill(2) for i in range(1,100)) if code not in {r["code"] for r in rows})
        saved=rows+[{"code":extra,"name":"Дополнительный регион"}]
        with patch("tender_selection.eis_intake_controller.official_directory",side_effect=HTTPError("https://zakupki.gov.ru",503,"unavailable",None,None)):
            result,origin,error=collection_directory(saved)
            self.assertEqual(result,saved)
            self.assertEqual(origin,"saved")
            self.assertEqual(error,"HTTPError 503")
            result,origin,error=collection_directory([])
            self.assertEqual(result,rows)
            self.assertEqual(origin,"snapshot")
    def test_valid_remote_directory_and_partial_response(self):
        from .eis_intake_controller import collection_directory
        rows=region_directory()
        with patch("tender_selection.eis_intake_controller.official_directory",return_value=rows):
            self.assertEqual(collection_directory(None),(rows,"live",""))
        with patch("tender_selection.eis_intake_controller.official_directory",return_value=rows[:1]):
            result,origin,error=collection_directory(rows)
            self.assertEqual(result,rows)
            self.assertEqual(origin,"saved")
            self.assertTrue(error)


class RepairQueueTests(TestCase):
    def test_current_hour_then_repair_then_history(self):
        from .eis_intake_controller import next_collection_cell,eligible_hour,finish
        from .models import EisCollectionCell
        now=timezone.now()
        current=eligible_hour(now)
        method="epNotificationEF2020"
        def cell(start,state="pending",error=""):
            return EisCollectionCell.objects.create(region="77",document_type=method,period="hour",
                window_start=start,state=state,error=error,retry_at=now-timedelta(seconds=1))
        historical=cell(current-timedelta(hours=1))
        repair=cell(current-timedelta(hours=3),"retry","index parser repair")
        newest=cell(current)
        self.assertEqual(next_collection_cell(["77"],[method],now).pk,newest.pk)
        newest.state="done";newest.save()
        self.assertEqual(next_collection_cell(["77"],[method],now).pk,repair.pk)
        finish(repair,{"elapsed":1,"error":"temporary"})
        repair.retry_at=now-timedelta(seconds=1);repair.save()
        self.assertTrue(repair.stats["index_repair"])
        self.assertEqual(next_collection_cell(["77"],[method],now).pk,repair.pk)
        finish(repair,{"elapsed":1})
        self.assertNotIn("index_repair",repair.stats)
        self.assertEqual(next_collection_cell(["77"],[method],now).pk,historical.pk)

class PointPriorityTests(TransactionTestCase):
    def test_waiting_point_request_precedes_primary(self):
        if connection.vendor!="postgresql":
            self.skipTest("PostgreSQL advisory-lock integration test")
        import threading
        from .eis_intake_transport import point_priority,acquire
        from .models import EisRequestReceipt
        cfg=EisIntakeSettings.load()
        cfg.enabled=True;cfg.save(update_fields=["enabled"])
        started=threading.Event()
        completed=threading.Event()
        failures=[]
        def primary():
            try:
                started.set()
                acquire("primary_soap")
                completed.set()
            except Exception as exc:
                failures.append(exc)
            finally:
                from django.db import connections
                connections.close_all()
        worker=threading.Thread(target=primary,daemon=True)
        with point_priority(5):
            worker.start()
            self.assertTrue(started.wait(2))
            self.assertFalse(completed.wait(0.1))
            acquire("secondary_soap",require_enabled=False,timeout=0)
            self.assertEqual(list(EisRequestReceipt.objects.values_list("kind",flat=True)),["secondary_soap"])
        worker.join(5)
        self.assertTrue(completed.is_set())
        self.assertFalse(failures)
        self.assertEqual(list(EisRequestReceipt.objects.order_by("id").values_list("kind",flat=True)),["secondary_soap","primary_soap"])


class SourceSelectionTests(TestCase):
    def test_sources_independent_and_disabled_source_preserves_index(self):
        from .eis_intake_views import IntakeForm
        from .eis_intake_store import observe,replay
        from .models import Tender,TenderHistory
        form=IntakeForm({"sources":["eat"],"eat_laws":["fz44"]})
        self.assertTrue(form.is_valid(),form.errors)
        self.assertFalse(IntakeForm({"sources":["eis"]}).is_valid())
        cfg=EisIntakeSettings.load();cfg.enabled=True
        cfg.scope={**cfg.scope,"sources":["eat"]}
        cfg.rules={**cfg.rules,"title_plus":"сувенир"};cfg.save()
        facts=dict(number="0123456789026000001",title="Сувенир",item_names=["Блокнот"],okpd2=[],price="100",deadline=timezone.now()+timedelta(days=1),published=timezone.now(),revision=1,region=77,purchase_type="epNotificationEF2020",customer_inn="",url="")
        rule=LocalFilter(cfg.rules)
        self.assertEqual(observe(facts,{},rule),"excluded")
        replay(rule,cfg.scope)
        self.assertFalse(Tender.objects.exists())
        self.assertEqual(TenderHistory.objects.count(),1)
        cfg.scope["sources"]=["eis","eat"];cfg.save(update_fields=["scope"])
        replay(rule,cfg.scope)
        self.assertEqual(Tender.objects.count(),1)


class UniversalMonitorTests(TestCase):
    @patch.dict('os.environ', {'PSADMIN_MANUAL_SYNC_UI': '0'})
    def test_source_cards_and_filter_are_local_only(self):
        from django.core.cache import cache
        from django.test import RequestFactory
        from .eis_intake_views import settings_page
        from .models import TenderHistory,Tender
        import json
        cache.clear()
        cfg=EisIntakeSettings.load()
        cfg.scope={**cfg.scope,"sources":["eis","eat"]}
        cfg.save(update_fields=["scope"])
        TenderHistory.objects.create(source=Tender.EIS,law="fz44",purchase_number="123",eis_observed_at=timezone.now(),filtered_out=True)
        factory=RequestFactory()
        try:
            with patch("tender_selection.eat_api.request",side_effect=AssertionError("network forbidden")),patch("tender_selection.eis_intake_transport.Client.call",side_effect=AssertionError("network forbidden")):
                data=json.loads(settings_page(factory.get("/?tab=monitor&live=1&stats=1&source=eat")).content)
                self.assertIn("ЕАТ «Берёзка»",data["status_html"])
                self.assertIn("Ожидает разрешения",data["status_html"])
                self.assertIn("Нет данных нового индекса",data["stats_html"])
                data=json.loads(settings_page(factory.get("/?tab=monitor&live=1&stats=1&source=eis")).content)
                self.assertNotIn("Нет данных нового индекса",data["stats_html"])
            cfg.refresh_from_db()
            self.assertFalse(cfg.enabled)
        finally:
            cache.clear()


class UniversalAdapterTests(TestCase):
    def setUp(self):
        from .intake_registry import adapter_for
        self.adapter=adapter_for("eat")
        self.cfg=EisIntakeSettings.load()
        self.cfg.enabled=True
        self.cfg.scope={**self.cfg.scope,"sources":["eis","eat"]}
        self.cfg.controller={"authorized_sources":{"eat":True}}
        self.cfg.save()
        self.now=timezone.now()

    def row(self):
        from xml.etree import ElementTree as ET
        return ET.fromstring(f"""<orders><regNumber>100000000000000001</regNumber><regName>Поставка товаров</regName><contractSum>15000</contractSum>
        <startTime>{(self.now+timedelta(hours=1)).isoformat()}</startTime><expireTime>{(self.now+timedelta(days=1)).isoformat()}</expireTime>
        <state>1</state><deliveryPlace><deliveryRegion>77</deliveryRegion></deliveryPlace>
        <specifications><item><code>KNG0001</code><shortName>КНИГИ И БЛОКНОТЫ</shortName><fullName>Блокнот А5</fullName></item></specifications>
        <catalogCategoryRef><code>123</code></catalogCategoryRef></orders>""")

    def test_local_index_then_targeted_detail_preserves_one_identity(self):
        from .intake_adapters.eat import list_facts
        from .eis_intake_store import observe,replay,history_facts
        from .models import Tender,TenderHistory,EisCollectionCell
        facts=list_facts(self.row())
        self.assertIsNone(facts["published"]);self.assertEqual(facts["law"],"unknown")
        self.assertEqual(facts["okpd2"],[]);self.assertIn("Блокнот А5",facts["item_names"][0])
        self.assertEqual(observe(facts,None,LocalFilter(self.cfg.rules)),"excluded")
        self.assertEqual(observe(facts,None,LocalFilter(self.cfg.rules)),"duplicate")
        self.assertFalse(Tender.objects.exists())
        self.adapter.plan(self.cfg,self.cfg.scope,self.now,None,None)
        self.assertEqual(EisCollectionCell.objects.filter(source="eat",period="info").count(),0)
        self.cfg.rules={**self.cfg.rules,"items_plus":"блокнот","okpd2":["17.23"]}
        self.cfg.save(update_fields=["rules"])
        rule=LocalFilter(self.cfg.rules)
        replay(rule,self.cfg.scope,source="eat")
        row=TenderHistory.objects.get(source="eat")
        self.assertEqual(row.reason_code,"needs_details")
        self.assertIsNone(row.filtered_out)
        self.adapter.plan(self.cfg,self.cfg.scope,self.now,None,None)
        self.assertEqual(EisCollectionCell.objects.filter(source="eat",period="info").count(),1)
        detail={**history_facts(row),"law":"fz44","needs_details":False,"enrichment":True,"okpd2":["17.23.13"]}
        self.assertEqual(observe(detail,{"platform":"eat","card":{}},rule),"admitted")
        self.assertEqual(TenderHistory.objects.filter(source="eat").count(),1)
        self.assertEqual(Tender.objects.get().law,"fz44")
        self.assertIsNone(Tender.objects.get().published_at)
        self.assertEqual(observe(facts,None,rule),"duplicate")

    def test_uid_is_resumable_without_second_initial_request(self):
        from xml.etree import ElementTree as ET
        from .models import EisCollectionCell,TenderHistory
        from .intake_adapters.eat import eat_api
        from django.utils import timezone
        import os
        import xml.etree.ElementTree as ET
        self.adapter.plan(self.cfg,self.cfg.scope,self.now,None,None)
        cell=EisCollectionCell.objects.get(source="eat",period="snap")
        rule=LocalFilter(self.cfg.rules)
        initial=ET.fromstring("<responseConfirmation/>")
        processing=ET.fromstring("<responseProcessingResult><ProcessingState>processing</ProcessingState></responseProcessingResult>")
        result=ET.Element("responseProcessingResult")
        ET.SubElement(result,"ProcessingState").text="complete"
        container=ET.SubElement(result,"orderNotificationList");container.append(self.row())
        with patch.dict(os.environ,{"EAT_API_TOKEN":"offline","EAT_EXT_SYSTEM":"offline"}),patch("tender_selection.intake_adapters.eat.reserve"),patch("tender_selection.eat_api._send",side_effect=[initial,processing,result]) as send,patch("tender_selection.intake_runtime.release_memory"):
            first=self.adapter.execute(cell,rule)
            self.assertTrue(first["waiting"],first)
            uid=first["uid"];self.adapter.finish(cell,first);cell.refresh_from_db()
            second=self.adapter.execute(cell,rule)
            self.assertEqual(second["uid"],uid)
            self.assertEqual(second["delay"],60)
            self.adapter.finish(cell,second);cell.refresh_from_db()
            self.assertIsNone(self.adapter.next_task(self.cfg.scope,timezone.now(),None))
            third=self.adapter.execute(cell,rule)
            self.assertEqual(third["notices"],1,third)
            self.adapter.finish(cell,third);cell.refresh_from_db()
            self.assertEqual(cell.state,"done")
            self.assertEqual([call.args[0] for call in send.call_args_list],["order/requestOrderList","processingResult","processingResult"])
        self.assertEqual(TenderHistory.objects.filter(source="eat").count(),1)

    def test_stale_enrichment_does_not_change_law(self):
        from .intake_adapters.eat import list_facts
        from .eis_intake_store import observe,history_facts
        from .models import TenderHistory,Tender
        rule=LocalFilter(self.cfg.rules)
        facts=list_facts(self.row());observe(facts,None,rule)
        row=TenderHistory.objects.get(source="eat")
        stale={**history_facts(row),"fingerprint":"old","law":"fz44","enrichment":True,"needs_details":False}
        self.assertEqual(observe(stale,{},rule),"stale")
        row.refresh_from_db();self.assertEqual(row.law,"unknown")
        self.assertFalse(Tender.objects.exists())

class ProviderQuotaIsolationTests(TransactionTestCase):
    def test_eat_and_eis_have_independent_ledgers(self):
        if connection.vendor!="postgresql":self.skipTest("PostgreSQL integration test")
        from .intake_registry import adapter_for
        from .intake_quota import reserve,block,available
        from .models import EisRequestReceipt
        from .eis_intake_transport import MINUTE_LIMIT,SafeError
        cfg=EisIntakeSettings.load();cfg.enabled=True;cfg.scope={**cfg.scope,"sources":["eis","eat"]};cfg.controller={"authorized_sources":{"eat":True}};cfg.save()
        eis=adapter_for("eis");eat=adapter_for("eat")
        EisRequestReceipt.objects.bulk_create([EisRequestReceipt(source="eis",at=timezone.now(),kind="primary_soap") for _ in range(MINUTE_LIMIT)])
        self.assertFalse(available(eis,timezone.now()))
        self.assertTrue(available(eat,timezone.now()))
        reserve(eat,"primary_soap",timeout=0)
        self.assertEqual(EisRequestReceipt.objects.filter(source="eat").count(),1)
        block(eat,60)
        self.assertFalse(available(eat,timezone.now()))
        self.assertFalse(EisRequestReceipt.objects.filter(source="eis",kind="quota_block").exists())
        block(eis,diagnostic={"scope":"service","code":"13","reported_limit":4000000,"window_seconds":3600})
        cfg.refresh_from_db()
        d=cfg.controller["quota_rejections"]["eis"]
        self.assertEqual(d["scope"],"service")
        self.assertEqual(d["local_hour"],MINUTE_LIMIT)
        pace=cfg.controller["quota_recovery"]["eis"]
        self.assertGreater(pace["interval"],0)
        self.assertLess(pace["interval"],60)
        self.assertFalse(EisRequestReceipt.objects.filter(source="eis",kind="quota_block").exists())
        self.assertFalse(available(eis,timezone.now()))
        self.assertFalse(available(eat,timezone.now()))


class UniversalControllerIntegrationTests(TransactionTestCase):
    def test_one_controller_dispatches_both_real_adapter_types(self):
        if connection.vendor!="postgresql":self.skipTest("PostgreSQL integration test")
        from xml.etree import ElementTree as ET
        from .models import EisCollectionCell,EisRequestReceipt,TenderHistory
        from .intake_controller import run
        from .intake_registry import adapter_for
        from .eis_intake_controller import eligible_hour
        from .eis_intake_transport import Client
        from .intake_adapters import eis,eat
        import os
        now=timezone.now()
        cfg=EisIntakeSettings.load();cfg.enabled=True;cfg.started_at=now
        cfg.scope={**cfg.scope,"sources":["eis","eat"],"methods":["epNotificationEF2020"],"regions":["77"]}
        cfg.controller={"authorized_sources":{"eat":True},"index_repair_version":2};cfg.save()
        EisCollectionCell.objects.create(source="eis",window_start=eligible_hour(now),period="hour",region="77",document_type="epNotificationEF2020")
        snapshot=ET.fromstring(f"""<responseProcessingResult><ProcessingState>complete</ProcessingState><orderNotificationList><orders><regNumber>100000000000000001</regNumber><regName>Тестовая сессия</regName><contractSum>100</contractSum><expireTime>{(now+timedelta(days=1)).isoformat()}</expireTime><specifications><item><fullName>Блокнот</fullName></item></specifications></orders></orderNotificationList></responseProcessingResult>""")
        def manifest(client,*args):
            client.reserve("primary_soap")
            return "test",{}
        def send(path,body,token,*,reserve=None,**kwargs):
            reserve()
            return ET.Element("responseConfirmation") if path=="order/requestOrderList" else snapshot
        pressure={"memory_used":100*1024**2,"headroom":400*1024**2,"rss_mb":100,"cpu_busy":False,"disk_free":1024**3}
        with patch.dict(os.environ,{"EAT_API_TOKEN":"offline","EAT_EXT_SYSTEM":"offline","EIS_TOKEN":"offline","TENDER_SOURCE_NETWORK_ENABLED":"1"}),patch.object(eis.Adapter,"prepare",return_value=[{"code":"77","name":"Test"}]),patch.object(eis.Adapter,"plan",return_value="prepared"),patch.object(Client,"manifest",manifest),patch("tender_selection.eat_api._send",side_effect=send),patch("tender_selection.intake_controller.resources",return_value=pressure),patch("tender_selection.intake_runtime.resources",return_value=pressure):
            run(watch=False)
        self.assertEqual(EisCollectionCell.objects.filter(source="eis",state="done").count(),1)
        self.assertEqual(EisCollectionCell.objects.filter(source="eat",state="done").count(),1)
        self.assertEqual(TenderHistory.objects.filter(source="eat").count(),1)
        self.assertEqual(EisRequestReceipt.objects.filter(source="eis",kind="primary_soap").count(),1)
        self.assertEqual(EisRequestReceipt.objects.filter(source="eat",kind="primary_soap").count(),2)
        cfg.refresh_from_db()
        self.assertEqual(set(cfg.controller["providers"]),{"eis","eat"})


class ProviderQuotaDiagnosticTests(SimpleTestCase):
    def test_global_quota_not_misinterpreted_as_user_limit(self):
        from .eis_intake_transport import quota_diagnostic
        raw='<root><errorInfo><code>13</code><message>Превышено количество допустимых запросов к сервису (от всех пользователей). Для данного сервиса количество запросов в час ограничено значением: 4,000,000. SECRET</message></errorInfo></root>'.encode()
        d=quota_diagnostic(raw,"13",method="getDocsByOrgRegion",request_id="29ad3798-7dee-463b-a6fe-22c8ff435e94")
        self.assertEqual(d["scope"],"service");self.assertEqual(d["reported_limit"],4000000);self.assertEqual(d["window_seconds"],3600)
        self.assertNotIn("SECRET",str(d))
    def test_user_limit_and_unknown(self):
        from .eis_intake_transport import quota_diagnostic
        raw='<root><errorInfo><code>13</code><message>Для данного пользователя число запросов в минуту ограничено значением: 90</message></errorInfo></root>'.encode()
        d=quota_diagnostic(raw,"13");self.assertEqual(d["scope"],"user");self.assertEqual(d["reported_limit"],90);self.assertEqual(d["window_seconds"],60)
        d=quota_diagnostic(b'<root><errorInfo><code>13</code><message>error</message></errorInfo></root>',"13")
        self.assertEqual(d["scope"],"unknown");self.assertIsNone(d["reported_limit"])


class AdaptiveQuotaRecoveryTests(SimpleTestCase):
    def test_feedback_derived_from_policy_and_real_latency(self):
        from .intake_quota import rejected_recovery,accepted_recovery,recovery_wait
        from .intake_registry import adapter_for
        a=adapter_for("eis"); now=timezone.now()
        first=rejected_recovery(a,now,{},now-timedelta(seconds=3))
        self.assertEqual(first["baseline"],3)
        self.assertEqual(first["interval"],6)
        self.assertEqual(recovery_wait(now,first),6)
        stale=rejected_recovery(a,now+timedelta(seconds=1),first,now-timedelta(seconds=1))
        self.assertEqual(stale["interval"],6)
        second=rejected_recovery(a,now+timedelta(seconds=9),first,now+timedelta(seconds=6))
        self.assertEqual(second["interval"],9)
        self.assertEqual(accepted_recovery(now,second,now),second)
        later=now+timedelta(seconds=20)
        recovered=accepted_recovery(later,second,later)
        self.assertEqual(recovered["interval"],4.5)
        self.assertEqual(accepted_recovery(later,recovered,later),recovered)
        self.assertEqual(accepted_recovery(later+timedelta(seconds=5),recovered,later+timedelta(seconds=5)),{})

class AdaptiveQuotaDatabaseTests(TransactionTestCase):
    def test_shared_pacing_recovery_and_explicit_wait(self):
        if connection.vendor!="postgresql":self.skipTest("PostgreSQL integration test")
        from .intake_registry import adapter_for
        from .intake_quota import reserve,block,available,success,SafeError
        from .models import EisRequestReceipt
        a=adapter_for("eis")
        cfg=EisIntakeSettings.load();cfg.enabled=True;cfg.save()
        sent=reserve(a,"primary_soap",timeout=0)
        block(a,diagnostic={"code":"13","scope":"service","window_seconds":3600},attempt_at=sent)
        cfg.refresh_from_db();first=cfg.controller["quota_recovery"]["eis"]
        self.assertFalse(available(a,timezone.now()))
        with self.assertRaises(SafeError):reserve(a,"secondary_soap",require_enabled=False,timeout=0)
        success(a,sent)
        cfg.refresh_from_db();self.assertEqual(cfg.controller["quota_recovery"]["eis"],first)
        # Move only the test deadline into the past, no sleeps or real network.
        cfg.controller["quota_recovery"]["eis"]["next_at"]=(timezone.now()-timedelta(seconds=1)).isoformat()
        cfg.save(update_fields=["controller"])
        probe=reserve(a,"secondary_soap",require_enabled=False,timeout=0)
        with self.assertRaises(SafeError):reserve(a,"primary_soap",timeout=0)
        success(a,probe)
        cfg.refresh_from_db();self.assertEqual(cfg.controller["quota_recovery"]["eis"],{})
        self.assertTrue(available(a,timezone.now()))
        block(a,17,diagnostic={"code":"13","scope":"service"},attempt_at=probe)
        self.assertTrue(EisRequestReceipt.objects.filter(source="eis",kind="quota_block",at__gt=timezone.now()).exists())
        self.assertFalse(available(a,timezone.now()))
    def test_legacy_only_known_synthetic_block_is_recalculated(self):
        if connection.vendor!="postgresql":self.skipTest("PostgreSQL integration test")
        from .intake_registry import adapter_for
        from .intake_quota import recover_legacy
        from .models import EisRequestReceipt
        cfg=EisIntakeSettings.load();now=timezone.now();until=now+timedelta(hours=1)
        cfg.controller={"quota_rejections":{"eis":{"code":"13","rejected_at":now.isoformat(),"blocked_until":until.isoformat()}}}
        cfg.save(update_fields=["controller"])
        EisRequestReceipt.objects.create(source="eis",kind="quota_block",at=until)
        recover_legacy(adapter_for("eis"))
        cfg.refresh_from_db()
        self.assertTrue(cfg.controller["quota_rejections"]["eis"]["legacy_recalculated"])
        self.assertFalse(EisRequestReceipt.objects.filter(source="eis",kind="quota_block").exists())
        self.assertLess(cfg.controller["quota_recovery"]["eis"]["interval"],60)


class LiveMonitorStatusTests(TestCase):
    @patch.dict('os.environ', {'PSADMIN_MANUAL_SYNC_UI': '0'})
    def test_latest_failure_and_conditional_update(self):
        from django.core.cache import cache
        from django.test import RequestFactory
        from .eis_intake_views import settings_page
        import json
        cache.clear()
        cfg=EisIntakeSettings.load()
        now=timezone.now()
        cfg.enabled=True
        cfg.scope={**cfg.scope,"sources":["eis"]}
        cfg.controller={**cfg.controller,"providers":{"eis":{"updated_at":now.isoformat(),"in_flight":0,
            "last_result":{"at":now.isoformat(),"error":"URLError","waiting":False}}}}
        cfg.save()
        factory=RequestFactory()
        try:
            first=json.loads(settings_page(factory.get("/?tab=monitor&live=1&stats_revision=")).content)
            self.assertIn("Ошибка сети",first["status_html"])
            self.assertIn("URLError",first["status_html"])
            self.assertIn("stats_html",first)
            second=json.loads(settings_page(factory.get("/?tab=monitor&live=1",{
                "tab":"monitor","live":"1","status_revision":first["status_revision"],"stats_revision":first["stats_revision"]})).content)
            self.assertNotIn("status_html",second)
            self.assertNotIn("stats_html",second)
            cfg.controller["providers"]["eis"]["last_result"]={"at":(now+timedelta(seconds=1)).isoformat(),"error":"","waiting":False}
            cfg.save(update_fields=["controller"])
            next_data=json.loads(settings_page(factory.get("/",{"tab":"monitor","live":"1","status_revision":first["status_revision"],"stats_revision":first["stats_revision"]})).content)
            self.assertIn("Штатная работа",next_data["status_html"])
            self.assertNotIn("URLError",next_data["status_html"])
            self.assertIn("stats_html",next_data)
        finally:cache.clear()
