"""The switch changes only the desired host state, never provider filters."""
from pathlib import Path
from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.db import connection
from django.urls import reverse
from django.utils import timezone
from .collector_control_state import desired, publish, set_desired
from .models import EisCollectionCell, EisIntakeSettings


@override_settings(SECURE_SSL_REDIRECT=False)
class CollectorControlTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        set_desired(self.directory, "run")
        publish(self.directory, "running")
        env = patch.dict("os.environ", {"EIS_DIRECT_INTAKE":"1",
            "TENDER_DISCOVERY_BACKGROUND_ENABLED":"1", "PSADMIN_MANUAL_SYNC_UI":"0",
            "PSADMIN_COLLECTOR_CONTROL_DIR":self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.owner = get_user_model().objects.create_superuser("collector-owner", password="fixture")
        self.client.force_login(self.owner)
        self.url = reverse("tender_selection:collector_control")
        self.config = EisIntakeSettings.load()
        self.config.enabled = True
        self.config.save(update_fields=["enabled"])

    def test_switch_is_separate_from_filters_and_actual_host_status(self):
        original = (self.config.scope, self.config.rules, self.config.enabled, self.config.controller)
        response = self.client.get(reverse("tender_selection:settings"))
        self.assertContains(response, 'role="switch" id="collector-enabled"')
        self.assertContains(response, 'class="eis-collector-track"')
        self.assertContains(response, "Фоновый сбор тендеров")
        html = response.content.decode()
        # Keep the switch inside the existing primary filter panel, not a third card.
        header = html.index("1. Первичный фильтр")
        switch = html.index('id="collector-control"')
        sources = html.index('class="eis-field-label">Источники закупок', switch)
        self.assertLess(header, switch)
        self.assertLess(switch, sources)
        self.assertNotIn("</section>", html[header:sources])
        self.assertNotIn('<section class="panel" id="collector-control"', html)
        self.assertEqual(self.client.get(self.url).json()["actual"], "running")
        paused = self.client.post(self.url, {"desired":"pause"}).json()
        self.assertFalse(paused["enabled"])
        self.assertEqual(paused["actual"], "running")
        self.assertEqual(desired(self.directory), "pause")
        publish(self.directory, "stopped")
        self.assertEqual(self.client.get(self.url).json()["actual"], "stopped")
        resumed = self.client.post(self.url, {"desired":"run"}).json()
        self.assertTrue(resumed["enabled"])
        self.assertEqual(resumed["actual"], "stopped")
        publish(self.directory, "running")
        self.assertEqual(self.client.get(self.url).json()["actual"], "running")
        self.config.refresh_from_db()
        self.assertEqual((self.config.scope, self.config.rules, self.config.enabled, self.config.controller), original)

    def test_restart_preflight_respects_saved_provider_subset(self):
        from scripts.verify_source_cutover import main
        self.config.scope = {**self.config.scope, "sources":["eis"]}
        self.config.controller = {"activation_verified":True,"authorized_sources":{"eis":True,"eat":False}}
        self.config.save(update_fields=["scope","controller"])
        with patch.dict("os.environ", {"EIS_TOKEN":"offline", "EAT_API_TOKEN":"offline",
                                       "EAT_EXT_SYSTEM":"offline", "TENDER_SOURCE_NETWORK_ENABLED":"1"}):
            main(runtime=True)
            with self.assertRaises(SystemExit):
                main()
        self.config.refresh_from_db()
        self.assertEqual(self.config.scope["sources"], ["eis"])
        self.assertFalse(self.config.controller["authorized_sources"]["eat"])

    def test_permission_invalid_command_and_test_isolation(self):
        other = get_user_model().objects.create_user("collector-user", password="fixture")
        client = Client()
        client.force_login(other)
        self.assertEqual(client.post(self.url, {"desired":"pause"}).status_code, 403)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.owner)
        self.assertEqual(csrf.post(self.url, {"desired":"pause"}).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"desired":"docker stop"}).status_code, 409)
        with patch.dict("os.environ", {"PSADMIN_MANUAL_SYNC_UI":"1"}):
            self.assertFalse(self.client.get(self.url).json()["available"])
            self.assertEqual(self.client.post(self.url, {"desired":"pause"}).status_code, 409)
        self.assertEqual(desired(self.directory), "run")
        (self.directory / "status.json").unlink()
        self.assertFalse(self.client.get(self.url).json()["available"])
        self.assertEqual(self.client.post(self.url, {"desired":"pause"}).status_code, 409)


