from decimal import Decimal

from django.contrib.admin.sites import AdminSite
from django.test import RequestFactory, TestCase
from rest_framework.test import APIClient

from .admin import LotteryDrawAdmin
from .models import LotteryDraw, LotteryTicket, Transaction, User


class LotteryFlowTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.factory = RequestFactory()
        self.user = User.objects.create_user(
            username='player@example.com',
            email='player@example.com',
            password='StrongPass123!',
            role='user',
        )
        self.user.wallet.balance_usd = Decimal('50.00')
        self.user.wallet.save()

    def test_ticket_purchase_requires_exactly_six_numbers(self):
        draw = LotteryDraw.objects.create(draw_type='manual', is_active=True)
        self.client.force_authenticate(user=self.user)

        response = self.client.post(
            '/api/lottery/tickets/',
            {'draw': draw.id, 'picked_numbers': [1, 2, 3, 4]},
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('picked_numbers', response.data)
        self.assertEqual(LotteryTicket.objects.count(), 0)

    def test_ticket_list_includes_draw_aliases_used_by_clients(self):
        draw = LotteryDraw.objects.create(
            draw_type='manual',
            is_active=False,
            winning_numbers=[1, 2, 3, 4, 5, 6],
        )
        LotteryTicket.objects.create(
            user=self.user,
            draw=draw,
            picked_numbers=[1, 2, 3, 7, 8, 9],
            matched_count=3,
        )
        self.client.force_authenticate(user=self.user)

        response = self.client.get('/api/lottery/tickets/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data[0]['draw_details']['id'], draw.id)
        self.assertEqual(response.data[0]['lottery_draws']['id'], draw.id)
        self.assertEqual(response.data[0]['profiles']['id'], self.user.id)

    def test_django_admin_save_resolves_draw_and_pays_winners(self):
        admin_user = User.objects.create_superuser(
            username='admin@example.com',
            email='admin@example.com',
            password='AdminPass123!',
            role='admin',
        )
        draw = LotteryDraw.objects.create(
            draw_type='manual',
            is_active=True,
            winning_numbers=[1, 2, 3, 4, 5, 6],
        )
        ticket = LotteryTicket.objects.create(
            user=self.user,
            draw=draw,
            picked_numbers=[1, 2, 3, 4, 5, 6],
        )

        admin_view = LotteryDrawAdmin(LotteryDraw, AdminSite())
        request = self.factory.post(f'/admin/api/lotterydraw/{draw.id}/change/')
        request.user = admin_user

        admin_view.save_model(request, draw, form=None, change=True)

        draw.refresh_from_db()
        ticket.refresh_from_db()
        self.user.wallet.refresh_from_db()

        self.assertFalse(draw.is_active)
        self.assertIsNotNone(draw.drawn_at)
        self.assertTrue(ticket.is_winner)
        self.assertEqual(ticket.matched_count, 6)
        self.assertEqual(self.user.wallet.balance_usd, Decimal('5050.00'))
        self.assertEqual(Transaction.objects.filter(transaction_type='win_payout').count(), 1)
