"""
Server-authoritative casino endpoints.

Every outcome (dice roll, wheel slot, mine layout, crash point) is decided here
on the server via :mod:`api.game_engine`, and every balance change happens inside
a single ``transaction.atomic()`` block while the player's wallet row is locked
with ``select_for_update``. The browser only ever sends the player's *action*
(place a bet, reveal a tile, cash out) and renders the verified response.

This module replaces the old model where the frontend generated results with
``Math.random()`` and POSTed a self-chosen payout to ``/users/deposit``.
"""

from __future__ import annotations

import time
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from . import game_engine as ge
from .models import GameRound, Transaction, Wallet


class GameRateThrottle(UserRateThrottle):
    """Rate limit for money-moving game actions (rate configured in settings)."""
    scope = 'games'


# --------------------------------------------------------------------------- #
# Input parsing helpers
# --------------------------------------------------------------------------- #
def _client_seed(request) -> str:
    """Accept a player-supplied client seed, or mint one. Bounded to 64 chars."""
    raw = request.data.get('client_seed')
    if raw is None:
        return ge.generate_client_seed()
    seed = str(raw).strip()[:64]
    return seed or ge.generate_client_seed()


def _parse_bet(request) -> Decimal:
    """Parse and validate the bet amount against server-side limits."""
    try:
        bet = ge.money(Decimal(str(request.data.get('bet'))))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError({'bet': 'A valid bet amount is required.'})
    if bet < ge.MIN_BET:
        raise ValidationError({'bet': f'Minimum bet is ${ge.MIN_BET}.'})
    if bet > ge.MAX_BET:
        raise ValidationError({'bet': f'Maximum bet is ${ge.MAX_BET}.'})
    return bet


def _parse_int(request, key, minimum, maximum):
    try:
        value = int(request.data.get(key))
    except (TypeError, ValueError):
        raise ValidationError({key: f'{key} must be an integer.'})
    if value < minimum or value > maximum:
        raise ValidationError({key: f'{key} must be between {minimum} and {maximum}.'})
    return value


def _next_nonce(user) -> int:
    """
    Monotonic per-user nonce. Called while the player's wallet row is locked,
    so concurrent bets from the same user are serialized and cannot collide.
    """
    return GameRound.objects.filter(user=user).count()


def _cap_payout(amount: Decimal) -> Decimal:
    return min(amount, ge.MAX_PAYOUT)


def _pf_payload(round_obj: GameRound) -> dict:
    """Provably-fair proof block. The server_seed is revealed only once settled."""
    return {
        'round_id': round_obj.id,
        'hashed_server_seed': round_obj.hashed_server_seed,
        'client_seed': round_obj.client_seed,
        'nonce': round_obj.nonce,
        'server_seed': round_obj.server_seed if round_obj.status != 'active' else None,
    }


# --------------------------------------------------------------------------- #
# Wallet helpers (must be called inside transaction.atomic())
# --------------------------------------------------------------------------- #
def _lock_wallet(user) -> Wallet:
    return Wallet.objects.select_for_update().get(user=user)


def _debit_bet(wallet: Wallet, bet: Decimal, game_type: str) -> None:
    if wallet.balance_usd < bet:
        raise ValidationError({'detail': 'Insufficient wallet balance.'})
    wallet.balance_usd -= bet
    wallet.save(update_fields=['balance_usd', 'updated_at'])
    Transaction.objects.create(
        wallet=wallet,
        amount_usd=-bet,
        transaction_type='game_bet',
        reference=f'{game_type} bet',
    )


def _credit_payout(wallet: Wallet, payout: Decimal, game_type: str) -> None:
    if payout <= 0:
        return
    wallet.balance_usd += payout
    wallet.save(update_fields=['balance_usd', 'updated_at'])
    Transaction.objects.create(
        wallet=wallet,
        amount_usd=payout,
        transaction_type='win_payout',
        reference=f'{game_type} payout',
    )