class CollectorResumeTests(TransactionTestCase):
    def test_interrupted_cell_retains_identity_and_is_recovered(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL advisory lock")
        from .intake_controller import run
        from .eis_intake_controller import eligible_hour
        cfg = EisIntakeSettings.load()
        cfg.enabled = True
        cfg.scope = {**cfg.scope, "sources":[]}
        cfg.save()
        cell = EisCollectionCell.objects.create(source="eis", window_start=eligible_hour(timezone.now()),
            period="hour", region="77", document_type="epNotificationEF2020", state="running", attempts=1)
        original_pk = cell.pk
        run(watch=True, stop_requested=lambda: True)
        cell.refresh_from_db()
        self.assertEqual(cell.state, "retry")
        self.assertEqual(cell.pk, original_pk)
        self.assertEqual(cell.attempts, 1)
        # A new controller can reacquire the advisory lock; no queue reset or
        # network request is required to resume an existing saved scope.
        run(watch=False)
        self.assertEqual(EisCollectionCell.objects.count(), 1)
        self.assertTrue(EisCollectionCell.objects.filter(pk=original_pk, state="retry").exists())
        cfg.refresh_from_db()
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.scope["sources"], [])


    def test_shutdown_drains_submitted_work_and_restart_continues_remaining_cell(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL integration")
        from threading import Event
        from .intake_controller import run
        from .intake_adapters import eis
        from .eis_intake_controller import eligible_hour
        from .eis_intake_transport import Client
        from .models import EisRequestReceipt
        cfg = EisIntakeSettings.load()
        now = timezone.now()
        cfg.enabled = True
        cfg.started_at = now
        cfg.scope = {**cfg.scope, "sources":["eis"], "regions":["77"],
                     "methods":["epNotificationEF2020"]}
        cfg.controller = {"index_repair_version":2}
        cfg.save()
        first = EisCollectionCell.objects.create(source="eis", window_start=eligible_hour(now),
            period="hour", region="77", document_type="epNotificationEF2020")
        second = EisCollectionCell.objects.create(source="eis", window_start=eligible_hour(now)-timedelta(hours=1),
            period="hour", region="77", document_type="epNotificationEF2020")
        stop = Event()
        def manifest(client,*args):
            client.reserve("primary_soap")
            stop.set()
            return "offline", {}
        pressure = {"memory_used":100*1024**2, "headroom":400*1024**2,
                    "rss_mb":100, "cpu_busy":False, "disk_free":1024**3}
        with patch.dict("os.environ", {"EIS_TOKEN":"offline","TENDER_SOURCE_NETWORK_ENABLED":"1"}), \
             patch.object(eis.Adapter,"prepare",return_value=[{"code":"77","name":"Test"}]), \
             patch.object(eis.Adapter,"plan",return_value="prepared"), \
             patch.object(Client,"manifest",manifest), \
             patch("tender_selection.intake_controller.resources",return_value=pressure), \
             patch("tender_selection.intake_runtime.resources",return_value=pressure):
            run(watch=True, stop_requested=stop.is_set)
            self.assertEqual(EisCollectionCell.objects.filter(state="done").count(),1)
            self.assertEqual(EisCollectionCell.objects.filter(state="pending").count(),1)
            self.assertEqual(EisRequestReceipt.objects.count(),1)
            run(watch=False)
        self.assertEqual(set(EisCollectionCell.objects.filter(state="done").values_list("pk",flat=True)), {first.pk,second.pk})
        self.assertEqual(EisRequestReceipt.objects.count(),2)
        cfg.refresh_from_db()
        self.assertEqual(cfg.scope["sources"],["eis"])
