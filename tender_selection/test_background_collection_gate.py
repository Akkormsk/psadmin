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
