import os
from unittest.mock import patch

from django.test import SimpleTestCase

from . import scheduler


class TenderAutopullSafetyTests(SimpleTestCase):
    def test_web_autopull_requires_a_separate_explicit_flag(self):
        with patch.dict(os.environ, {"TENDER_AUTOPULL_ENABLED": "1"}, clear=True):
            self.assertFalse(scheduler._web_autopull_enabled())

    def test_web_autopull_starts_only_when_both_flags_are_enabled(self):
        with patch.dict(
            os.environ,
            {
                "TENDER_AUTOPULL_ENABLED": "1",
                "TENDER_AUTOPULL_WEB_ENABLED": "1",
            },
            clear=True,
        ):
            self.assertTrue(scheduler._web_autopull_enabled())


class AutopullTickCommandTests(SimpleTestCase):
    def test_runs_one_cycle_without_price_stats(self):
        from django.core.management import call_command

        with patch.object(scheduler, "_run_once") as run_once:
            call_command("autopull_tick")

        run_once.assert_called_once()
        tick = run_once.call_args.args[0]
        self.assertNotEqual(tick % scheduler._STATS_EVERY_TICKS, 0)


    @patch.dict(os.environ, {"TENDER_DISCOVERY_BACKGROUND_ENABLED": "1", "EAT_PULL_ENABLED": "1"})
    def test_secondary_only_keeps_existing_updates_without_primary_requests(self):
        from contextlib import ExitStack
        from django.core.management import call_command

        updates = (
            "retry_pending_notifications", "retry_pending_documents", "retry_pending_outcomes",
            "retry_pending_protocols", "retry_pending_deadlines",
        )
        with ExitStack() as stack:
            primary = stack.enter_context(patch("tender_selection.services.run_pull"))
            eat = stack.enter_context(patch("tender_selection.eat_service.run_eat_pull"))
            stats = stack.enter_context(patch("tender_selection.stats.collect_price_stats"))
            cleanup = stack.enter_context(patch("tender_selection.services.purge_stale", return_value={}))
            handlers = [
                stack.enter_context(patch(f"tender_selection.services.{name}", return_value=(0, 0)))
                for name in updates
            ]
            call_command("autopull_tick", secondary_only=True)
        primary.assert_not_called()
        eat.assert_not_called()
        stats.assert_not_called()
        for handler in [*handlers, cleanup]:
            handler.assert_called_once()
