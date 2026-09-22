"""
Security & money-integrity tests for the Shamaa backend.

Run against a disposable SQLite database — NEVER the production DB:

    python manage.py test api --settings=config.test_settings

The suite is organised around the vulnerabilities fixed in the senior review:
game outcomes/payouts are server-authoritative, wallets can't be minted from the
client, privilege escalation via `role` is blocked, and lottery draws are
admin-only and provably fair.
"""

from decimal import Decimal
from hashlib import sha256
from unittest.mock import patch

from django.contrib.admin.sites import AdminSite
from django.contrib.auth.tokens import default_token_generator
from django.test import RequestFactory, TestCase, override_settings
from django.utils.http import urlsafe_base64_encode
from django.utils.encoding import force_bytes
from rest_framework.test import APIClient

from . import game_engine as ge
from . import crypto_deposits as cd
from . import crypto_service as cs
from .admin import LotteryDrawAdmin
from .models import (
    CryptoDeposit, DepositAddress, GameRound, LotteryDraw,
    LotteryTicket, Transaction, User,
)

STRONG_PW = 'Sh4maa!Xyz42'  # passes the min-length-10 + strength validators


def fund(user, amount):
    """Simulate a verified deposit by crediting the wallet directly (ORM only)."""
    user.wallet.balance_usd = Decimal(str(amount))
    user.wallet.save()


# --------------------------------------------------------------------------- #
# Existing lottery flow coverage (kept)
# --------------------------------------------------------------------------- #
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
        fund(self.user, '50.00')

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

# CONTINUE_TESTS_MARKER


