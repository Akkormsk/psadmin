from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from orders.models import OrderPreferences
from .workboards import create_board, create_task_card, visible_boards


class PersonalBoardTests(TestCase):
    def test_default_is_personal_and_can_be_changed(self):
        user = get_user_model().objects.create_user("personal")
        other = get_user_model().objects.create_user("other")
        foreign = create_board(other, "Чужая доска")
        alternative = create_board(user, "Альтернативная")
        self.client.force_login(user)
        url = reverse("workboard_list")
        page = self.client.get(url)
        board = page.context["selected_board"]
        self.assertEqual(board.name, "Заказы в исполнении")
        self.assertEqual(board.created_by, user)
        self.assertEqual(OrderPreferences.objects.get(user=user).default_board, board)
        self.assertNotContains(page, foreign.name)
        self.assertEqual(self.client.post(reverse("workboard_order_default", args=[alternative.pk])).status_code, 302)
        self.assertEqual(self.client.get(url).context["selected_board"], alternative)
        self.assertEqual(self.client.get(url + "?board=" + str(board.pk)).context["selected_board"], board)

    def test_admin_cannot_view_or_mutate_other_users_boards(self):
        owner = get_user_model().objects.create_user("owner")
        admin = get_user_model().objects.create_superuser("admin", "a@example.test", "password")
        board = create_board(owner, "Закрытая доска")
        card = create_task_card(board, name="Закрытая задача")
        self.client.force_login(admin)
        self.assertFalse(visible_boards(admin).filter(pk=board.pk).exists())
        self.assertEqual(self.client.get(reverse("workboard_list") + "?board=" + str(board.pk)).status_code, 404)
        self.assertEqual(self.client.get(reverse("workboard_task_detail", args=[card.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse("workboard_order_default", args=[board.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse("workboard_card_delete", args=[card.pk])).status_code, 403)
        self.assertTrue(board.cards.filter(pk=card.pk).exists())

    def test_delete_empty_board_and_replace_default(self):
        user = get_user_model().objects.create_user("delete-owner")
        self.client.force_login(user)
        page = self.client.get(reverse("workboard_list"))
        board = page.context["selected_board"]
        other = create_board(user, "Другая")
        self.assertContains(page, "Удалить доску")
        url = reverse("workboard_delete", args=[board.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertFalse(visible_boards(user).filter(pk=board.pk).exists())
        self.assertEqual(OrderPreferences.objects.get(user=user).default_board, other)
        self.assertEqual(self.client.get(reverse("workboard_list")).context["selected_board"], other)

    def test_delete_does_not_remove_cards_last_board_or_foreign_board(self):
        user = get_user_model().objects.create_user("delete-guard")
        other_user = get_user_model().objects.create_superuser("delete-admin", password="x")
        self.client.force_login(user)
        first = self.client.get(reverse("workboard_list")).context["selected_board"]
        self.client.post(reverse("workboard_delete", args=[first.pk]))
        self.assertTrue(visible_boards(user).filter(pk=first.pk).exists())
        board = create_board(user, "Не пустая")
        card = create_task_card(board, name="Сохранить")
        self.client.post(reverse("workboard_delete", args=[board.pk]))
        self.assertTrue(board.cards.filter(pk=card.pk).exists())
        self.client.force_login(other_user)
        self.assertEqual(self.client.post(reverse("workboard_delete", args=[first.pk])).status_code, 403)
        self.assertTrue(visible_boards(user).filter(pk=first.pk).exists())

    def test_transfer_preserves_card_task_and_progress_and_allows_empty_board_deletion(self):
        from .models import WorkBoardCard, TenderCommercialItem
        from .workboards import edit_task_work, task_progress

        user = get_user_model().objects.create_user("transfer-owner")
        self.client.force_login(user)
        source = self.client.get(reverse("workboard_list")).context["selected_board"]
        destination = create_board(user, "Производство")
        card = create_task_card(source, name="Не потерять", description="Описание")
        edit_task_work(card, user, "add_item", {"name": "Подзадача"})
        item = TenderCommercialItem.objects.get(task=card.task)
        edit_task_work(card, user, "add_step", {"item_id": item.pk, "name": "Этап", "criterion": "Готово"})
        before = task_progress(card.task)
        page = self.client.get(reverse("workboard_list"))
        self.assertContains(page, "Перенести на доску")
        self.assertContains(page, "Действия карточки")
        self.assertContains(page, 'class="wb-file-field wb-transfer-field"')
        self.assertContains(page, 'aria-labelledby="wb-transfer-board-label" tabindex="-1"')
        self.assertNotContains(page, '<label class="wb-file-field">Доска<select')
        url = reverse("workboard_card_transfer", args=[card.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url, {"board_id": destination.pk}).status_code, 302)
        card.refresh_from_db()
        self.assertEqual(card.board, destination)
        self.assertEqual(card.column.kind, "queue")
        self.assertEqual(card.task.description, "Описание")
        self.assertEqual(task_progress(card.task)["total"], before["total"])
        self.assertTrue(TenderCommercialItem.objects.filter(pk=item.pk, task=card.task).exists())
        self.assertEqual(WorkBoardCard.objects.filter(task=card.task).count(), 1)
        self.client.post(reverse("workboard_delete", args=[source.pk]))
        self.assertFalse(visible_boards(user).filter(pk=source.pk).exists())
        self.assertTrue(destination.cards.filter(pk=card.pk).exists())

    def test_transfer_rejects_foreign_destination_and_source_even_for_admin(self):
        user = get_user_model().objects.create_user("transfer-user")
        admin = get_user_model().objects.create_superuser("transfer-admin", password="x")
        source = create_board(user, "Моя")
        foreign = create_board(admin, "Чужая")
        card = create_task_card(source, name="Закрытая")
        url = reverse("workboard_card_transfer", args=[card.pk])
        self.client.force_login(user)
        self.assertEqual(self.client.post(url, {"board_id": foreign.pk}).status_code, 403)
        self.client.force_login(admin)
        self.assertEqual(self.client.post(url, {"board_id": foreign.pk}).status_code, 403)
        card.refresh_from_db()
        self.assertEqual(card.board, source)

    def test_transfer_preserves_order_and_tender_references(self):
        from orders.models import Order
        from tender_selection.models import Tender
        from .models import WorkBoardCard
        from .workboards import create_tender_card

        user = get_user_model().objects.create_superuser("transfer-business", password="x")
        self.client.force_login(user)
        source = create_board(user, "Начальная")
        destination = create_board(user, "Конечная")
        order = Order.objects.create(name="Заказ")
        order_card = WorkBoardCard.objects.create(board=source, column=source.columns.get(kind="queue"), order=order)
        tender = Tender.objects.create(purchase_number="999", title="Тендер", outcome_status=Tender.OUTCOME_WON)
        tender_card = create_tender_card(source, tender)
        for card in (order_card, tender_card):
            self.client.post(reverse("workboard_card_transfer", args=[card.pk]), {"board_id": destination.pk})
            card.refresh_from_db()
            self.assertEqual(card.board, destination)
            self.assertEqual(card.column.kind, "queue")
        self.assertEqual(order_card.order_id, order.pk)
        self.assertEqual(tender_card.tender_id, tender.pk)
        self.assertFalse(source.cards.exists())
