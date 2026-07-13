import os
import django
from datetime import timedelta
from django.utils import timezone
import random
import sys

def run_seed():
    from api.models import User, Wallet, Transaction, LotteryDraw, LotteryTicket, GameScore

    print("Seeding database...")

    # Create admin user
    if not User.objects.filter(username='admin').exists():
        admin = User.objects.create_superuser('admin', 'admin@example.com', 'admin123')
        admin.role = 'admin'
        admin.save()
        print("Created admin user.")
    else:
        admin = User.objects.get(username='admin')

    # Create regular users
    users = []
    for i in range(1, 6):
        username = f'player{i}'
        if not User.objects.filter(username=username).exists():
            u = User.objects.create_user(username, f'{username}@example.com', 'password123')
            users.append(u)
            print(f"Created user {username}.")
        else:
            users.append(User.objects.get(username=username))

    # Add funds to wallets
    for u in users:
        wallet = u.wallet
        if wallet.balance_usd < 100:
            wallet.balance_usd += 500.00
            wallet.save()
            Transaction.objects.create(
                wallet=wallet,
                amount_usd=500.00,
                transaction_type='deposit',
                reference='seed_deposit'
            )
            print(f"Added 500 USD to {u.username}'s wallet.")

    # Create draws
    now = timezone.now()

    # Create 2 past draws
    for i in range(2):
        draw_time = now - timedelta(days=i+1)
        if not LotteryDraw.objects.filter(drawn_at__date=draw_time.date(), is_active=False).exists():
            winning_numbers = sorted(random.sample(range(1, 51), 4))
            draw = LotteryDraw.objects.create(
                drawn_at=draw_time,
                is_active=False,
                winning_numbers=winning_numbers,
                draw_type='auto'
            )
            print(f"Created completed draw {draw.id} with numbers {winning_numbers}")

            # Create tickets for past draws
            for u in users:
                picked = sorted(random.sample(range(1, 51), 4))
                matched = len(set(picked).intersection(set(winning_numbers)))
                is_winner = matched > 0
                LotteryTicket.objects.create(
                    user=u,
                    draw=draw,
                    picked_numbers=picked,
                    matched_count=matched,
                    is_winner=is_winner
                )
                
                # Add win payout if matched 4
                if matched == 4:
                    u.wallet.balance_usd += 1000000
                    u.wallet.save()
                    Transaction.objects.create(
                        wallet=u.wallet,
                        amount_usd=1000000,
                        transaction_type='win_payout'
                    )

    # Create 1 active draw
    if not LotteryDraw.objects.filter(is_active=True).exists():
        active_draw = LotteryDraw.objects.create(
            drawn_at=now + timedelta(days=1),
            is_active=True,
            draw_type='auto'
        )
        print(f"Created active draw {active_draw.id}")
        
        # Add some tickets to active draw
        for u in users[:3]:
            picked = sorted(random.sample(range(1, 51), 4))
            LotteryTicket.objects.create(
                user=u,
                draw=active_draw,
                picked_numbers=picked
            )
            
            # Deduct ticket price
            u.wallet.balance_usd -= 5.00
            u.wallet.save()
            Transaction.objects.create(
                wallet=u.wallet,
                amount_usd=5.00,
                transaction_type='ticket_purchase'
            )
            print(f"Created ticket for {u.username} in active draw.")

    print("Database seeding completed successfully!")

if __name__ == '__main__':
    run_seed()
