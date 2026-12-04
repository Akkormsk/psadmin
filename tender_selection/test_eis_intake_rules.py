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
