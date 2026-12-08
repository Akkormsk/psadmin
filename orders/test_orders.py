from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from tender_selection.models import Tender
from tenders.business_read import ReadPlanError, execute
from tenders.business_registry import available_resources, available_tools
from tenders.models import Task, TenderEstimate, TenderLine, WorkBoardCard
from tenders.workboards import create_board, create_task_card

from .models import Order, OrderEstimate, OrderLine, OrderPreferences


class OrderWorkflowTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("manager")
        self.admin = get_user_model().objects.create_superuser("admin")
        self.client.force_login(self.owner)

    def payload(self):
        return {
            "name": "Тираж", "request_key": str(uuid4()), "coefficient": "2",
            "vat": "5", "delivery": "10", "extra_expenses": "5",
            "lines": [
                {"name": "Футболка", "quantity": "1", "unit_cost": "100", "sale_unit": "150", "manual": True},
                {"name": "Блокнот", "quantity": "2", "unit_cost": "50", "sale_unit": "", "manual": False},
            ],
        }

    def post(self, data, pk=None):
        url = reverse("orders:create") if pk is None else reverse("orders:save", args=[pk])
        return self.client.post(url, data, content_type="application/json")

    def test_order_saves_prices_expenses_vat_and_keeps_ids_during_reorder(self):
        data = self.payload()
        self.assertEqual(self.post(data).status_code, 200)
        saved = OrderEstimate.objects.get()
        a, b = list(saved.lines.all())
        self.assertEqual((a.sale_unit, b.sale_unit), (Decimal("150"), Decimal("100")))
        self.assertEqual(saved.summary_snapshot["total_cost"], "215.00")
        self.assertEqual(saved.summary_snapshot["profit"], "118.33")
        self.assertEqual(saved.summary_snapshot["vat"], "16.67")

        data["coefficient"] = "3"
        data["vat"] = "0"
        data["lines"][0]["id"] = a.pk
        data["lines"][1]["id"] = b.pk
        data["lines"].reverse()
        data["revision"] = saved.updated_at.isoformat()
        self.assertEqual(self.post(data, saved.pk).status_code, 200)
        self.assertEqual(list(saved.lines.values_list("pk", "sale_unit", "manual_price")),
                         [(b.pk, Decimal("150"), False), (a.pk, Decimal("150"), True)])
        data["lines"][1]["manual"] = False
        saved.refresh_from_db()
        data["revision"] = saved.updated_at.isoformat()
        self.assertEqual(self.post(data, saved.pk).status_code, 200)
        a.refresh_from_db()
        self.assertEqual(a.sale_unit, Decimal("300"))
        self.assertFalse(a.manual_price)
        saved.refresh_from_db()
        self.assertEqual(saved.summary_snapshot["vat"], "0.00")
        # A partial request cannot silently remove a position; explicit exclusion retains its PK.
        data["revision"] = saved.updated_at.isoformat()
        data["lines"].pop()
        self.assertEqual(self.post(data, saved.pk).status_code, 400)
        self.assertEqual(saved.lines.filter(is_active=True).count(), 2)
        data["removed_line_ids"] = [a.pk]
        self.assertEqual(self.post(data, saved.pk).status_code, 200)
        a.refresh_from_db()
        self.assertFalse(a.is_active)
        self.assertEqual(a.sale_unit, Decimal("300"))
        self.assertEqual(saved.lines.get(pk=a.pk).pk, a.pk)
        self.assertEqual(self.post(data, saved.pk).status_code, 400)
        self.assertEqual([row["id"] for row in self.client.get(reverse("orders:detail", args=[saved.pk])).context["initial"]["lines"]], [b.pk])

    def test_polished_order_page_preserves_values_and_comment(self):
        data = self.payload() | {"notes": "Доставка после согласования"}
        self.assertEqual(self.post(data).status_code, 200)
        saved = OrderEstimate.objects.get()
        snapshot = saved.summary_snapshot.copy()
        response = self.client.get(reverse("orders:detail", args=[saved.pk]))
        self.assertContains(response, 'class="order-coefficient-box"')
        self.assertContains(response, 'id="order-apply"')
        self.assertContains(response, 'class="order-bottom"')
        self.assertContains(response, '<main class="container order-page">\n  <h1>Расчёт заказа</h1>', html=False)
        self.assertContains(response, 'class="panel-actions order-actions"')
        self.assertContains(response, 'class="hover-actions order-saved-actions"')
        self.assertContains(response, 'class="table order-table order-products-table"')
        self.assertContains(response, 'Доставка после согласования')
        self.assertEqual(response.context["initial"]["summary"]["expense_total"], "15.00")
        self.assertEqual(response.context["saved_rows"][0]["sale"], "350,00")
        self.assertEqual(response.context["saved_rows"][0]["profit"], "118,33")
        preview = self.client.post(reverse("orders:preview"), data, content_type="application/json")
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json()["summary"]["expense_total"], "15.00")
        # A note-only save leaves the amount and price mode unchanged.
        payload = response.context["initial"] | {"name": saved.name, "notes": "Новый комментарий"}
        self.assertEqual(self.post(payload, saved.pk).status_code, 200)
        saved.refresh_from_db()
        self.assertEqual(saved.notes, "Новый комментарий")
        self.assertEqual(saved.summary_snapshot, snapshot)

    def test_saved_list_is_scoped_to_owner(self):
        self.assertEqual(self.post(self.payload()).status_code, 200)
        own = OrderEstimate.objects.get()
        foreign = OrderEstimate.objects.create(owner=self.admin, name="Чужой заказ для проверки")
        response = self.client.get(reverse("orders:home"))
        self.assertEqual([row["item"].pk for row in response.context["saved_rows"]], [own.pk])
        self.assertNotContains(response, foreign.name)
        self.assertEqual(self.client.get(reverse("orders:detail", args=[foreign.pk])).status_code, 404)
        self.client.force_login(self.admin)
        response = self.client.get(reverse("orders:home"))
        self.assertEqual({row["item"].pk for row in response.context["saved_rows"]}, {own.pk, foreign.pk})

    def test_separate_urls_permissions_and_matching_ids(self):
        tender = Tender.objects.create(purchase_number="1", title="Чужой тендер")
        data = self.payload()
        self.assertEqual(self.post(data).status_code, 200)
        saved = OrderEstimate.objects.get()
        tender_estimate = TenderEstimate.objects.create(
            pk=saved.pk, tender=tender, tender_number="1", owner=self.admin, name="Тендерный расчёт",
        )
        self.assertNotContains(self.client.get("/orders/?kind=all"), tender_estimate.name)
        self.assertContains(self.client.get(reverse("orders:detail", args=[saved.pk])), "Тираж")
        self.assertEqual(self.client.get(f"/tenders/pipeline/{saved.pk}/").status_code, 404)
        for url in [f"/tenders/pipeline/{saved.pk}/save/", f"/tenders/tender/{saved.pk}/save/", f"/tenders/order/{saved.pk}/save/"]:
            self.assertEqual(self.client.post(url, data).status_code, 404)
        copied = self.client.post(reverse("orders:copy", args=[saved.pk]))
        self.assertEqual(copied.status_code, 302)
        order_copy = OrderEstimate.objects.exclude(pk=saved.pk).get()
        self.assertEqual(order_copy.lines.count(), 2)
        self.assertEqual(self.client.post(reverse("orders:delete", args=[order_copy.pk])).status_code, 302)
        self.assertEqual(list(TenderEstimate.objects.values_list("pk", "name")), [(saved.pk, tender_estimate.name)])
        self.client.force_login(self.admin)
        self.assertRedirects(self.client.get(f"/tenders/pipeline/{saved.pk}/"),
                             reverse("tender_selection:detail", args=[tender.pk]), fetch_redirect_response=False)
        foreign = get_user_model().objects.create_user("foreign")
        self.client.force_login(foreign)
        self.assertEqual(self.post(data, saved.pk).status_code, 404)
        self.assertEqual(self.client.get(reverse("orders:detail", args=[saved.pk])).status_code, 404)
        tools = {tool["id"] for tool in available_tools(self.admin)}
        self.assertTrue(tools.isdisjoint({"estimate.save", "estimate.delete", "estimate.duplicate", "estimate.order_status"}))

    def test_assistant_reads_only_current_order_fields(self):
        self.assertEqual(self.post(self.payload()).status_code, 200)
        resources = {item["id"]: item for item in available_resources(self.admin, "orders")}
        item_model = resources["orders.lines"]["entity"]
        self.assertEqual(item_model, "orders.OrderLine")
        result = execute(self.admin, {"entity": item_model, "fields": ["name", "sale_unit"]})
        self.assertEqual({row["name"]: Decimal(row["sale_unit"]) for row in result["records"]},
                         {"Футболка": Decimal("150"), "Блокнот": Decimal("100")})
        with self.assertRaises(ReadPlanError):
            execute(self.admin, {"entity": item_model, "fields": ["nmck_unit"]})
        with self.assertRaises(ReadPlanError):
            execute(self.owner, {"entity": item_model, "fields": ["name"]})

    def test_card_write_checks_tender_and_estimate_together(self):
        tender = Tender.objects.create(purchase_number="tender-a", source=Tender.MANUAL)
        other = Tender.objects.create(purchase_number="tender-b", source=Tender.MANUAL)
        estimate = TenderEstimate.objects.create(
            owner=self.admin, tender=tender, tender_number=tender.purchase_number, name="Тираж",
        )
        line = TenderLine.objects.create(estimate=estimate, name="Ручки", quantity=3, nmck_unit=30)
        url = reverse("tender_selection:save_card_estimate", args=[tender.pk, estimate.pk])
        data = {"name": estimate.name, "tender_number": tender.purchase_number,
                "lines_json": '[{"id": %d, "name": "Ручки", "quantity": "3", "nmck_unit": "30", "material_unit": "10"}]' % line.pk}
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.client.force_login(self.admin)
        wrong_url = reverse("tender_selection:save_card_estimate", args=[other.pk, estimate.pk])
        self.assertEqual(self.client.post(wrong_url, data).status_code, 404)
        self.assertEqual(self.client.post(url, data).status_code, 200)
        line.refresh_from_db()
        self.assertEqual(line.material_unit, Decimal("10"))
        self.assertFalse(Order.objects.exists())

    def test_legacy_money_survives_reads_and_non_financial_save(self):
        saved = OrderEstimate.objects.create(
            owner=self.owner, order=Order.objects.create(name="Старый заказ"), order_number="2025-1", name="Старый заказ",
            legacy_calculation_id=15, reduction_percent=30, russia_delivery=10,
            summary_snapshot={"rrp_total": "70.00", "purchase_total": "30.00", "vat": "3.50", "net_profit": "26.50"},
        )
        line = OrderLine.objects.create(estimate=saved, name="Тираж", quantity=1, nmck_unit=100, material_unit=30)
        self.assertRedirects(self.client.get("/tenders/15/"), f"/orders/{saved.pk}/")
        response = self.client.get(f"/orders/{saved.pk}/")
        data = response.context["initial"]
        self.assertEqual(data["summary"]["profit"], "26.50")
        self.assertEqual(data["lines"][0]["sale_unit"], "70.00")
        data["name"] = "Уточнённое название"
        self.assertEqual(self.post(data, saved.pk).status_code, 200)
        saved.refresh_from_db()
        self.assertTrue(saved.legacy_pricing)
        self.assertEqual(saved.summary_snapshot["vat"], "3.50")
        self.assertEqual(saved.lines.get().pk, line.pk)
        data["vat"] = "0"
        data["revision"] = saved.updated_at.isoformat()
        self.assertEqual(self.post(data, saved.pk).status_code, 200)
        saved.refresh_from_db()
        self.assertFalse(saved.legacy_pricing)
        self.assertEqual(saved.original_calculation["summary"]["vat"], "3.50")
        self.assertEqual(saved.original_calculation["lines"][0]["id"], line.pk)
        self.assertEqual(Decimal(saved.original_calculation["lines"][0]["nmck_unit"]), Decimal("100"))

    def test_order_status_and_dedicated_default_board(self):
        development = create_board(self.owner, "А Разработка")
        task = create_task_card(development, name="Отдельная задача")
        self.assertEqual(self.post(self.payload()).status_code, 200)
        saved = OrderEstimate.objects.get()
        response = self.client.get(reverse("orders:detail", args=[saved.pk]))
        self.assertFalse(response.context["saved_rows"][0]["in_work"])
        self.assertContains(response, "Черновик")
        self.assertContains(response, 'name="to_board"')
        payload = response.context["initial"] | {"name": saved.name, "send_to_board": True}
        self.assertEqual(self.post(payload, saved.pk).status_code, 200)
        card = WorkBoardCard.objects.get(order_id=saved.order_id)
        self.assertEqual(card.board.name, "Заказы в исполнении")
        self.assertEqual(card.board.created_by, self.owner)
        self.assertEqual(card.column.kind, "queue")
        self.assertEqual(OrderPreferences.objects.get(user=self.owner).default_board, card.board)
        self.assertEqual(list(development.cards.values_list("pk", flat=True)), [task.pk])
        response = self.client.get(reverse("orders:detail", args=[saved.pk]))
        self.assertTrue(response.context["saved_rows"][0]["in_work"])
        self.assertContains(response, "В работе")
        self.assertContains(response, reverse("workboard_task_detail", args=[card.pk]))
        self.assertNotContains(response, 'name="to_board"')
        # A second order reuses the same default.
        self.assertEqual(self.post(self.payload() | {"send_to_board": True}).status_code, 200)
        self.assertEqual(card.board.cards.count(), 2)
        # Removing the linked card returns the display status to draft.
        self.client.post(reverse("workboard_card_delete", args=[card.pk]))
        response = self.client.get(reverse("orders:detail", args=[saved.pk]))
        self.assertFalse(next(row for row in response.context["saved_rows"] if row["item"].pk == saved.pk)["in_work"])
        self.assertContains(response, 'name="to_board"')

    def test_default_board_can_be_selected_and_admin_transfer_uses_owner(self):
        board = create_board(self.owner, "Смешанная")
        other = create_board(self.admin, "Чужая доска")
        self.assertEqual(self.client.post(reverse("workboard_order_default", args=[other.pk])).status_code, 403)
        self.assertFalse(OrderPreferences.objects.exists())
        self.assertEqual(self.client.post(reverse("workboard_order_default", args=[board.pk])).status_code, 302)
        self.assertEqual(OrderPreferences.objects.get(user=self.owner).default_board, board)
        self.assertEqual(self.post(self.payload()).status_code, 200)
        saved = OrderEstimate.objects.get()
        self.client.force_login(self.admin)
        response = self.client.get(reverse("orders:detail", args=[saved.pk]))
        payload = response.context["initial"] | {"name": saved.name, "send_to_board": True}
        self.assertEqual(self.post(payload, saved.pk).status_code, 200)
        self.assertEqual(WorkBoardCard.objects.get(order_id=saved.order_id).board, board)
        self.assertFalse(other.cards.exists())

    def test_board_command_is_atomic_and_routes_link_to_order_items(self):
        data = self.payload() | {"send_to_board": True}
        self.assertEqual(self.post(data | {"lines": []}).status_code, 400)
        self.assertFalse(OrderEstimate.objects.exists())
        self.assertFalse(OrderPreferences.objects.exists())
        fallback = create_board(self.owner, "Альтернативная")
        preferred = create_board(self.owner, "Доска заказов")
        create_board(self.admin, "А закрытая")
        OrderPreferences.objects.create(user=self.owner, default_board=preferred)
        self.assertEqual(self.post(data).status_code, 200)
        self.assertEqual(self.post(data).status_code, 200)
        saved = OrderEstimate.objects.get()
        card = WorkBoardCard.objects.get(order=saved.order)
        self.assertEqual((card.board, card.column), (preferred, preferred.columns.first()))
        self.assertFalse(fallback.cards.exists())
        self.assertFalse(Task.objects.exists())
        self.assertFalse(Tender.objects.exists())
        item = saved.lines.first().execution_item
        self.assertEqual(item.work_name, "Футболка")
        self.assertEqual(list(saved.order.commercial_items.order_by("position").values_list("order_line_id", flat=True)),
                         list(saved.lines.values_list("pk", flat=True)))
        self.assertContains(self.client.get(f"/orders/{saved.pk}/"), "На доску")
        self.assertContains(self.client.get(reverse("workboard_task_detail", args=[card.pk])), "Футболка")
        self.client.post(reverse("workboard_task_edit", args=[card.pk]), {
            "action": "add_step", "item_id": item.pk, "name": "Выпустить тираж", "criterion": "Тираж готов",
        })
        criterion = item.route_plans.get().steps.get().checkpoints.get()
        self.client.post(reverse("workboard_task_edit", args=[card.pk]), {
            "action": "toggle_check", "checkpoint_id": criterion.pk, "completed": "1",
        })
        criterion.refresh_from_db()
        self.assertIsNotNone(criterion.completed_at)
        self.assertEqual(self.post(data, saved.pk).status_code, 400)  # old row IDs cannot replace attached goods
        criterion.refresh_from_db()
        self.assertIsNotNone(criterion.completed_at)


