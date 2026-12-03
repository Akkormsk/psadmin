from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.http import Http404
from django.urls import reverse

from .models import (
    ComponentOperationStep,
    TenderCommercialItem,
    WorkBoardCard,
    WorkBoardColumn,
    WorkCheckpoint,
    WorkCheckpointEvent,
)
from .workboards import create_board, create_task_from_plan, edit_task_work, move_card, task_progress


class TaskRouteTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("route-owner")
        self.other = get_user_model().objects.create_user("route-other")
        self.board = create_board(self.owner, "Разработка")
        self.payload = {"name": "Надёжность чтения", "items": [{"name": "Чтение документов", "steps": [
            {"name": "Извлечение", "checks": ["Таблицы извлечены", "Источники сохранены"]},
            {"name": "Приёмка", "checks": ["Повтор проверен"]}]}]}
        self.card = create_task_from_plan(self.board, self.owner, self.payload)
        self.checks = list(WorkCheckpoint.objects.order_by("step__position", "position"))
        self.done = self.board.columns.get(kind=WorkBoardColumn.Kind.DONE)

    def toggle(self, check, value):
        edit_task_work(self.card, self.owner, "toggle_check", {"checkpoint_id": check.pk, "completed": value})

    def test_rename_check_keeps_completion_identity_and_history(self):
        from .assistant_tools import execute_tool
        checkpoint = self.checks[0]
        self.toggle(checkpoint, True)
        checkpoint.refresh_from_db()
        completed_at, actor_id = checkpoint.completed_at, checkpoint.completed_by_id
        events = list(checkpoint.events.values_list("pk", flat=True))
        execute_tool("workboard.task_edit", self.owner, {
            "card_id": self.card.pk, "action": "edit_check", "checkpoint_id": checkpoint.pk,
            "name": "На выбранном тендере сравнить таблицу с документом",
        }, confirmed=True)
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.name, "На выбранном тендере сравнить таблицу с документом")
        self.assertEqual((checkpoint.completed_at, checkpoint.completed_by_id), (completed_at, actor_id))
        self.assertEqual(list(checkpoint.events.values_list("pk", flat=True)), events)

    def test_rename_rejects_other_cards_check_and_blank_name(self):
        other = create_task_from_plan(self.board, self.owner, {"name": "Другая", "items": [
            {"name": "Подзадача", "steps": [{"name": "Шаг", "checks": ["Чужой критерий"]}]}]})
        check = WorkCheckpoint.objects.get(step__route_plan__commercial_item__task=other.task)
        with self.assertRaises(Http404):
            edit_task_work(self.card, self.owner, "edit_check", {"checkpoint_id": check.pk, "name": "Новое"})
        with self.assertRaises(ValidationError):
            edit_task_work(self.card, self.owner, "edit_check", {"checkpoint_id": self.checks[0].pk, "name": " "})

    def test_archive_and_restore_keep_route_checks_and_completion_history(self):
        from .assistant_board_access import board_snapshot
        from .assistant_tools import execute_tool
        checkpoint = self.checks[0]
        self.toggle(checkpoint, True)
        checkpoint.refresh_from_db()
        completed_at = checkpoint.completed_at
        events = list(checkpoint.events.values_list("pk", flat=True))
        item = self.card.task.commercial_items.get()
        payload = {"card_id": self.card.pk, "action": "archive_item", "item_id": item.pk}
        execute_tool("workboard.task_edit", self.owner, payload, confirmed=True)
        execute_tool("workboard.task_edit", self.owner, payload, confirmed=True)
        self.assertEqual(task_progress(self.card.task)["total"], 0)
        self.assertEqual(board_snapshot(self.board)["cards"][0]["archived_items"][0]["item"]["id"], item.pk)
        with self.assertRaises(Http404):
            self.toggle(checkpoint, False)
        execute_tool("workboard.task_edit", self.owner, {**payload, "action": "restore_item"}, confirmed=True)
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.completed_at, completed_at)
        self.assertEqual(list(checkpoint.events.values_list("pk", flat=True)), events)
        self.assertEqual(task_progress(self.card.task)["total"], 1)

    def test_archive_rejects_another_tasks_item(self):
        other = create_task_from_plan(self.board, self.owner, {"name": "Другая", "items": [{"name": "Чужая"}]})
        with self.assertRaises(Http404):
            edit_task_work(self.card, self.owner, "archive_item", {"item_id": other.task.commercial_items.get().pk})

    def test_sequential_completion_audit_and_done(self):
        with self.assertRaises(ValidationError):
            self.toggle(self.checks[2], True)
        with self.assertRaises(ValidationError):
            move_card(self.card, self.done)
        for check in self.checks:
            self.toggle(check, True)
        self.toggle(self.checks[2], True)
        self.assertEqual(WorkCheckpointEvent.objects.count(), 3)
        self.assertEqual(task_progress(self.card.task)["percent"], 100)
        move_card(self.card, self.done)
        with self.assertRaises(ValidationError):
            self.toggle(self.checks[0], False)
        self.toggle(self.checks[2], False)
        self.card.refresh_from_db()
        self.assertIsNone(self.card.completed_at)
        self.assertEqual(self.card.column.kind, WorkBoardColumn.Kind.QUEUE)
        self.assertEqual(WorkCheckpointEvent.objects.count(), 4)

    def test_detail_and_cross_card_permission(self):
        url = reverse("workboard_task_detail", args=[self.card.pk])
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(url), "Чтение документов")
        self.assertContains(self.client.get(url), "Источники сохранены")
        other = create_task_from_plan(self.board, self.owner, {"name": "Другая задача"})
        response = self.client.post(reverse("workboard_task_edit", args=[other.pk]),
                                    {"action": "toggle_check", "checkpoint_id": self.checks[0].pk, "completed": "1"})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(WorkCheckpoint.objects.get(pk=self.checks[0].pk).completed_at)

    def test_import_rolls_back_and_returns_actual_card(self):
        self.client.force_login(self.owner)
        url = reverse("workboard_task_import", args=[self.board.pk])
        before = WorkBoardCard.objects.count()
        response = self.client.post(url, {"name": "Неполная", "items": [{"name": "Без проверки", "steps": [{"name": "Этап"}]}]}, content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(WorkBoardCard.objects.count(), before)
        response = self.client.post(url, self.payload, content_type="application/json")
        self.assertEqual(response.status_code, 201)
        card = WorkBoardCard.objects.get(pk=response.json()["card_id"])
        self.assertEqual(task_progress(card.task)["total"], 1)
        self.assertEqual(card.pk, self.card.pk)
        self.assertEqual(WorkBoardCard.objects.count(), before)

    def test_manual_stage_cannot_be_saved_for_commercial_item(self):
        from tender_selection.models import Tender
        from .models import TenderCommercialItem, ComponentRoutePlan, ComponentOperationStep
        tender = Tender.objects.create(purchase_number="777", title="Печать")
        item = TenderCommercialItem.objects.create(tender=tender, source_key="source", display_name="Печать")
        plan = ComponentRoutePlan.objects.create(commercial_item=item, scope=ComponentRoutePlan.Scope.SHARED)
        with self.assertRaises(ValidationError):
            ComponentOperationStep.objects.create(route_plan=plan, manual_name="Ручной этап", position=0)

    def test_delete_imported_task_with_route_and_history(self):
        from .models import Task, TenderCommercialItem, ComponentRoutePlan, ComponentOperationStep
        self.toggle(self.checks[0], True)
        other = create_task_from_plan(self.board, self.owner, {
            "name": "Другая задача",
            "items": [{"name": "Проверка", "steps": [{"name": "Этап", "checks": ["Готово"]}]}],
        })
        other_check = WorkCheckpoint.objects.get(step__route_plan__commercial_item__task_id=other.task_id)
        edit_task_work(other, self.owner, "toggle_check", {"checkpoint_id": other_check.pk, "completed": True})
        task_id = self.card.task_id
        item_ids = list(TenderCommercialItem.objects.filter(task_id=task_id).values_list("pk", flat=True))
        plan_ids = list(ComponentRoutePlan.objects.filter(commercial_item_id__in=item_ids).values_list("pk", flat=True))
        step_ids = list(ComponentOperationStep.objects.filter(route_plan_id__in=plan_ids).values_list("pk", flat=True))
        check_ids = [check.pk for check in self.checks]
        self.client.force_login(self.owner)
        response = self.client.post(reverse("workboard_card_delete", args=[self.card.pk]))
        self.assertRedirects(response, f"{reverse('workboard_list')}?board={self.board.pk}")
        self.assertFalse(WorkBoardCard.objects.filter(pk=self.card.pk).exists())
        self.assertFalse(Task.objects.filter(pk=task_id).exists())
        self.assertFalse(TenderCommercialItem.objects.filter(pk__in=item_ids).exists())
        self.assertFalse(ComponentRoutePlan.objects.filter(pk__in=plan_ids).exists())
        self.assertFalse(ComponentOperationStep.objects.filter(pk__in=step_ids).exists())
        self.assertFalse(WorkCheckpoint.objects.filter(pk__in=check_ids).exists())
        self.assertFalse(WorkCheckpointEvent.objects.filter(checkpoint_id__in=check_ids).exists())
        self.assertTrue(WorkBoardCard.objects.filter(pk=other.pk).exists())
        self.assertTrue(WorkCheckpointEvent.objects.filter(checkpoint_id=other_check.pk).exists())

    def test_file_import_returns_to_board_with_task_in_queue(self):
        import json
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.client.force_login(self.owner)
        payload = {"name": "Импорт из файла", "items": self.payload["items"]}
        upload = SimpleUploadedFile("plan.json", json.dumps(payload).encode(), content_type="application/json")
        response = self.client.post(reverse("workboard_task_import", args=[self.board.pk]), {"plan_file": upload})
        self.assertRedirects(response, f"{reverse('workboard_list')}?board={self.board.pk}")
        card = WorkBoardCard.objects.get(board=self.board, task__name=payload["name"])
        self.assertEqual(card.column.kind, WorkBoardColumn.Kind.QUEUE)
        self.assertContains(self.client.get(response.url), payload["name"])

    def test_task_uses_shared_workspace_and_post_stays_embedded(self):
        self.client.force_login(self.owner)
        board = self.client.get(reverse("workboard_list") + f"?board={self.board.pk}")
        self.assertContains(board, 'data-workspace-title="Надёжность чтения"')
        self.assertContains(board, 'data-workspace-open')
        url = reverse("workboard_task_detail", args=[self.card.pk])
        embedded = self.client.get(url + "?workspace=1")
        self.assertEqual(embedded.headers["X-Frame-Options"], "SAMEORIGIN")
        self.assertNotContains(embedded, 'id="assistant-launcher"')
        self.assertContains(embedded, 'data-workspace-single-layer')
        self.assertContains(embedded, 'ps-workboard-card-state')
        response = self.client.post(reverse("workboard_task_edit", args=[self.card.pk]) + "?workspace=1",
                                    {"action": "toggle_check", "checkpoint_id": self.checks[0].pk, "completed": "1"})
        self.assertRedirects(response, url + "?workspace=1")
        self.assertTrue(WorkCheckpoint.objects.get(pk=self.checks[0].pk).completed_at)

    def test_approved_task_layout(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("workboard_task_detail", args=[self.card.pk]) + "?workspace=1")
        self.assertContains(response, 'wb-task-inner')
        self.assertContains(response, 'wb-task-items')
        self.assertNotContains(response, 'class="panel wb-panel"')
        self.assertContains(response, 'wb-route-arrow')
        self.assertContains(response, 'role="checkbox"', count=3)
        self.assertContains(response, 'name="checkpoint_id"')
        self.assertContains(response, 'value="move_item"')
        self.assertContains(response, 'value="delete_step"')
        self.assertContains(response, 'value="move_check"')
        self.assertContains(response, 'data-wb-grip=', count=6)
        self.assertContains(response, 'class="wb-task-workflow"')
        self.assertContains(response, 'aria-current="step"')
        self.assertContains(response, 'aria-label="Далее: Готово"')
        self.assertNotContains(response, 'id="wb-target"')
        self.assertNotContains(response, 'name="direction" value="up"')
        self.assertNotContains(response, 'name="direction" value="down"')

    def test_subtasks_steps_and_checks_can_be_reordered(self):
        edit_task_work(self.card, self.owner, "add_item", {"name": "Вторая подзадача"})
        first_item, second_item = list(self.card.task.commercial_items.order_by("position", "pk"))
        edit_task_work(self.card, self.owner, "move_item", {
            "item_id": second_item.pk, "direction": "up",
        })
        self.assertEqual(
            list(self.card.task.commercial_items.order_by("position", "pk").values_list("pk", flat=True)),
            [second_item.pk, first_item.pk],
        )

        steps = list(first_item.route_plans.get().steps.order_by("position", "pk"))
        edit_task_work(self.card, self.owner, "move_step", {
            "step_id": steps[1].pk, "direction": "up",
        })
        self.assertEqual(
            list(first_item.route_plans.get().steps.order_by("position", "pk").values_list("pk", flat=True)),
            [steps[1].pk, steps[0].pk],
        )

        checks = list(steps[0].checkpoints.order_by("position", "pk"))
        edit_task_work(self.card, self.owner, "move_check", {
            "checkpoint_id": checks[1].pk, "direction": "up",
        })
        self.assertEqual(
            list(steps[0].checkpoints.order_by("position", "pk").values_list("pk", flat=True)),
            [checks[1].pk, checks[0].pk],
        )

    def test_drag_reorders_siblings_in_one_post_and_rejects_other_parent(self):
        for name in ("Вторая подзадача", "Третья подзадача"):
            edit_task_work(self.card, self.owner, "add_item", {"name": name})
        items = list(self.card.task.commercial_items.order_by("position", "pk"))
        self.client.force_login(self.owner)
        url = reverse("workboard_task_edit", args=[self.card.pk])
        self.client.post(url, {"action": "move_item", "item_id": items[2].pk,
                               "direction": "before", "anchor_id": items[0].pk})
        self.assertEqual(list(self.card.task.commercial_items.order_by("position", "pk").values_list("pk", flat=True)),
                         [items[2].pk, items[0].pk, items[1].pk])
        edit_task_work(self.card, self.owner, "add_step", {"item_id": items[0].pk, "name": "Контроль", "criterion": "Проверено"})
        steps = list(items[0].route_plans.get().steps.all())
        self.client.post(url, {"action": "move_step", "step_id": steps[0].pk,
                               "direction": "after", "anchor_id": steps[2].pk})
        self.assertEqual(list(items[0].route_plans.get().steps.values_list("pk", flat=True)),
                         [steps[1].pk, steps[2].pk, steps[0].pk])
        edit_task_work(self.card, self.owner, "add_check", {"step_id": steps[0].pk, "name": "Третья проверка", "required": True})
        checks = list(steps[0].checkpoints.all())
        self.client.post(url, {"action": "move_check", "checkpoint_id": checks[2].pk,
                               "direction": "before", "anchor_id": checks[0].pk})
        expected = [checks[2].pk, checks[0].pk, checks[1].pk]
        self.assertEqual(list(steps[0].checkpoints.values_list("pk", flat=True)), expected)
        with self.assertRaises(ValidationError):
            edit_task_work(self.card, self.owner, "move_check", {"checkpoint_id": checks[2].pk,
                "direction": "after", "anchor_id": steps[1].checkpoints.first().pk})
        self.assertEqual(list(steps[0].checkpoints.values_list("pk", flat=True)), expected)

    def test_status_strip_follows_current_board_order_and_names(self):
        from .workboards import add_column
        first = add_column(self.board, "Согласование")
        second = add_column(self.board, "Логистика")
        self.client.force_login(self.owner)
        url = reverse("workboard_task_detail", args=[self.card.pk])
        page = self.client.get(url)
        self.assertEqual(page.context["next_column"], first)
        self.assertContains(page, 'aria-label="Далее: Согласование"')
        first.name = "Производство"
        first.save(update_fields=["name"])
        self.assertContains(self.client.get(url), 'aria-label="Далее: Производство"')
        self.client.post(reverse("workboard_card_move", args=[self.card.pk]),
                         {"column_id": second.pk, "from_task": "1"})
        self.card.refresh_from_db()
        self.assertEqual(self.card.column, second)
        page = self.client.get(url)
        self.assertEqual(page.context["next_column"], self.done)
        self.assertContains(page, 'aria-label="Далее: Готово"')
        self.client.post(reverse("workboard_card_move", args=[self.card.pk]),
                         {"column_id": self.done.pk, "from_task": "1"})
        self.card.refresh_from_db()
        self.assertEqual(self.card.column, second)
        for check in self.checks:
            self.toggle(check, True)
        move_card(self.card, self.done)
        page = self.client.get(url)
        self.assertIsNone(page.context["next_column"])
        self.assertNotContains(page, 'class="button-success wb-task-next"')

    def test_subtask_step_and_check_deletion_stays_inside_task(self):
        other = create_task_from_plan(self.board, self.owner, {
            "name": "Соседняя задача",
            "items": [{"name": "Не трогать", "steps": [{"name": "Этап", "checks": ["Критерий"]}]}],
        })
        other_item = other.task.commercial_items.get()
        first_item = self.card.task.commercial_items.get()
        first_step, second_step = list(first_item.route_plans.get().steps.order_by("position", "pk"))
        first_check = first_step.checkpoints.first()
        self.toggle(first_check, True)

        edit_task_work(self.card, self.owner, "delete_check", {"checkpoint_id": first_check.pk})
        self.assertFalse(WorkCheckpoint.objects.filter(pk=first_check.pk).exists())
        self.assertFalse(WorkCheckpointEvent.objects.filter(checkpoint_id=first_check.pk).exists())

        edit_task_work(self.card, self.owner, "delete_step", {"step_id": second_step.pk})
        self.assertFalse(ComponentOperationStep.objects.filter(pk=second_step.pk).exists())

        edit_task_work(self.card, self.owner, "delete_item", {"item_id": first_item.pk})
        self.assertFalse(TenderCommercialItem.objects.filter(pk=first_item.pk).exists())
        self.assertTrue(TenderCommercialItem.objects.filter(pk=other_item.pk).exists())
