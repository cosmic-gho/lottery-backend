from celery import shared_task
from decimal import Decimal
import random

from django.db import transaction
from django.utils import timezone

from .models import LotteryDraw, Transaction


def resolve_lottery_draw(draw_id):
    try:
        draw = LotteryDraw.objects.get(id=draw_id, is_active=True)
    except LotteryDraw.DoesNotExist:
        return f"Draw {draw_id} is already resolved or doesn't exist."

    # If it's an auto draw, we need to generate winning numbers here if not manually set
    if draw.draw_type == 'auto' and not draw.winning_numbers:
        # Assuming a 6-number draw from 1 to 49
        draw.winning_numbers = random.sample(range(1, 50), 6)
        draw.winning_numbers.sort()
        draw.save(update_fields=['winning_numbers'])
    
    if not draw.winning_numbers:
        return f"Draw {draw_id} has no winning numbers set."

    winning_set = set(draw.winning_numbers)
    
    # Calculate matches and payouts
    tickets = draw.tickets.select_related('user__wallet').all()
    winners_count = 0
    total_payout = Decimal('0.00')

    with transaction.atomic():
        for ticket in tickets:
            ticket_set = set(ticket.picked_numbers)
            matched_count = len(winning_set.intersection(ticket_set))
            ticket.matched_count = matched_count
            
            # Payout Logic (USD)
            # 3 matches = $10
            # 4 matches = $50
            # 5 matches = $500
            # 6 matches = $5000
            payout = Decimal('0.00')
            if matched_count == 3: payout = Decimal('10.00')
            elif matched_count == 4: payout = Decimal('50.00')
            elif matched_count == 5: payout = Decimal('500.00')
            elif matched_count == 6: payout = Decimal('5000.00')

            if payout > 0:
                ticket.is_winner = True
                wallet = ticket.user.wallet
                wallet.balance_usd += payout
                wallet.save()
                
                Transaction.objects.create(
                    wallet=wallet,
                    amount_usd=payout,
                    transaction_type='win_payout',
                    reference=f"Payout for Draw {draw.id}, Ticket {ticket.id}"
                )
                winners_count += 1
                total_payout += payout

            ticket.save()

        # Deactivate draw
        if not draw.drawn_at:
            draw.drawn_at = timezone.now()
        draw.is_active = False
        draw.save(update_fields=['drawn_at', 'is_active'])

    return f"Draw {draw_id} resolved. {winners_count} winners. Total payout USD {total_payout}"


@shared_task
def resolve_lottery_draw_task(draw_id):
    return resolve_lottery_draw(draw_id)
