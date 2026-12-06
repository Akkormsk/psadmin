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
