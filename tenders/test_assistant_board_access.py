from uuid import uuid4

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
