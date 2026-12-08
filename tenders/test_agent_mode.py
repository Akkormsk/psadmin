"""No paid calls; engine binding and failure behavior."""
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase
from .agent_mode import configured_mode, new_engine, ensure_engine_allowed
from .chat_conversations import create_conversation, respond
from .hermes_transport import HermesError
from .chat_errors import ChatEngineError


class AgentModeTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("mode-owner", "mode@example.test", "fixture")

    def test_test_default_is_hermes_even_when_activation_flags_are_missing(self):
        with patch.dict("os.environ", {"PSADMIN_MANUAL_SYNC_UI": "1"}, clear=True):
            self.assertEqual(configured_mode(), "hermes")
            chat = create_conversation(self.user)
            self.assertEqual(chat.engine_key, "hermes")
            with patch("legacy_agent.agent.reply") as legacy:
                with self.assertRaises(ChatEngineError):
                    respond(chat, self.user, "Привет")
                legacy.assert_not_called()

    def test_legacy_and_auto_are_explicit_and_conversations_are_bound(self):
        with patch.dict("os.environ", {"PSADMIN_AGENT_MODE": "legacy"}, clear=True):
            chat = create_conversation(self.user)
            self.assertEqual(chat.engine_key, "legacy")
            self.assertEqual(ensure_engine_allowed(""), "legacy")
            with self.assertRaises(ChatEngineError):
                ensure_engine_allowed("hermes")
        with patch.dict("os.environ", {"PSADMIN_AGENT_MODE": "hermes"}, clear=True):
            with self.assertRaises(ChatEngineError):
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
            with patch("tenders.hermes_chat.respond_native", side_effect=HermesError("down")), patch("legacy_agent.agent.reply") as legacy:
                with self.assertRaises(ChatEngineError):
                    respond(native, self.user, "Не повторять")
                legacy.assert_not_called()

    def test_retired_local_runtime_cannot_be_selected(self):
        from .models import ChatEngineControl
        from .agent_mode import mode_state
        ChatEngineControl.objects.update_or_create(pk=1, defaults={"mode": "hermes"})
        with patch.dict("os.environ", {"PSADMIN_MANUAL_SYNC_UI": "1",
                                      "PSADMIN_LOCAL_HERMES_RETIRED": "1"}, clear=True):
            self.assertEqual(mode_state(), {"mode": "legacy", "switchable": False})
            self.assertEqual(create_conversation(self.user).engine_key, "legacy")
            with self.assertRaises(ChatEngineError):
                ensure_engine_allowed("hermes")

    def test_invalid_mode_fails_closed(self):
        with patch.dict("os.environ", {"PSADMIN_AGENT_MODE": "typo"}, clear=True):
            with self.assertRaises(ChatEngineError):
                new_engine(self.user)


    def test_ui_switch_persists_and_creates_new_bound_chat(self):
        from django.urls import reverse
        from .models import OwnerInteraction
        self.client.force_login(self.user)
        url = reverse("assistant_conversation_new")
        with patch.dict("os.environ", {"PSADMIN_MANUAL_SYNC_UI": "1"}, clear=True):
            first = self.client.post(url).json()
            self.assertEqual((first["mode"], first["conversation"]["engine"]), ("hermes", "hermes"))
            second = self.client.post(url, {"mode": "legacy"}).json()
            self.assertEqual((second["mode"], second["conversation"]["engine"]), ("legacy", "legacy"))
            self.assertEqual(configured_mode(), "legacy")
            self.assertEqual(OwnerInteraction.objects.get(pk=first["conversation"]["id"]).engine_key, "hermes")
            with patch("tenders.agent_mode._hermes_ready", return_value=False):
                third = self.client.post(url, {"mode": "auto"}).json()
            self.assertEqual((third["mode"], third["conversation"]["engine"]), ("auto", "legacy"))
            self.assertEqual(self.client.post(url, {"mode": "invalid"}).status_code, 409)
            self.assertEqual(configured_mode(), "auto")
            self.assertEqual(OwnerInteraction.objects.count(), 3)

    def test_attachment_cannot_be_added_to_a_chat_of_the_other_engine(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.urls import reverse
        from .models import ConversationAttachment
        self.client.force_login(self.user)
        with patch.dict('os.environ', {'PSADMIN_MANUAL_SYNC_UI': '1'}, clear=True):
            url = reverse('assistant_conversation_new')
            first = self.client.post(url).json()['conversation']['id']
            second = self.client.post(url, {'mode': 'legacy'}).json()['conversation']['id']
            def attach(chat):
                return self.client.post(reverse('assistant_conversation_attachment', args=[chat]),
                                        {'file': SimpleUploadedFile('mode.txt', b'fixture')})
            self.assertEqual(attach(first).status_code, 409)
            self.assertEqual(attach(second).status_code, 201)
            self.assertFalse(ConversationAttachment.objects.filter(conversation_id=first).exists())

    def test_switch_rejected_while_request_or_unknown_hermes_turn_exists(self):
        from django.urls import reverse
        from .agent_mode import chat_operation
        self.client.force_login(self.user)
        url = reverse("assistant_conversation_new")
        with patch.dict("os.environ", {"PSADMIN_MANUAL_SYNC_UI": "1"}, clear=True):
            chat = create_conversation(self.user)
            with chat_operation():
                self.assertEqual(self.client.post(url, {"mode": "legacy"}).status_code, 409)
            chat.context["hermes_turn"] = {"state": "unknown"}
            chat.save(update_fields=["context"])
            self.assertEqual(self.client.post(url, {"mode": "legacy"}).status_code, 409)
            self.assertEqual(configured_mode(), "hermes")

    def test_ui_switch_does_not_change_non_test_environment(self):
        from django.urls import reverse
        self.client.force_login(self.user)
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(self.client.post(reverse("assistant_conversation_new"), {"mode": "auto"}).status_code, 409)
            self.assertFalse(self.client.post(reverse("assistant_conversation_new")).json()["switchable"])