def _get_active_round(user, round_id, game_type) -> GameRound:
    """Lock and return the caller's own active round of the given game type."""
    try:
        round_obj = GameRound.objects.select_for_update().get(
            id=round_id, user=user, game_type=game_type,
        )
    except (GameRound.DoesNotExist, ValueError, TypeError):
        raise NotFound('Game round not found.')
    if round_obj.status != 'active':
        raise ValidationError({'detail': 'This round is already settled.'})
    return round_obj


# --------------------------------------------------------------------------- #
# DICE  (stateless, one-shot)
# --------------------------------------------------------------------------- #
@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([GameRateThrottle])
def dice_play(request):
    bet = _parse_bet(request)
    target = _parse_int(request, 'target', int(ge.DICE_MIN_TARGET), int(ge.DICE_MAX_TARGET))
    direction = str(request.data.get('direction', 'over')).lower()
    if direction not in ('over', 'under'):
        raise ValidationError({'direction': "direction must be 'over' or 'under'."})

    client_seed = _client_seed(request)
    server_seed = ge.generate_server_seed()

    with transaction.atomic():
        wallet = _lock_wallet(request.user)
        _debit_bet(wallet, bet, 'dice')
        nonce = _next_nonce(request.user)

        roll, won, multiplier = ge.play_dice(
            server_seed, client_seed, nonce, Decimal(target), direction,
        )
        payout = _cap_payout(ge.money(bet * multiplier)) if won else Decimal('0.00')
        _credit_payout(wallet, payout, 'dice')

        round_obj = GameRound.objects.create(
            user=request.user, game_type='dice',
            status='won' if won else 'lost',
            bet_amount=bet, multiplier=multiplier, payout=payout,
            server_seed=server_seed, hashed_server_seed=ge.hash_server_seed(server_seed),
            client_seed=client_seed, nonce=nonce,
            public_state={'roll': str(roll), 'target': target, 'direction': direction},
            settled_at=timezone.now(),
        )

    return Response({
        'won': won,
        'roll': str(roll),
        'target': target,
        'direction': direction,
        'multiplier': str(multiplier),
        'payout': str(payout),
        'balance_usd': str(wallet.balance_usd),
        'provably_fair': _pf_payload(round_obj),
    })


# --------------------------------------------------------------------------- #
# FORTUNE WHEEL  (stateless, one-shot)
# --------------------------------------------------------------------------- #
@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([GameRateThrottle])
def wheel_play(request):
    bet = _parse_bet(request)
    client_seed = _client_seed(request)
    server_seed = ge.generate_server_seed()

    with transaction.atomic():
        wallet = _lock_wallet(request.user)
        _debit_bet(wallet, bet, 'wheel')
        nonce = _next_nonce(request.user)

        index, multiplier = ge.play_wheel(server_seed, client_seed, nonce)
        won = multiplier > 0
        payout = _cap_payout(ge.money(bet * multiplier)) if won else Decimal('0.00')
        _credit_payout(wallet, payout, 'wheel')

        round_obj = GameRound.objects.create(
            user=request.user, game_type='wheel',
            status='won' if won else 'lost',
            bet_amount=bet, multiplier=multiplier, payout=payout,
            server_seed=server_seed, hashed_server_seed=ge.hash_server_seed(server_seed),
            client_seed=client_seed, nonce=nonce,
            public_state={'slot_index': index, 'slots': [str(s) for s in ge.WHEEL_SLOTS]},
            settled_at=timezone.now(),
        )

    return Response({
        'won': won,
        'slot_index': index,
        'slots': [str(s) for s in ge.WHEEL_SLOTS],
        'multiplier': str(multiplier),
        'payout': str(payout),
        'balance_usd': str(wallet.balance_usd),
        'provably_fair': _pf_payload(round_obj),
    })