class OrderMigrationTests(TransactionTestCase):
    def test_state_move_preserves_tables_ownership_and_amounts(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        old = [("tenders", "0066_tendercommercialitem_position"), ("orders", None)]
        executor.migrate(old)
        try:
            state = executor.loader.project_state([old[0]]).apps
            user = state.get_model("auth", "User").objects.create(username="legacy-order-owner")
            order = state.get_model("tenders", "Order").objects.create(name="Старый заказ", status="won")
            old_estimate = state.get_model("tenders", "OrderEstimate").objects.create(
                owner_id=user.pk, order_id=order.pk, legacy_calculation_id=555, order_number="0055",
                name=order.name, russia_delivery="100.25", summary_snapshot={"net_profit": "134.06"},
            )
            line = state.get_model("tenders", "OrderLine").objects.create(
                estimate_id=old_estimate.pk, name="Тираж", quantity="3", nmck_unit="95.17", sort_order=2,
            )
            item = state.get_model("tenders", "TenderCommercialItem").objects.create(
                order_id=order.pk, source_key="old-item", display_name="Исполнение старого заказа",
            )
            old_type = ContentType.objects.get(app_label="tenders", model="orderestimate")
            executor = MigrationExecutor(connection)
            executor.migrate(latest)
            saved = OrderEstimate.objects.get(pk=old_estimate.pk)
            self.assertEqual((saved.order_id, saved.owner_id, saved.order.status), (order.pk, user.pk, "won"))
            self.assertEqual(saved.russia_delivery, Decimal("100.25"))
            self.assertEqual(saved.summary_snapshot, {"net_profit": "134.06"})
            self.assertEqual((saved.lines.get().pk, saved.lines.get().nmck_unit), (line.pk, Decimal("95.17")))
            self.assertEqual(saved.order.commercial_items.get().pk, item.pk)
            self.assertEqual(ContentType.objects.get(pk=old_type.pk).app_label, "orders")
        finally:
            MigrationExecutor(connection).migrate(latest)
