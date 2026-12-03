from uuid import uuid4
import contextlib
import io
import json
import os
import runpy
import base64
import gzip
from unittest.mock import patch

from django.conf import settings
from django.http import Http404
from django.contrib.auth import get_user_model
from django.test import TestCase

from .assistant_board_access import access, administrator
from .assistant_tools import AssistantToolError
from .models import OwnerFeedbackEvent, Task, WorkBoardCard
from .workboards import create_board, create_task_card


class AssistantBoardAccessTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("admin", password="test")
        self.board = create_board(self.admin, "Разработка")

    def preview(self, action, arguments, request_id=None):
        return access(self.admin, {"mode": "preview", "request_id": request_id or str(uuid4()),
                                  "action": action, "arguments": arguments})

    def apply(self, preview):
        return access(self.admin, {"mode": "apply", "request_id": preview["request_id"], "digest": preview["digest"]})

    def test_read_preview_apply_and_retry_use_one_card_and_audit(self):
        preview = self.preview("workboard.task_create", {"board_id": self.board.pk, "name": "Проверить цены"})
        self.assertFalse(Task.objects.exists())
        result = self.apply(preview)
        self.assertFalse(result["replayed"])
        self.assertTrue(self.apply(preview)["replayed"])
        self.assertEqual(Task.objects.count(), 1)
        self.assertEqual(OwnerFeedbackEvent.objects.count(), 2)
        snapshot = access(self.admin, {"mode": "boards"})
        self.assertEqual(snapshot["boards"][0]["cards"][0]["task"]["name"], "Проверить цены")

    def test_changed_card_invalidates_preview(self):
        card = create_task_card(self.board, name="Задача")
        preview = self.preview("workboard.task_edit", {"card_id": card.pk, "action": "edit_task", "name": "Новое"})
        card.task.description = "Изменено пользователем"
        card.task.save()
        with self.assertRaisesMessage(AssistantToolError, "Доска изменилась"):
            self.apply(preview)
        card.task.refresh_from_db()
        self.assertEqual(card.task.name, "Задача")

    def test_apply_requires_exact_preview_and_key_cannot_be_reused(self):
        request_id = str(uuid4())
        preview = self.preview("workboard.task_create", {"board_id": self.board.pk, "name": "A"}, request_id)
        with self.assertRaisesMessage(AssistantToolError, "Ключ запроса"):
            self.preview("workboard.task_create", {"board_id": self.board.pk, "name": "B"}, request_id)
        with self.assertRaises(AssistantToolError):
            self.apply({**preview, "digest": "incorrect"})
        self.assertFalse(Task.objects.exists())

    def test_business_failure_rolls_back_and_can_resume(self):
        card = create_task_card(self.board, name="Задача")
        item = self.preview("workboard.task_edit", {"card_id": card.pk, "action": "add_item", "name": "Проверить"})
        self.apply(item)
        done = self.board.columns.get(kind="done")
        preview = self.preview("workboard.card_move", {"card_id": card.pk, "column_id": done.pk})
        with self.assertRaises(AssistantToolError):
            self.apply(preview)
        card.refresh_from_db()
        self.assertEqual(card.column.kind, "queue")
        # A failed attempt did not consume its saved preview.
        with self.assertRaises(AssistantToolError):
            self.apply(preview)

    def test_delete_retry_does_not_need_deleted_target(self):
        card = create_task_card(self.board, name="Временная")
        preview = self.preview("workboard.card_delete", {"card_id": card.pk})
        self.apply(preview)
        self.assertFalse(WorkBoardCard.objects.exists())
        self.assertTrue(self.apply(preview)["replayed"])

    def test_board_plan_is_atomic_and_retry_does_not_repeat_changes(self):
        card = create_task_card(self.board, name="Рабочая карточка")
        commands = [{"action": "workboard.task_edit", "arguments": {
            "card_id": card.pk, "action": "edit_task", "name": "Понятное название"}},
            {"action": "workboard.card_move", "arguments": {
                "card_id": card.pk, "column_id": self.board.columns.get(kind="done").pk}}]
        preview = access(self.admin, {"mode": "batch_preview", "request_id": str(uuid4()), "commands": commands})
        self.assertEqual(len(preview["changes"]), 2)
        request = {"mode": "batch_apply", "request_id": preview["request_id"], "digest": preview["digest"]}
        result = access(self.admin, request)
        self.assertEqual(len(result["result"]), 2)
        self.assertTrue(access(self.admin, request)["replayed"])
        card.refresh_from_db()
        self.assertEqual(card.column.kind, "done")
        self.assertEqual(card.task.name, "Понятное название")

    def test_board_plan_failure_rolls_back_earlier_changes(self):
        card = create_task_card(self.board, name="Сохранить название")
        commands = [{"action": "workboard.task_edit", "arguments": {
            "card_id": card.pk, "action": "edit_task", "name": "Не должно сохраниться"}},
            {"action": "workboard.task_edit", "arguments": {
                "card_id": card.pk, "action": "add_step", "name": "Нет подзадачи", "criterion": "Проверено"}}]
        preview = access(self.admin, {"mode": "batch_preview", "request_id": str(uuid4()), "commands": commands})
        with self.assertRaises(Http404):
            access(self.admin, {"mode": "batch_apply", "request_id": preview["request_id"], "digest": preview["digest"]})
        card.task.refresh_from_db()
        self.assertEqual(card.task.name, "Сохранить название")

    def test_board_plan_rejects_stale_audit_snapshot(self):
        card = create_task_card(self.board, name="Рабочая карточка")
        with self.assertRaisesMessage(AssistantToolError, "подготовки списка"):
            access(self.admin, {"mode": "batch_preview", "request_id": str(uuid4()),
                               "expected_states": {str(self.board.pk): "old-state"},
                               "commands": [{"action": "workboard.card_delete", "arguments": {"card_id": card.pk}}]})
        self.assertTrue(WorkBoardCard.objects.filter(pk=card.pk).exists())

    def test_operator_script_accepts_compressed_change_list(self):
        card = create_task_card(self.board, name="Карточка")
        commands = [{"action": "workboard.task_edit", "arguments": {
            "card_id": card.pk, "action": "edit_task", "name": "Понятное название"}}]
        request = {"mode": "batch_preview", "username": "admin", "request_id": str(uuid4()),
                   "commands_gzip_base64": base64.b64encode(gzip.compress(json.dumps(commands).encode())).decode()}
        output = io.StringIO()
        with patch.dict(os.environ, {"ASSISTANT_TEST_REQUEST": json.dumps(request), "ASSISTANT_RUN_URL": "test-run"}):
            with contextlib.redirect_stdout(output):
                runpy.run_path(str(settings.BASE_DIR / "scripts" / "assistant_test_access.py"))
        preview = json.loads(output.getvalue())
        self.assertEqual(len(preview["changes"]), 1)
        self.assertFalse(preview["executed"])
        card.task.refresh_from_db()
        self.assertEqual(card.task.name, "Карточка")

    def test_non_admin_and_unrelated_action_rejected(self):
        user = get_user_model().objects.create_user("employee")
        with self.assertRaises(AssistantToolError):
            access(user, {"mode": "boards"})
        with self.assertRaises(AssistantToolError):
            self.preview("assistant.catalog", {})
        self.assertEqual(administrator(), self.admin)
        get_user_model().objects.create_superuser("another", password="test")
        with self.assertRaises(AssistantToolError):
            administrator()
        self.assertEqual(administrator("admin"), self.admin)

    def test_actual_operator_script_preserves_existing_cards_and_replays_smoke(self):
        existing = create_task_card(self.board, name="Рабочая карточка")
        request = {"mode": "verify", "username": "admin", "board_id": self.board.pk,
                   "operation_id": str(uuid4())}
        with patch.dict(os.environ, {"ASSISTANT_TEST_REQUEST": json.dumps(request), "ASSISTANT_RUN_URL": "test-run"}):
            for replay in (False, True):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    runpy.run_path(str(settings.BASE_DIR / "scripts" / "assistant_test_access.py"))
                result = json.loads(output.getvalue())
                self.assertEqual(result["replayed"], replay)
                self.assertTrue(result["original_cards_unchanged"])
                self.assertTrue(result["temporary_card_removed"])
        self.assertEqual(list(WorkBoardCard.objects.values_list("pk", flat=True)), [existing.pk])