# --------------------------------------------------------------------------- #
# MINES  (stateful: start -> reveal* -> cashout)
# --------------------------------------------------------------------------- #
@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([GameRateThrottle])
def mines_start(request):
    bet = _parse_bet(request)
    mines = _parse_int(request, 'mines', ge.MINES_MIN, ge.MINES_MAX)
    client_seed = _client_seed(request)
    server_seed = ge.generate_server_seed()

    with transaction.atomic():
        wallet = _lock_wallet(request.user)
        _debit_bet(wallet, bet, 'mines')
        nonce = _next_nonce(request.user)

        # Mine positions are computed now but kept in server_state (never sent).
        positions = ge.mines_positions(server_seed, client_seed, nonce, mines)

        round_obj = GameRound.objects.create(
            user=request.user, game_type='mines', status='active',
            bet_amount=bet, multiplier=Decimal('1.00'), payout=Decimal('0.00'),
            server_seed=server_seed, hashed_server_seed=ge.hash_server_seed(server_seed),
            client_seed=client_seed, nonce=nonce,
            server_state={'mines': positions},
            public_state={'mines_count': mines, 'revealed': [], 'gems': 0},
        )

    return Response({
        'round_id': round_obj.id,
        'mines_count': mines,
        'total_tiles': ge.MINES_TOTAL_TILES,
        'gems': 0,
        'current_multiplier': '1.00',
        'next_multiplier': str(ge.mines_multiplier(mines, 1)),
        'balance_usd': str(wallet.balance_usd),
        'provably_fair': _pf_payload(round_obj),
    }, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([GameRateThrottle])
def mines_reveal(request):
    tile = _parse_int(request, 'tile', 0, ge.MINES_TOTAL_TILES - 1)

    with transaction.atomic():
        round_obj = _get_active_round(request.user, request.data.get('round_id'), 'mines')
        state = round_obj.public_state
        revealed = list(state.get('revealed', []))
        if tile in revealed:
            raise ValidationError({'tile': 'Tile already revealed.'})

        mines = int(state.get('mines_count', 0))
        positions = set(round_obj.server_state.get('mines', []))

        if tile in positions:
            # Hit a mine: the bet is already gone, settle as a loss and reveal.
            round_obj.status = 'lost'
            round_obj.multiplier = Decimal('0.00')
            round_obj.payout = Decimal('0.00')
            round_obj.settled_at = timezone.now()
            state['revealed'] = revealed + [tile]
            state['hit'] = tile
            round_obj.public_state = state
            round_obj.save(update_fields=['status', 'multiplier', 'payout', 'settled_at', 'public_state'])
            return Response({
                'busted': True,
                'tile': tile,
                'mine_positions': sorted(positions),
                'payout': '0.00',
                'provably_fair': _pf_payload(round_obj),
            })

        # Safe tile.
        revealed.append(tile)
        gems = len(revealed)
        current = ge.mines_multiplier(mines, gems)
        state['revealed'] = revealed
        state['gems'] = gems
        round_obj.public_state = state
        round_obj.multiplier = current
        round_obj.save(update_fields=['multiplier', 'public_state'])

    safe_tiles_left = (ge.MINES_TOTAL_TILES - mines) - gems
    return Response({
        'busted': False,
        'tile': tile,
        'gems': gems,
        'current_multiplier': str(current),
        'next_multiplier': str(ge.mines_multiplier(mines, gems + 1)) if safe_tiles_left > 0 else None,
        'potential_payout': str(_cap_payout(ge.money(round_obj.bet_amount * current))),
        'safe_tiles_left': safe_tiles_left,
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([GameRateThrottle])
def mines_cashout(request):
    with transaction.atomic():
        wallet = _lock_wallet(request.user)
        round_obj = _get_active_round(request.user, request.data.get('round_id'), 'mines')

        gems = int(round_obj.public_state.get('gems', 0))
        if gems <= 0:
            raise ValidationError({'detail': 'Reveal at least one tile before cashing out.'})

        mines = int(round_obj.public_state.get('mines_count', 0))
        multiplier = ge.mines_multiplier(mines, gems)
        payout = _cap_payout(ge.money(round_obj.bet_amount * multiplier))
        _credit_payout(wallet, payout, 'mines')

        round_obj.status = 'cashed_out'
        round_obj.multiplier = multiplier
        round_obj.payout = payout
        round_obj.settled_at = timezone.now()
        round_obj.save(update_fields=['status', 'multiplier', 'payout', 'settled_at'])

    return Response({
        'cashed_out': True,
        'gems': gems,
        'multiplier': str(multiplier),
        'payout': str(payout),
        'balance_usd': str(wallet.balance_usd),
        'mine_positions': sorted(round_obj.server_state.get('mines', [])),
        'provably_fair': _pf_payload(round_obj),
    })


# --------------------------------------------------------------------------- #
# AVIATOR  (stateful, time-based: bet -> cashout)
# --------------------------------------------------------------------------- #
@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([GameRateThrottle])
def aviator_bet(request):
    bet = _parse_bet(request)
    client_seed = _client_seed(request)
    server_seed = ge.generate_server_seed()

    with transaction.atomic():
        wallet = _lock_wallet(request.user)
        _debit_bet(wallet, bet, 'aviator')
        nonce = _next_nonce(request.user)

        # Crash point is decided now and hidden in server_state.
        crash_point = ge.aviator_crash_point(server_seed, client_seed, nonce)

        round_obj = GameRound.objects.create(
            user=request.user, game_type='aviator', status='active',
            bet_amount=bet, multiplier=Decimal('1.00'), payout=Decimal('0.00'),
            server_seed=server_seed, hashed_server_seed=ge.hash_server_seed(server_seed),
            client_seed=client_seed, nonce=nonce,
            server_state={'crash_point': str(crash_point), 'started_at': time.time()},
            public_state={'growth_k': ge.AVIATOR_GROWTH_K},
        )

    return Response({
        'round_id': round_obj.id,
        'growth_k': ge.AVIATOR_GROWTH_K,
        'balance_usd': str(wallet.balance_usd),
        'provably_fair': _pf_payload(round_obj),
    }, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([GameRateThrottle])
def aviator_cashout(request):
    with transaction.atomic():
        wallet = _lock_wallet(request.user)
        round_obj = _get_active_round(request.user, request.data.get('round_id'), 'aviator')

        crash_point = Decimal(round_obj.server_state.get('crash_point', '1.00'))
        started_at = float(round_obj.server_state.get('started_at', time.time()))
        elapsed = max(0.0, time.time() - started_at)
        current = ge.aviator_multiplier_at(elapsed)

        if current >= crash_point:
            # Plane already crashed before the cash-out reached the server.
            round_obj.status = 'lost'
            round_obj.multiplier = crash_point
            round_obj.payout = Decimal('0.00')
            round_obj.settled_at = timezone.now()
            round_obj.public_state = {**round_obj.public_state, 'crashed_at': str(crash_point)}
            round_obj.save(update_fields=['status', 'multiplier', 'payout', 'settled_at', 'public_state'])
            return Response({
                'cashed_out': False,
                'busted': True,
                'crash_point': str(crash_point),
                'payout': '0.00',
                'balance_usd': str(wallet.balance_usd),
                'provably_fair': _pf_payload(round_obj),
            })

        payout = _cap_payout(ge.money(round_obj.bet_amount * current))
        _credit_payout(wallet, payout, 'aviator')
        round_obj.status = 'cashed_out'
        round_obj.multiplier = current
        round_obj.payout = payout
        round_obj.settled_at = timezone.now()
        round_obj.public_state = {**round_obj.public_state, 'cashed_out_at': str(current)}
        round_obj.save(update_fields=['status', 'multiplier', 'payout', 'settled_at', 'public_state'])

    return Response({
        'cashed_out': True,
        'busted': False,
        'multiplier': str(current),
        'crash_point': str(crash_point),
        'payout': str(payout),
        'balance_usd': str(wallet.balance_usd),
        'provably_fair': _pf_payload(round_obj),
    })
