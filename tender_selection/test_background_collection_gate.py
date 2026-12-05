import os
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from .scheduler import _web_autopull_enabled


class BackgroundCollectionGateTests(SimpleTestCase):
    @patch.dict(os.environ, {
        "TENDER_DISCOVERY_BACKGROUND_ENABLED": "0",
        "TENDER_AUTOPULL_ENABLED": "1",
        "TENDER_AUTOPULL_WEB_ENABLED": "1",
    })
    def test_disabled_environment_blocks_schedulers_before_provider_calls(self):
        self.assertFalse(_web_autopull_enabled())
        for name, option in (
            ("collect_eis", "watch"),
            ("collect_discovery", "watch"),
            ("pull_tenders", "loop"),
        ):
            with self.subTest(command=name), self.assertRaisesMessage(CommandError, "сбор в этом окружении выключен"):
                call_command(name, **{option: True})
        with patch("tender_selection.scheduler._run_once") as run:
            call_command("autopull_tick")
            run.assert_not_called()


class ProviderCutoverGateTests(SimpleTestCase):
    @patch.dict(os.environ, {"TENDER_SOURCE_NETWORK_ENABLED": "0", "EIS_DIRECT_INTAKE": "1"})
    def test_paused_source_rejects_soap_and_documents_before_network(self):
        from urllib.request import Request
        from .eat_api import EatError, _send
        from .eis_docs import EisDocsError, _open_eis
        from .eis_intake_transport import Client, SafeError, secondary_open

        request = Request("https://example.invalid/proof")
        for exception, run in (
            (SafeError, lambda: Client(token="fixture")),
            (SafeError, lambda: secondary_open(request, timeout=1, kind="secondary_soap")),
            (EisDocsError, lambda: _open_eis(request, timeout=1, kind="secondary_soap")),
            (EatError, lambda: _send("order/requestOrderList", b"<proof/>", "fixture")),
        ):
            with self.subTest(exception=exception), self.assertRaises(exception):
                run()

    @patch.dict(os.environ, {"TENDER_DISCOVERY_BACKGROUND_ENABLED": "1", "EIS_DIRECT_INTAKE": "1"})
    def test_cron_keeps_secondary_jobs_in_direct_mode(self):
        with patch("tender_selection.scheduler._run_once") as run:
            call_command("autopull_tick")
        self.assertFalse(run.call_args.kwargs["primary"])
