from decimal import Decimal
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from datetime import timedelta
from rest_framework.test import APIClient

from .models import LotteryDraw, LotteryTicket, VendorProfile, VendorLedgerEntry, VendorPayoutRequest
from .tasks import resolve_lottery_draw

User = get_user_model()


class VendorPOSTestCase(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='admin1', email='admin1@test.com', password='Password123!',
            role='admin', is_staff=True, is_superuser=True,
        )
        self.vendor_user = User.objects.create_user(
            username='vendor1', email='vendor1@test.com', password='Password123!',
            first_name='Musa', last_name='Bello', phone='08012345678', role='vendor',
        )
        self.other_vendor_user = User.objects.create_user(
            username='vendor2', email='vendor2@test.com', password='Password123!',
            first_name='Tunde', last_name='Ade', phone='08087654321', role='vendor',
        )
        self.vendor_profile = VendorProfile.objects.create(
            user=self.vendor_user,
            shop_name='Musa Lucky Spot',
            shop_address='14 Broad Street, Lagos',
            phone='08012345678',
            float_balance_ngn=Decimal('10000.00'),
        )
        self.other_vendor_profile = VendorProfile.objects.create(
            user=self.other_vendor_user,
            shop_name='Tunde Kiosk',
            float_balance_ngn=Decimal('5000.00'),
        )
        self.draw = LotteryDraw.objects.create(
            title='Evening 6/49 Draw',
            scheduled_draw_at=timezone.now() + timedelta(hours=4),
            draw_type='manual',
            is_active=True,
            created_by=self.admin,
        )

        self.vendor_client = APIClient()
        self.vendor_client.force_authenticate(user=self.vendor_user)

        self.other_vendor_client = APIClient()
        self.other_vendor_client.force_authenticate(user=self.other_vendor_user)

        self.admin_client = APIClient()
        self.admin_client.force_authenticate(user=self.admin)

        self.public_client = APIClient()

    def test_min_stake_and_insufficient_float(self):
        # Below ₦500 rejected
        res = self.vendor_client.post('/api/vendor/sell-ticket/', {
            'customer_name': 'Chinedu Okafor',
            'picked_numbers': [1, 7, 14, 21, 33, 49],
            'stake_amount': '400',
        }, format='json')
        self.assertEqual(res.status_code, 400)

        # Above available float rejected
        res2 = self.vendor_client.post('/api/vendor/sell-ticket/', {
            'customer_name': 'Chinedu Okafor',
            'picked_numbers': [1, 7, 14, 21, 33, 49],
            'stake_amount': '25000',
        }, format='json')
        self.assertEqual(res2.status_code, 400)

    def test_sell_ticket_debits_float_and_credits_flat_50_commission(self):
        # Sell ₦500 ticket
        res = self.vendor_client.post('/api/vendor/sell-ticket/', {
            'customer_name': 'Chinedu Okafor',
            'customer_phone': '08030001111',
            'draw_id': self.draw.id,
            'picked_numbers': [49, 1, 33, 14, 7, 21],
            'stake_amount': '500',
        }, format='json')
        self.assertEqual(res.status_code, 201)
        ticket_data = res.data['ticket']
        self.assertTrue(ticket_data['ticket_code'].startswith('SHM-'))
        self.assertEqual(ticket_data['customer_name'], 'Chinedu Okafor')
        self.assertEqual(ticket_data['picked_numbers'], [1, 7, 14, 21, 33, 49])
        self.assertEqual(Decimal(ticket_data['stake_amount']), Decimal('500.00'))

        self.vendor_profile.refresh_from_db()
        self.assertEqual(self.vendor_profile.float_balance_ngn, Decimal('9500.00'))
        self.assertEqual(self.vendor_profile.commission_balance_ngn, Decimal('50.00'))

        # Sell ₦2,000 ticket -> still flat ₦50 commission
        res2 = self.vendor_client.post('/api/vendor/sell-ticket/', {
            'customer_name': 'Amina Yusuf',
            'draw_id': self.draw.id,
            'picked_numbers': [2, 8, 15, 22, 34, 48],
            'stake_amount': '2000',
        }, format='json')
        self.assertEqual(res2.status_code, 201)
        self.vendor_profile.refresh_from_db()
        self.assertEqual(self.vendor_profile.float_balance_ngn, Decimal('7500.00'))
        self.assertEqual(self.vendor_profile.commission_balance_ngn, Decimal('100.00'))

        # Public QR verification works
        verify_res = self.public_client.get(f"/api/tickets/verify/{ticket_data['ticket_code']}/")
        self.assertEqual(verify_res.status_code, 200)
        self.assertEqual(verify_res.data['customer_name'], 'Chinedu Okafor')
        self.assertEqual(verify_res.data['vendor_details']['shop_name'], 'Musa Lucky Spot')

    def test_big_win_50000_threshold_and_admin_payout_flow(self):
        # Ticket 1: ₦500 stake, matches 5 numbers -> 100x = ₦50,000 (big win threshold!)
        r1 = self.vendor_client.post('/api/vendor/sell-ticket/', {
            'customer_name': 'Big Winner',
            'customer_phone': '08055551111',
            'draw_id': self.draw.id,
            'picked_numbers': [1, 2, 3, 4, 5, 40],
            'stake_amount': '500',
        }, format='json')
        self.assertEqual(r1.status_code, 201)
        big_code = r1.data['ticket']['ticket_code']

        # Ticket 2: ₦500 stake, matches 3 numbers -> 2x = ₦1,000 (small win < ₦50,000)
        r2 = self.vendor_client.post('/api/vendor/sell-ticket/', {
            'customer_name': 'Small Winner',
            'customer_phone': '08055552222',
            'draw_id': self.draw.id,
            'picked_numbers': [1, 2, 3, 30, 31, 32],
            'stake_amount': '500',
        }, format='json')
        self.assertEqual(r2.status_code, 201)
        small_code = r2.data['ticket']['ticket_code']

        # Resolve draw with winning numbers [1, 2, 3, 4, 5, 6]
        self.draw.winning_numbers = [1, 2, 3, 4, 5, 6]
        self.draw.save()
        resolve_lottery_draw(self.draw.id)

        # Vendor float must NOT be auto-credited on walk-in wins
        self.vendor_profile.refresh_from_db()
        self.assertEqual(self.vendor_profile.float_balance_ngn, Decimal('9000.00'))

        big_ticket = LotteryTicket.objects.get(ticket_code=big_code)
        self.assertTrue(big_ticket.is_winner)
        self.assertEqual(big_ticket.win_amount, Decimal('50000.00'))
        self.assertEqual(big_ticket.payout_status, 'unclaimed')

        # Another vendor cannot claim this ticket
        forbid = self.other_vendor_client.post('/api/vendor/payout-requests/', {
            'ticket_code': big_code,
            'customer_phone': '08055551111',
            'payout_method': 'bank_transfer_to_customer',
            'bank_name': 'GTBank',
            'account_number': '0123456789',
            'account_name': 'Big Winner',
        }, format='json')
        self.assertEqual(forbid.status_code, 403)

        # Big win (>= ₦50,000) MUST reject cash_via_vendor
        reject_cash = self.vendor_client.post('/api/vendor/payout-requests/', {
            'ticket_code': big_code,
            'customer_phone': '08055551111',
            'payout_method': 'cash_via_vendor',
        }, format='json')
        self.assertEqual(reject_cash.status_code, 400)

        # Big win succeeds with direct customer bank details
        ok_big = self.vendor_client.post('/api/vendor/payout-requests/', {
            'ticket_code': big_code,
            'customer_phone': '08055551111',
            'payout_method': 'bank_transfer_to_customer',
            'bank_name': 'GTBank',
            'account_number': '0123456789',
            'account_name': 'Big Winner',
            'customer_id_type': 'NIN',
            'customer_id_number': '12345678901',
        }, format='json')
        self.assertEqual(ok_big.status_code, 201)
        self.assertTrue(ok_big.data['payout_request']['requires_direct_admin_payout'])
        self.assertEqual(ok_big.data['payout_request']['vendor_shop_name_snapshot'], 'Musa Lucky Spot')
        self.assertEqual(ok_big.data['payout_request']['customer_name'], 'Big Winner')

        # Duplicate claim blocked
        dup = self.vendor_client.post('/api/vendor/payout-requests/', {
            'ticket_code': big_code,
            'customer_phone': '08055551111',
            'payout_method': 'bank_transfer_to_customer',
            'bank_name': 'GTBank',
            'account_number': '0123456789',
            'account_name': 'Big Winner',
        }, format='json')
        self.assertEqual(dup.status_code, 400)

        # Small win (< ₦50,000) allows cash_via_vendor and admin can reimburse float
        ok_small = self.vendor_client.post('/api/vendor/payout-requests/', {
            'ticket_code': small_code,
            'customer_phone': '08055552222',
            'payout_method': 'cash_via_vendor',
        }, format='json')
        self.assertEqual(ok_small.status_code, 201)
        small_req_id = ok_small.data['payout_request']['id']

        admin_pay = self.admin_client.post(f'/api/admin/payout-requests/{small_req_id}/process/', {
            'action': 'paid',
            'payment_reference': 'REIMB-001',
            'reimburse_vendor_float': True,
        }, format='json')
        self.assertEqual(admin_pay.status_code, 200)
        self.vendor_profile.refresh_from_db()
        self.assertEqual(self.vendor_profile.float_balance_ngn, Decimal('10000.00'))
