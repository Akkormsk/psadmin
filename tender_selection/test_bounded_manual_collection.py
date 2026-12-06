from datetime import timedelta
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase,TransactionTestCase
from django.db import connection
from django.utils import timezone
from .eis_intake_controller import eligible_hour
from .intake_adapters.eis import Adapter
from .models import EisCollectionCell,EisIntakeSettings
from .services import pull_tenders_now


class BoundedManualCollectionTests(TestCase):
    def test_button_calls_manual_executor_only_on_test(self):
        user=get_user_model().objects.create_superuser("manual-test",password="test")
        with patch.dict("os.environ",{"EIS_DIRECT_INTAKE":"1","PSADMIN_MANUAL_SYNC_UI":"1","TENDER_DISCOVERY_BACKGROUND_ENABLED":"0"}),patch("tender_selection.manual_collection.start",return_value=True) as start:
            self.assertTrue(pull_tenders_now(user)["started"])
            start.assert_called_once()
        with patch.dict("os.environ",{"EIS_DIRECT_INTAKE":"1","PSADMIN_MANUAL_SYNC_UI":"0","TENDER_DISCOVERY_BACKGROUND_ENABLED":"1"}),patch("tender_selection.manual_collection.start") as start:
            self.assertFalse(pull_tenders_now(user)["ok"])
            start.assert_not_called()

    def test_eis_fixed_plan_excludes_old_queue_and_later_hours(self):
        now=timezone.now()
        cfg=EisIntakeSettings.load()
        scope={**cfg.scope,"sources":["eis"],"laws":["fz44"],"methods":["epNotificationEF2020"],"regions":["77"],"window_days":1}
        adapter=Adapter()
        directory=[{"code":"77"}]
        windows=adapter.manual_plan(cfg,scope,now,directory,None)
        first=eligible_hour(now)
        def cell(at):
            return EisCollectionCell.objects.get_or_create(source="eis",window_start=at,period="hour",region="77",document_type="epNotificationEF2020")[0]
        current=cell(first)
        old=cell(first-timedelta(days=5))
        future=cell(first+timedelta(hours=1))
        planned=adapter.manual_cells(scope,directory,windows)
        self.assertIn(current.pk,planned.values_list("pk",flat=True))
        self.assertNotIn(old.pk,planned.values_list("pk",flat=True))
        self.assertNotIn(future.pk,planned.values_list("pk",flat=True))
        self.assertEqual(adapter.manual_plan(cfg,scope,now+timedelta(hours=3),directory,windows),windows)
        planned.update(state="done")
        current.state="pending";current.save(update_fields=["state"])
        self.assertEqual(adapter.manual_next(scope,now,directory,windows,set()).pk,current.pk)
        self.assertIsNone(adapter.manual_next(scope,now,directory,windows,{current.pk}))

class BoundedControllerIntegrationTests(TransactionTestCase):
    def test_one_pass_dispatches_only_fixed_eligible_eis_and_one_eat_snapshot(self):
        if connection.vendor!="postgresql":
            self.skipTest("PostgreSQL controller")
        from xml.etree import ElementTree as ET
        from .intake_controller import run
        from .intake_adapters import eis,eat
        from .eis_intake_transport import Client
        cfg=EisIntakeSettings.load()
        at=timezone.now()
        cfg.enabled=True
        cfg.scope={**cfg.scope,"sources":["eis","eat"],"laws":["fz44"],
                   "methods":["epNotificationEF2020"],"regions":["77"],"window_days":1}
        cfg.controller={"activation_verified":True,"authorized_sources":{"eis":True,"eat":True}}
        cfg.save()
        directory=[{"code":"77"}]
        adapter=eis.Adapter()
        windows=adapter.manual_plan(cfg,{**cfg.scope},at,directory,None)
        planned=adapter.manual_cells(cfg.scope,directory,windows)
        planned.update(state="done")
        current=planned.filter(period="hour").order_by("-window_start").first()
        if current is None:
            self.fail("Expected an eligible hour")
        current.state="pending";current.save(update_fields=["state"])
        old=EisCollectionCell.objects.create(source="eis",window_start=eligible_hour(at)-timedelta(days=5),period="hour",region="77",document_type="epNotificationEF2020")
        future=EisCollectionCell.objects.create(source="eis",window_start=eligible_hour(at)+timedelta(hours=1),period="hour",region="77",document_type="epNotificationEF2020")
        snapshot=ET.fromstring("<responseProcessingResult><ProcessingState>complete</ProcessingState><orderNotificationList/></responseProcessingResult>")
        def send(path,body,token,*,reserve=None,**kwargs):
            reserve()
            return ET.Element("responseConfirmation") if path=="order/requestOrderList" else snapshot
        pressure={"memory_used":100*1024**2,"headroom":400*1024**2,"rss_mb":100,"cpu_busy":False,"disk_free":1024**3}
        with patch.dict("os.environ",{"EAT_API_TOKEN":"offline","EAT_EXT_SYSTEM":"offline","EIS_TOKEN":"offline","TENDER_SOURCE_NETWORK_ENABLED":"1","PSADMIN_SHARED_INTAKE_QUOTA_DIR":"","PSADMIN_INTAKE_SHARED_QUOTA_REQUIRED":"0"}),patch.object(eis.Adapter,"prepare",return_value=directory),patch.object(Client,"manifest",return_value=("test",{})) as manifest,patch("tender_selection.eat_api._send",side_effect=send) as eat_send,patch("tender_selection.intake_controller.resources",return_value=pressure),patch("tender_selection.intake_runtime.resources",return_value=pressure):
            result=run(watch=False,manual_at=at,manual_deadline=at+timedelta(seconds=30))
        self.assertEqual(result["incomplete"],0,(result,list(EisCollectionCell.objects.exclude(state="done").values("source","period","state","error")),EisIntakeSettings.load().controller.get("providers")))
        self.assertEqual(manifest.call_count,1)
        self.assertEqual(eat_send.call_count,2)
        self.assertEqual(EisCollectionCell.objects.filter(source="eat",period="snap",state="done").count(),1)
        old.refresh_from_db();future.refresh_from_db()
        self.assertEqual((old.state,future.state),("pending","pending"))
