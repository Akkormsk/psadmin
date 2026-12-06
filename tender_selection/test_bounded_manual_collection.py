from datetime import timedelta
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase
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
