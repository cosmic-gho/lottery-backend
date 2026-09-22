from celery import shared_task
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from .models import LotteryDraw, Transaction, Wallet
from . import game_engine as ge


# Prize table (USD) keyed by number of matched balls.
LOTTERY_PRIZES = {
    3: Decimal('10.00'),
    4: Decimal('50.00'),
    5: Decimal('500.00'),
    6: Decimal('5000.00'),
}


def resolve_lottery_draw(draw_id):
    """
    Settle a lottery draw exactly once. The draw row is locked for the whole
    transaction and re-checked for ``is_active`` so a concurrent/duplicate call
    (admin double-click, admin save + API resolve) can never pay winners twice.
    """
    with transaction.atomic():
        try:
            draw = LotteryDraw.objects.select_for_update().get(id=draw_id, is_active=True)
        except LotteryDraw.DoesNotExist:
            return f"Draw {draw_id} is already resolved or doesn't exist."

        # When no winning numbers have been set (admin "random draw", or an auto
        # draw), derive them from the committed server_seed so the result is
        # provably fair — recomputable by anyone once the seed is revealed. A
        # client Math.random() draw was NOT auditable and let the operator pick
        # numbers to avoid paying winners.
        if not draw.winning_numbers:
            if not draw.server_seed:
                draw.server_seed = ge.generate_server_seed()
            if not draw.hashed_server_seed:
                draw.hashed_server_seed = ge.hash_server_seed(draw.server_seed)
            draw.winning_numbers = ge.lottery_numbers(
                draw.server_seed, draw.client_seed or '', draw.nonce,
            )
            draw.save(update_fields=['server_seed', 'hashed_server_seed', 'winning_numbers'])

        if not draw.winning_numbers:
            return f"Draw {draw_id} has no winning numbers set."

        winning_set = set(draw.winning_numbers)
        tickets = draw.tickets.select_related('user').all()
        winners_count = 0
        total_payout = Decimal('0.00')

        for ticket in tickets:
            matched_count = len(winning_set.intersection(set(ticket.picked_numbers)))
            ticket.matched_count = matched_count
            payout = LOTTERY_PRIZES.get(matched_count, Decimal('0.00'))

            if payout > 0:
                ticket.is_winner = True
                # Lock the winner's wallet so the credit can't race with a
                # concurrent bet/withdrawal on the same account.
                wallet = Wallet.objects.select_for_update().get(user=ticket.user)
                wallet.balance_usd += payout
                wallet.save(update_fields=['balance_usd', 'updated_at'])

                Transaction.objects.create(
                    wallet=wallet,
                    amount_usd=payout,
                    transaction_type='win_payout',
                    reference=f"Payout for Draw {draw.id}, Ticket {ticket.id}"
                )
                winners_count += 1
                total_payout += payout

            ticket.save(update_fields=['matched_count', 'is_winner'])

        if not draw.drawn_at:
            draw.drawn_at = timezone.now()
        draw.is_active = False
        draw.save(update_fields=['drawn_at', 'is_active'])

    return f"Draw {draw_id} resolved. {winners_count} winners. Total payout USD {total_payout}"


@shared_task
def resolve_lottery_draw_task(draw_id):
    return resolve_lottery_draw(draw_id)


@shared_task
def scan_crypto_deposits():
    """
    Periodic sweep (Celery beat) that polls every active deposit address for
    confirmed inbound USDT-TRC20 transfers and credits wallets idempotently.
    Delegates to the plain, unit-testable service layer.
    """
    from . import crypto_service
    return crypto_service.scan_all()
