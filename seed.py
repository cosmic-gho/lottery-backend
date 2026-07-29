import os
import django
from datetime import timedelta
from django.utils import timezone
import random
import sys

def run_seed():
    from api.models import LotteryDraw

    print("Seeding database with draws...")

    now = timezone.now()

    # Create 2 past draws
    for i in range(2):
        draw_time = now - timedelta(days=i+1)
        if not LotteryDraw.objects.filter(drawn_at__date=draw_time.date(), is_active=False).exists():
            winning_numbers = sorted(random.sample(range(1, 50), 6))
            draw = LotteryDraw.objects.create(
                drawn_at=draw_time,
                is_active=False,
                winning_numbers=winning_numbers,
                draw_type='auto'
            )
            print(f"Created completed draw {draw.id} with numbers {winning_numbers}")

    # Create 1 active draw
    if not LotteryDraw.objects.filter(is_active=True).exists():
        active_draw = LotteryDraw.objects.create(
            drawn_at=now + timedelta(days=1),
            is_active=True,
            draw_type='auto'
        )
        print(f"Created active draw {active_draw.id}")

    print("Database seeding completed successfully!")

if __name__ == '__main__':
    run_seed()
