"""No paid calls; engine binding and failure behavior."""
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase
from .agent_mode import configured_mode, new_engine, ensure_engine_allowed
from .assistant_conversations import create_conversation, respond
from .hermes_transport import HermesError


class AgentModeTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("mode-owner", "mode@example.test", "fixture")

    def test_test_default_is_hermes_even_when_activation_flags_are_missing(self):
        with patch.dict("os.environ", {"PSADMIN_MANUAL_SYNC_UI": "1"}, clear=True):
            self.assertEqual(configured_mode(), "hermes")
            chat = create_conversation(self.user)
            self.assertEqual(chat.engine_key, "hermes")
            with patch("tenders.assistant_agent.reply") as legacy:
                with self.assertRaises(HermesError):
                    respond(chat, self.user, "Привет")
                legacy.assert_not_called()

    def test_legacy_and_auto_are_explicit_and_conversations_are_bound(self):
        with patch.dict("os.environ", {"PSADMIN_AGENT_MODE": "legacy"}, clear=True):
            chat = create_conversation(self.user)
            self.assertEqual(chat.engine_key, "legacy")
            self.assertEqual(ensure_engine_allowed(""), "legacy")
            with self.assertRaises(HermesError):
                ensure_engine_allowed("hermes")
        with patch.dict("os.environ", {"PSADMIN_AGENT_MODE": "hermes"}, clear=True):
            with self.assertRaises(HermesError):
                respond(chat, self.user, "Не переключать")
        with patch.dict("os.environ", {"PSADMIN_AGENT_MODE": "auto"}, clear=True):
            with patch("tenders.agent_mode._hermes_ready", return_value=False):
                self.assertEqual(new_engine(self.user), "legacy")
            with patch("tenders.agent_mode._hermes_ready", return_value=True):
                self.assertEqual(new_engine(self.user), "hermes")
            self.assertEqual(ensure_engine_allowed(chat.engine_key), "legacy")
            native = create_conversation(self.user)
            # A failed native turn must not be replayed by Legacy.
            native.engine_key = "hermes"
            with patch("tenders.hermes_chat.respond_native", side_effect=HermesError("down")), patch("tenders.assistant_agent.reply") as legacy:
                with self.assertRaises(HermesError):
                    respond(native, self.user, "Не повторять")
                legacy.assert_not_called()

    def test_invalid_mode_fails_closed(self):
        with patch.dict("os.environ", {"PSADMIN_AGENT_MODE": "typo"}, clear=True):
            with self.assertRaises(HermesError):
                new_engine(self.user)
