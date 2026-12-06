from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.template.loader import render_to_string
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from tender_selection.models import Tender
from orders.models import OrderPreferences
from .models import (
    CalculationComponent, ComponentOperationStep, ComponentRoutePlan,
    ProcessDefinition, Task, TenderCommercialItem, TenderSourceItem,
    WorkBoardCard, WorkCheckpoint, WorkCheckpointEvent,
)
from .workboards import create_board, create_tender_card, edit_task_work, task_progress


@override_settings(SECURE_SSL_REDIRECT=False)
class TenderExecutionTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_superuser("execution-owner", password="x")
        self.client.force_login(self.owner)
        self.tender = Tender.objects.create(purchase_number="winter-execution", title="Зима в Подмосковье",
                                            outcome_status=Tender.OUTCOME_WON)
        self.source = TenderSourceItem.objects.create(
            tender=self.tender, source_key="notification:1", original_text="Шар ёлочный",
            quantity=Decimal("500"), unit="шт.",
            requirements={"characteristics": [{"name": "Диаметр", "value": "8 см"}]},
        )
        self.good = TenderCommercialItem.objects.create(
            tender=self.tender, source_key="good:1", display_name="Шар ёлочный",
            quantity=Decimal("500"), unit="шт.", requirements={"characteristics": [{"name": "Цвет", "value": "Серебристый"}]},
        )
        self.good.source_items.add(self.source)
        component = CalculationComponent.objects.create(
            commercial_item=self.good, source_item=self.source, name="Шар", unit="шт.",
        )
        plan = ComponentRoutePlan.objects.create(commercial_item=self.good, component=component,
                                                 scope="component", status="ready")
        process = ProcessDefinition.objects.create(name="УФ-печать для теста исполнения", role="production")
        self.step = ComponentOperationStep.objects.create(route_plan=plan, process=process, position=0,
                                                          details={"method": "УФ"})
        self.board = create_board(self.owner, "Заказы в исполнении")
        OrderPreferences.objects.create(user=self.owner, default_board=self.board)

    def test_won_tender_button_creates_real_card_with_independent_route(self):
        action = reverse("workboard_tender_add", args=[self.tender.pk])
        html = render_to_string("tenders/_execution_action.html", {"tender": self.tender})
        self.assertIn(action, html)
        self.assertIn("Передать в исполнение", html)
        self.assertEqual(self.client.post(action).status_code, 302)
        card = WorkBoardCard.objects.get(tender=self.tender)
        self.assertEqual(card.board, self.board)
        self.assertEqual(card.column.kind, "queue")
        self.assertIsNotNone(card.task_id)
        self.assertEqual(card.task.name, self.tender.title)
        item = card.task.commercial_items.get()
        self.assertEqual(item.quantity, self.good.quantity)
        self.assertEqual(item.unit, self.good.unit)
        self.assertIsNone(item.tender_id)
        self.assertEqual({r["name"] for r in item.requirements["characteristics"]}, {"Цвет", "Диаметр"})
        step = item.route_plans.get().steps.get()
        self.assertNotEqual(step.pk, self.step.pk)
        self.assertEqual(step.display_name, self.step.display_name)
        check = step.checkpoints.get()
        self.assertIsNone(check.completed_at)
        self.assertFalse(self.step.checkpoints.exists())
        url = reverse("workboard_task_detail", args=[card.pk])
        page = self.client.get(reverse("workboard_list") + "?board=" + str(self.board.pk))
        self.assertContains(page, 'href="' + url + '"')
        self.assertNotContains(page, 'href="' + reverse("tender_selection:detail", args=[self.tender.pk]) + '"')
        detail = self.client.get(url)
        self.assertContains(detail, "Зима в Подмосковье")
        self.assertContains(detail, "Шар ёлочный")
        self.assertContains(detail, "Серебристый")
        self.assertContains(detail, "8 см")
        self.assertContains(detail, "УФ-печать для теста исполнения")
        self.assertNotContains(detail, 'aria-label="Раздел тендеров"')
        self.assertContains(detail, "Источник:")
        edit_task_work(card, self.owner, "toggle_check", {"checkpoint_id": check.pk, "completed": "1"})
        self.assertEqual(task_progress(card.task)["done"], 1)
        self.assertTrue(WorkCheckpointEvent.objects.filter(checkpoint=check, completed=True).exists())
        edit_task_work(card, self.owner, "edit_item", {"item_id": item.pk, "name": "Рабочее название"})
        self.good.refresh_from_db()
        self.tender.refresh_from_db()
        self.assertEqual(self.good.display_name, "Шар ёлочный")
        self.assertEqual(self.tender.title, "Зима в Подмосковье")
        self.assertFalse(self.step.checkpoints.exists())
        self.client.post(action)
        self.assertEqual(WorkBoardCard.objects.filter(tender=self.tender).count(), 1)
        self.assertEqual(Task.objects.filter(workboard_card__tender=self.tender).count(), 1)
        existing = render_to_string("tenders/_execution_action.html", {"tender": self.tender, "execution_card": card})
        self.assertIn(url, existing)
        self.assertNotIn("Передать в исполнение", existing)

    def test_draft_cannot_create_execution_and_owner_scope_is_retained(self):
        draft = Tender.objects.create(purchase_number="not-won", title="Черновик")
        with self.assertRaises(ValidationError):
            create_tender_card(self.board, draft)
        self.assertEqual(self.client.post(reverse("workboard_tender_add", args=[draft.pk])).status_code, 404)
        another = get_user_model().objects.create_superuser("foreign-execution", password="x")
        foreign = create_board(another, "Чужая")
        self.assertEqual(self.client.post(reverse("workboard_tender_add", args=[self.tender.pk]), {"board_id": foreign.pk}).status_code, 404)
        card = create_tender_card(self.board, self.tender)
        self.client.force_login(another)
        self.assertEqual(self.client.get(reverse("workboard_task_detail", args=[card.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse("workboard_task_edit", args=[card.pk]), {"action": "edit_task", "name": "Чужое"}).status_code, 403)

    def test_source_tender_state_changes_do_not_prevent_working_on_execution(self):
        from .workboards import move_card
        card = create_tender_card(self.board, self.tender)
        self.tender.outcome_status = Tender.OUTCOME_LOST
        self.tender.save(update_fields=["outcome_status"])
        from .workboards import add_column
        target = add_column(self.board, "В работе")
        self.assertEqual(move_card(card, target).column_id, target.pk)

    def test_no_saved_products_creates_editable_empty_task_not_fabricated_goods(self):
        tender = Tender.objects.create(purchase_number="empty-won", title="Без товаров", outcome_status=Tender.OUTCOME_WON)
        card = create_tender_card(self.board, tender)
        self.assertIsNotNone(card.task_id)
        self.assertFalse(card.task.commercial_items.exists())
        edit_task_work(card, self.owner, "add_item", {"name": "Реальный товар"})
        self.assertEqual(card.task.commercial_items.get().display_name, "Реальный товар")

    def test_delete_execution_keeps_origin_and_calculation_rows(self):
        card = create_tender_card(self.board, self.tender)
        task_id = card.task_id
        self.client.post(reverse("workboard_card_delete", args=[card.pk]))
        self.assertFalse(Task.objects.filter(pk=task_id).exists())
        self.assertTrue(Tender.objects.filter(pk=self.tender.pk).exists())
        self.assertTrue(TenderCommercialItem.objects.filter(pk=self.good.pk).exists())
        self.assertTrue(ComponentOperationStep.objects.filter(pk=self.step.pk).exists())


class TenderExecutionMigrationTests(TransactionTestCase):
    def test_legacy_card_is_converted_in_place(self):
        previous = [("tenders", "0068_remove_workboardcard_workboard_card_exactly_one_subject_and_more")]
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        executor.migrate(previous)
        try:
            old = executor.loader.project_state(previous).apps
            user = old.get_model("auth", "User").objects.create(username="legacy-execution")
            tender = old.get_model("tender_selection", "Tender").objects.create(
                purchase_number="legacy-winter", title="Зима в Подмосковье", outcome_status="won",
            )
            old.get_model("tenders", "TenderSourceItem").objects.create(
                tender_id=tender.pk, source_key="legacy:1", original_text="Термос", quantity=25, unit="шт.",
            )
            board = old.get_model("tenders", "WorkBoard").objects.create(created_by_id=user.pk, name="Исполнение")
            column = old.get_model("tenders", "WorkBoardColumn").objects.create(
                board_id=board.pk, name="В работе", kind="standard", position=1,
            )
            card = old.get_model("tenders", "WorkBoardCard").objects.create(
                tender_id=tender.pk, board_id=board.pk, column_id=column.pk, position=7,
            )
            MigrationExecutor(connection).migrate(latest)
            saved = WorkBoardCard.objects.get(pk=card.pk)
            self.assertEqual((saved.tender_id, saved.board_id, saved.column_id, saved.position),
                             (tender.pk, board.pk, column.pk, 7))
            self.assertEqual(saved.created_at, card.created_at)
            self.assertEqual(saved.task.name, tender.title)
            self.assertEqual(saved.task.commercial_items.get().display_name, "Термос")
            self.assertEqual(saved.task.commercial_items.get().quantity, Decimal("25"))
        finally:
            MigrationExecutor(connection).migrate(latest)