# --------------------------------------------------------------------------- #
# Server-authoritative money integrity
# --------------------------------------------------------------------------- #
class GameMoneyIntegrityTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username='gamer', email='gamer@example.com', password=STRONG_PW, role='user',
        )
        fund(self.user, '100.00')
        self.client.force_authenticate(user=self.user)

    def test_no_client_deposit_endpoint(self):
        """The arbitrary wallet-credit endpoint must be gone (P0 #2)."""
        resp = self.client.post('/api/users/deposit/', {'amount': 999999}, format='json')
        self.assertIn(resp.status_code, (404, 405))
        self.user.wallet.refresh_from_db()
        self.assertEqual(self.user.wallet.balance_usd, Decimal('100.00'))

    def test_dice_conserves_money_and_records_bet(self):
        resp = self.client.post(
            '/api/games/dice/play/',
            {'bet': '10.00', 'target': 50, 'direction': 'over'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.user.wallet.refresh_from_db()
        bet = Decimal('10.00')
        payout = Decimal(resp.data['payout'])
        # Final balance is exactly start - bet + payout, no matter the outcome.
        self.assertEqual(self.user.wallet.balance_usd, Decimal('100.00') - bet + payout)
        if resp.data['won']:
            self.assertEqual(payout, ge.money(bet * Decimal(resp.data['multiplier'])))
        else:
            self.assertEqual(payout, Decimal('0.00'))
        # A game_bet debit was recorded.
        self.assertTrue(Transaction.objects.filter(
            wallet=self.user.wallet, transaction_type='game_bet', amount_usd=-bet).exists())

    def test_cannot_bet_more_than_balance(self):
        resp = self.client.post(
            '/api/games/dice/play/',
            {'bet': '500.00', 'target': 50, 'direction': 'over'}, format='json',
        )
        self.assertEqual(resp.status_code, 400)
        self.user.wallet.refresh_from_db()
        self.assertEqual(self.user.wallet.balance_usd, Decimal('100.00'))

    def test_bet_below_minimum_rejected(self):
        resp = self.client.post(
            '/api/games/dice/play/',
            {'bet': '0.01', 'target': 50, 'direction': 'over'}, format='json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_mines_full_flow_and_cashout_pays(self):
        start = self.client.post(
            '/api/games/mines/start/', {'bet': '10.00', 'mines': 3}, format='json',
        )
        self.assertEqual(start.status_code, 201)
        round_id = start.data['round_id']
        # Secret mine layout must NOT be exposed while the round is active.
        self.assertIsNone(start.data['provably_fair']['server_seed'])
        self.assertNotIn('mines', start.data)

        rnd = GameRound.objects.get(id=round_id)
        mines = set(rnd.server_state['mines'])
        safe_tile = next(t for t in range(ge.MINES_TOTAL_TILES) if t not in mines)

        reveal = self.client.post(
            '/api/games/mines/reveal/', {'round_id': round_id, 'tile': safe_tile}, format='json',
        )
        self.assertEqual(reveal.status_code, 200)
        self.assertFalse(reveal.data['busted'])
        self.assertEqual(reveal.data['gems'], 1)

        cashout = self.client.post(
            '/api/games/mines/cashout/', {'round_id': round_id}, format='json',
        )
        self.assertEqual(cashout.status_code, 200)
        self.user.wallet.refresh_from_db()
        expected = Decimal('100.00') - Decimal('10.00') + Decimal(cashout.data['payout'])
        self.assertEqual(self.user.wallet.balance_usd, expected)
        # Seed revealed on settle and matches the published commitment.
        seed = cashout.data['provably_fair']['server_seed']
        self.assertIsNotNone(seed)
        self.assertEqual(sha256(seed.encode()).hexdigest(), rnd.hashed_server_seed)

    def test_mines_hitting_mine_loses_stake(self):
        start = self.client.post(
            '/api/games/mines/start/', {'bet': '10.00', 'mines': 5}, format='json',
        )
        round_id = start.data['round_id']
        rnd = GameRound.objects.get(id=round_id)
        mine_tile = rnd.server_state['mines'][0]

        reveal = self.client.post(
            '/api/games/mines/reveal/', {'round_id': round_id, 'tile': mine_tile}, format='json',
        )
        self.assertEqual(reveal.status_code, 200)
        self.assertTrue(reveal.data['busted'])
        self.user.wallet.refresh_from_db()
        self.assertEqual(self.user.wallet.balance_usd, Decimal('90.00'))  # lost the $10

    def test_cannot_touch_another_users_round(self):
        start = self.client.post(
            '/api/games/mines/start/', {'bet': '10.00', 'mines': 3}, format='json',
        )
        round_id = start.data['round_id']

        other = User.objects.create_user(
            username='mallory', email='m@example.com', password=STRONG_PW, role='user',
        )
        fund(other, '100.00')
        attacker = APIClient()
        attacker.force_authenticate(user=other)

        resp = attacker.post(
            '/api/games/mines/cashout/', {'round_id': round_id}, format='json',
        )
        self.assertEqual(resp.status_code, 404)

    def test_aviator_bet_hides_crash_point(self):
        resp = self.client.post('/api/games/aviator/bet/', {'bet': '10.00'}, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertNotIn('crash_point', resp.data)
        self.assertIsNone(resp.data['provably_fair']['server_seed'])
        self.user.wallet.refresh_from_db()
        self.assertEqual(self.user.wallet.balance_usd, Decimal('90.00'))

    def test_game_requires_authentication(self):
        anon = APIClient()
        resp = anon.post('/api/games/dice/play/', {'bet': '1', 'target': 50, 'direction': 'over'}, format='json')
        self.assertIn(resp.status_code, (401, 403))


# --------------------------------------------------------------------------- #
# Auth / privilege escalation
# --------------------------------------------------------------------------- #
class AuthPrivilegeTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username='normal', email='normal@example.com', password=STRONG_PW, role='user',
        )
        self.admin = User.objects.create_superuser(
            username='root', email='root@example.com', password=STRONG_PW, role='admin',
        )

    def test_token_obtain_with_username_or_email(self):
        # 1. Login with username
        resp1 = self.client.post('/api/auth/token/', {
            'username': 'normal', 'password': STRONG_PW,
        }, format='json')
        self.assertEqual(resp1.status_code, 200)
        self.assertIn('access', resp1.data)

        # 2. Login with email
        resp2 = self.client.post('/api/auth/token/', {
            'username': 'normal@example.com', 'password': STRONG_PW,
        }, format='json')
        self.assertEqual(resp2.status_code, 200)
        self.assertIn('access', resp2.data)

        # 3. Login with case-insensitive email
        resp3 = self.client.post('/api/auth/token/', {
            'username': 'NORMAL@EXAMPLE.COM', 'password': STRONG_PW,
        }, format='json')
        self.assertEqual(resp3.status_code, 200)
        self.assertIn('access', resp3.data)

    def test_registration_cannot_grant_admin_role(self):
        resp = self.client.post('/api/users/', {
            'username': 'sneaky', 'email': 'sneaky@example.com',
            'password': STRONG_PW, 'role': 'admin',
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(User.objects.get(username='sneaky').role, 'user')

    def test_patch_me_cannot_self_promote(self):
        self.client.force_authenticate(user=self.user)
        resp = self.client.patch('/api/users/me/', {'role': 'admin'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.role, 'user')

    def test_non_admin_cannot_list_users(self):
        self.client.force_authenticate(user=self.user)
        self.assertEqual(self.client.get('/api/users/').status_code, 403)

    def test_non_admin_cannot_read_or_edit_other_user(self):
        self.client.force_authenticate(user=self.user)
        self.assertEqual(self.client.get(f'/api/users/{self.admin.id}/').status_code, 404)
        self.assertEqual(
            self.client.patch(f'/api/users/{self.admin.id}/', {'first_name': 'x'}, format='json').status_code,
            404,
        )
        self.assertEqual(self.client.delete(f'/api/users/{self.admin.id}/').status_code, 404)

    def test_promote_requires_admin(self):
        self.client.force_authenticate(user=self.user)
        self.assertEqual(
            self.client.post(f'/api/users/{self.user.id}/promote/', {'role': 'admin'}, format='json').status_code,
            403,
        )
        self.client.force_authenticate(user=self.admin)
        resp = self.client.post(f'/api/users/{self.user.id}/promote/', {'role': 'admin'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.role, 'admin')
        self.assertTrue(self.user.is_staff)

    def test_password_reset_does_not_change_password_without_token(self):
        resp = self.client.post('/api/users/password_reset/', {'email': self.user.email}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(STRONG_PW))  # unchanged

    def test_password_reset_confirm_requires_valid_token(self):
        uid = urlsafe_base64_encode(force_bytes(self.user.pk))
        bad = self.client.post('/api/users/password-reset-confirm/', {
            'uid': uid, 'token': 'not-a-real-token', 'new_password': 'Br4ndNew!Pw9',
        }, format='json')
        self.assertEqual(bad.status_code, 400)

        token = default_token_generator.make_token(self.user)
        good = self.client.post('/api/users/password-reset-confirm/', {
            'uid': uid, 'token': token, 'new_password': 'Br4ndNew!Pw9',
        }, format='json')
        self.assertEqual(good.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('Br4ndNew!Pw9'))


# --------------------------------------------------------------------------- #
# Lottery authority & provable fairness
# --------------------------------------------------------------------------- #
class LotteryAuthorityTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username='ticketholder', email='t@example.com', password=STRONG_PW, role='user',
        )
        self.admin = User.objects.create_superuser(
            username='drawadmin', email='da@example.com', password=STRONG_PW, role='admin',
        )

    def test_non_admin_cannot_create_or_tamper_draw(self):
        self.client.force_authenticate(user=self.user)
        create = self.client.post('/api/lottery/draws/', {'draw_type': 'auto'}, format='json')
        self.assertEqual(create.status_code, 403)

        draw = LotteryDraw.objects.create(draw_type='auto', is_active=True)
        patch = self.client.patch(
            f'/api/lottery/draws/{draw.id}/',
            {'winning_numbers': [1, 2, 3, 4, 5, 6], 'is_active': False}, format='json',
        )
        self.assertEqual(patch.status_code, 403)
        draw.refresh_from_db()
        self.assertTrue(draw.is_active)
        self.assertIsNone(draw.winning_numbers)

    def test_server_seed_hidden_until_settled(self):
        draw = LotteryDraw.objects.create(draw_type='auto', is_active=True)
        self.assertTrue(draw.server_seed)  # committed on save
        resp = self.client.get(f'/api/lottery/draws/{draw.id}/')
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.data['server_seed'])            # hidden while active
        self.assertTrue(resp.data['hashed_server_seed'])       # commitment public

    def test_admin_resolve_is_provably_fair_and_idempotent(self):
        draw = LotteryDraw.objects.create(draw_type='auto', is_active=True)
        # Anyone can precompute the winning numbers from the committed seed.
        expected = ge.lottery_numbers(draw.server_seed, draw.client_seed or '', draw.nonce)
        # A ticket matching all six numbers should win the $5000 prize.
        LotteryTicket.objects.create(user=self.user, draw=draw, picked_numbers=expected)

        self.client.force_authenticate(user=self.admin)
        first = self.client.post(f'/api/lottery/draws/{draw.id}/resolve/')
        self.assertEqual(first.status_code, 200)

        draw.refresh_from_db()
        self.user.wallet.refresh_from_db()
        self.assertFalse(draw.is_active)
        self.assertEqual(sorted(draw.winning_numbers), sorted(expected))
        self.assertEqual(sha256(draw.server_seed.encode()).hexdigest(), draw.hashed_server_seed)
        self.assertEqual(self.user.wallet.balance_usd, Decimal('5000.00'))

        # Resolving again must NOT pay a second time.
        self.client.post(f'/api/lottery/draws/{draw.id}/resolve/')
        self.user.wallet.refresh_from_db()
        self.assertEqual(self.user.wallet.balance_usd, Decimal('5000.00'))
        self.assertEqual(Transaction.objects.filter(transaction_type='win_payout').count(), 1)

    def test_resolve_requires_admin(self):
        draw = LotteryDraw.objects.create(draw_type='auto', is_active=True)
        self.client.force_authenticate(user=self.user)
        self.assertEqual(self.client.post(f'/api/lottery/draws/{draw.id}/resolve/').status_code, 403)


# --------------------------------------------------------------------------- #
# Engine math (pure unit tests — no DB)
# --------------------------------------------------------------------------- #
class EngineMathTests(TestCase):
    def test_commit_reveal_is_deterministic(self):
        seed, cs = ge.generate_server_seed(), 'abc'
        self.assertEqual(
            ge.play_dice(seed, cs, 0, Decimal('50'), 'over'),
            ge.play_dice(seed, cs, 0, Decimal('50'), 'over'),
        )
        self.assertEqual(len(ge.hash_server_seed(seed)), 64)

    def test_dice_multiplier_applies_house_edge(self):
        # Fair 50/50 would pay 2.0; the house edge must make it strictly less.
        self.assertLess(ge.dice_multiplier(Decimal('50'), 'over'), Decimal('2.0'))

    def test_mines_multiplier_grows_with_gems(self):
        self.assertLess(ge.mines_multiplier(3, 1), ge.mines_multiplier(3, 5))

    def test_aviator_crash_within_bounds(self):
        for i in range(200):
            c = ge.aviator_crash_point(ge.generate_server_seed(), 'x', i)
            self.assertGreaterEqual(c, Decimal('1.00'))
            self.assertLessEqual(c, ge.AVIATOR_MAX_MULTIPLIER)

    def test_lottery_numbers_valid(self):
        nums = ge.lottery_numbers(ge.generate_server_seed(), 'x', 0)
        self.assertEqual(len(nums), 6)
        self.assertEqual(len(set(nums)), 6)
        self.assertTrue(all(1 <= n <= 49 for n in nums))


# --------------------------------------------------------------------------- #
# Crypto deposits (USDT-TRC20) — money-safety & idempotency
# --------------------------------------------------------------------------- #
_B58 = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'


def fake_tron_address(index):
    """Deterministic, unique, base58-valid 34-char 'T...' address for tests."""
    n, digits = index, ''
    if n == 0:
        digits = _B58[0]
    while n > 0:
        digits = _B58[n % 58] + digits
        n //= 58
    return 'T' + digits.rjust(33, _B58[0])


USDT_CONTRACT = 'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t'


def transfer(to_addr, units, tx_hash='tx_abc', from_addr='TFromxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'):
    """A normalized transfer dict, as the scanner would hand to the service."""
    return {
        'tx_hash': tx_hash,
        'to_address': to_addr,
        'from_address': from_addr,
        'amount_base_units': units,
        'decimals': 6,
        'block_timestamp': 1_700_000_000_000,
    }


class CryptoAmountMathTests(TestCase):
    """Pure conversion — the core money math must truncate, never round up."""

    def test_base_units_to_usd_truncates(self):
        self.assertEqual(cd.base_units_to_usd(1_000_000), Decimal('1.00'))
        self.assertEqual(cd.base_units_to_usd(1_500_000), Decimal('1.50'))
        self.assertEqual(cd.base_units_to_usd(999_999), Decimal('0.99'))   # never 1.00
        self.assertEqual(cd.base_units_to_usd(1), Decimal('0.00'))          # dust
        self.assertEqual(cd.base_units_to_usd(123_456_789), Decimal('123.45'))

    def test_base_units_rejects_negative(self):
        with self.assertRaises(ValueError):
            cd.base_units_to_usd(-1)

    def test_is_valid_tron_address(self):
        self.assertTrue(cd.is_valid_tron_address(fake_tron_address(0)))
        self.assertTrue(cd.is_valid_tron_address(USDT_CONTRACT))
        self.assertFalse(cd.is_valid_tron_address('0x1234'))          # eth-style
        self.assertFalse(cd.is_valid_tron_address('T' + 'x' * 10))    # too short
        self.assertFalse(cd.is_valid_tron_address('Z' + 'x' * 33))    # wrong prefix


class TronGridNormalizeTests(TestCase):
    """Only genuine inbound USDT transfers should survive normalization."""

    def _raw(self, **over):
        base = {
            'transaction_id': 'txhash1',
            'to': fake_tron_address(5),
            'from': fake_tron_address(999),
            'value': '2500000',
            'type': 'Transfer',
            'token_info': {'address': USDT_CONTRACT, 'decimals': 6, 'symbol': 'USDT'},
            'block_timestamp': 1_700_000_000_000,
        }
        base.update(over)
        return base

    def test_accepts_valid_usdt_transfer(self):
        norm = cd.normalize_trc20_transfer(self._raw(), USDT_CONTRACT)
        self.assertIsNotNone(norm)
        self.assertEqual(norm['amount_base_units'], 2_500_000)
        self.assertEqual(norm['tx_hash'], 'txhash1')

    def test_rejects_wrong_contract(self):
        raw = self._raw(token_info={'address': fake_tron_address(1), 'decimals': 6})
        self.assertIsNone(cd.normalize_trc20_transfer(raw, USDT_CONTRACT))

    def test_rejects_zero_and_nonnumeric_value(self):
        self.assertIsNone(cd.normalize_trc20_transfer(self._raw(value='0'), USDT_CONTRACT))
        self.assertIsNone(cd.normalize_trc20_transfer(self._raw(value='abc'), USDT_CONTRACT))

    def test_rejects_non_transfer_type(self):
        self.assertIsNone(cd.normalize_trc20_transfer(self._raw(type='Approval'), USDT_CONTRACT))


@override_settings(CRYPTO_MIN_DEPOSIT_USD='1.00')
class CryptoCreditTests(TestCase):
    """The heart of the feature: credit exactly once, the real amount, safely."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='c@example.com', email='c@example.com',
            password=STRONG_PW, role='user',
        )
        self.addr = DepositAddress.objects.create(
            user=self.user, address=fake_tron_address(0), derivation_index=0,
        )

    def test_credits_actual_amount_once(self):
        norm = transfer(self.addr.address, 2_500_000, tx_hash='txA')
        deposit, credited = cs.record_and_credit_deposit(norm, self.addr)

        self.assertTrue(credited)
        self.assertEqual(deposit.status, CryptoDeposit.STATUS_CREDITED)
        self.user.wallet.refresh_from_db()
        self.assertEqual(self.user.wallet.balance_usd, Decimal('2.50'))
        self.assertEqual(
            Transaction.objects.filter(wallet__user=self.user, transaction_type='deposit').count(),
            1,
        )

    def test_rescanning_same_tx_never_double_credits(self):
        norm = transfer(self.addr.address, 2_500_000, tx_hash='txA')
        cs.record_and_credit_deposit(norm, self.addr)
        # Simulate the scanner seeing the same confirmed tx on the next poll.
        deposit, credited = cs.record_and_credit_deposit(norm, self.addr)

        self.assertFalse(credited)
        self.user.wallet.refresh_from_db()
        self.assertEqual(self.user.wallet.balance_usd, Decimal('2.50'))  # unchanged
        self.assertEqual(CryptoDeposit.objects.filter(tx_hash='txA').count(), 1)
        self.assertEqual(
            Transaction.objects.filter(wallet__user=self.user, transaction_type='deposit').count(),
            1,
        )

    def test_sub_minimum_deposit_is_rejected_not_credited(self):
        norm = transfer(self.addr.address, 500_000, tx_hash='txDust')  # $0.50 < $1.00
        deposit, credited = cs.record_and_credit_deposit(norm, self.addr)

        self.assertFalse(credited)
        self.assertEqual(deposit.status, CryptoDeposit.STATUS_FAILED)
        self.user.wallet.refresh_from_db()
        self.assertEqual(self.user.wallet.balance_usd, Decimal('0.00'))

    def test_transfer_to_mismatched_address_is_not_credited(self):
        # A transfer whose to_address isn't this deposit address must never pay.
        norm = transfer(fake_tron_address(777), 5_000_000, tx_hash='txWrong')
        deposit, credited = cs.record_and_credit_deposit(norm, self.addr)

        self.assertFalse(credited)
        self.assertEqual(deposit.status, CryptoDeposit.STATUS_FAILED)
        self.user.wallet.refresh_from_db()
        self.assertEqual(self.user.wallet.balance_usd, Decimal('0.00'))

    def test_two_distinct_txs_both_credit(self):
        cs.record_and_credit_deposit(transfer(self.addr.address, 1_000_000, tx_hash='t1'), self.addr)
        cs.record_and_credit_deposit(transfer(self.addr.address, 3_000_000, tx_hash='t2'), self.addr)
        self.user.wallet.refresh_from_db()
        self.assertEqual(self.user.wallet.balance_usd, Decimal('4.00'))


class CryptoAddressAssignmentTests(TestCase):
    """Address derivation is watch-only and indices are monotonic & unique."""

    def setUp(self):
        self.u1 = User.objects.create_user(username='a@e.com', email='a@e.com', password=STRONG_PW)
        self.u2 = User.objects.create_user(username='b@e.com', email='b@e.com', password=STRONG_PW)

    @patch('api.crypto_deposits.derive_tron_address', side_effect=fake_tron_address)
    @patch('api.crypto_deposits.is_crypto_configured', return_value=True)
    def test_assigns_monotonic_unique_indices(self, _cfg, _derive):
        a1 = cs.assign_deposit_address(self.u1)
        a2 = cs.assign_deposit_address(self.u2)
        self.assertEqual(a1.derivation_index, 0)
        self.assertEqual(a2.derivation_index, 1)
        self.assertNotEqual(a1.address, a2.address)

    @patch('api.crypto_deposits.derive_tron_address', side_effect=fake_tron_address)
    @patch('api.crypto_deposits.is_crypto_configured', return_value=True)
    def test_same_user_keeps_one_address(self, _cfg, _derive):
        a1 = cs.assign_deposit_address(self.u1)
        a1_again = cs.assign_deposit_address(self.u1)
        self.assertEqual(a1.pk, a1_again.pk)
        self.assertEqual(DepositAddress.objects.filter(user=self.u1).count(), 1)

    @patch('api.crypto_deposits.is_crypto_configured', return_value=False)
    def test_raises_when_not_configured(self, _cfg):
        with self.assertRaises(cd.CryptoConfigError):
            cs.assign_deposit_address(self.u1)


class CryptoScannerTests(TestCase):
    """The sweep credits confirmed transfers and is safe when unconfigured."""

    def setUp(self):
        self.user = User.objects.create_user(username='s@e.com', email='s@e.com', password=STRONG_PW)
        self.addr = DepositAddress.objects.create(
            user=self.user, address=fake_tron_address(3), derivation_index=3,
        )

    def test_scan_all_skips_when_unconfigured(self):
        # No xpub / no bip_utils in the sandbox → feature is off, no crash.
        result = cs.scan_all()
        self.assertEqual(result['status'], 'skipped')

    @patch('api.crypto_deposits.is_crypto_configured', return_value=True)
    def test_scan_all_credits_confirmed_transfers(self, _cfg):
        with patch(
            'api.crypto_deposits.fetch_incoming_usdt_transfers',
            return_value=[transfer(self.addr.address, 7_000_000, tx_hash='scanTx')],
        ):
            result = cs.scan_all()

        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['credited'], 1)
        self.user.wallet.refresh_from_db()
        self.assertEqual(self.user.wallet.balance_usd, Decimal('7.00'))

    @patch('api.crypto_deposits.is_crypto_configured', return_value=True)
    def test_scan_all_survives_one_bad_address(self, _cfg):
        DepositAddress.objects.create(
            user=User.objects.create_user(username='s2@e.com', email='s2@e.com', password=STRONG_PW),
            address=fake_tron_address(4), derivation_index=4,
        )

        def flaky(address, **kwargs):
            if address == self.addr.address:
                raise cd.TronGridError('boom')
            return [transfer(address, 2_000_000, tx_hash='okTx')]

        with patch('api.crypto_deposits.fetch_incoming_usdt_transfers', side_effect=flaky):
            result = cs.scan_all()

        self.assertEqual(result['errors'], 1)
        self.assertEqual(result['credited'], 1)  # the healthy address still paid


class CryptoDepositAPITests(TestCase):
    """The endpoints never move money and degrade cleanly when unconfigured."""

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(username='api@e.com', email='api@e.com', password=STRONG_PW)
        self.other = User.objects.create_user(username='other@e.com', email='other@e.com', password=STRONG_PW)

    def test_requires_auth(self):
        self.assertIn(
            self.client.get('/api/wallet/crypto/deposit-address/').status_code,
            (401, 403),
        )

    @patch('api.crypto_deposits.is_crypto_configured', return_value=False)
    def test_returns_503_when_unconfigured(self, _cfg):
        self.client.force_authenticate(self.user)
        self.assertEqual(
            self.client.get('/api/wallet/crypto/deposit-address/').status_code, 503,
        )

    @patch('api.crypto_deposits.derive_tron_address', side_effect=fake_tron_address)
    @patch('api.crypto_deposits.is_crypto_configured', return_value=True)
    def test_returns_address_when_configured(self, _cfg, _derive):
        self.client.force_authenticate(self.user)
        res = self.client.get('/api/wallet/crypto/deposit-address/')
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data['address'].startswith('T'))
        self.assertEqual(res.data['asset'], 'USDT-TRC20')
        self.assertIn('min_deposit_usd', res.data)

    def test_deposits_list_is_scoped_to_user(self):
        mine = DepositAddress.objects.create(user=self.user, address=fake_tron_address(10), derivation_index=10)
        theirs = DepositAddress.objects.create(user=self.other, address=fake_tron_address(11), derivation_index=11)
        CryptoDeposit.objects.create(user=self.user, deposit_address=mine, tx_hash='mine1', to_address=mine.address, amount_usd=Decimal('5'), status='credited')
        CryptoDeposit.objects.create(user=self.other, deposit_address=theirs, tx_hash='their1', to_address=theirs.address, amount_usd=Decimal('9'), status='credited')

        self.client.force_authenticate(self.user)
        res = self.client.get('/api/wallet/crypto/deposits/')
        self.assertEqual(res.status_code, 200)
        hashes = {d['tx_hash'] for d in res.data}
        self.assertEqual(hashes, {'mine1'})  # never sees the other user's deposit
