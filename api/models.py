from django.db import models
from django.contrib.auth.models import AbstractUser
from django.utils.translation import gettext_lazy as _
from django.db.models.signals import post_save
from django.dispatch import receiver
import secrets

class User(AbstractUser):
    ROLE_CHOICES = (
        ('user', 'User'),
        ('admin', 'Admin'),
    )
    phone = models.CharField(max_length=20, blank=True)
    country = models.CharField(max_length=100, blank=True)
    state_city = models.CharField(max_length=200, blank=True)
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default='user')

    def __str__(self):
        return self.username

class Wallet(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='wallet')
    balance_usd = models.DecimalField(max_digits=12, decimal_places=2, default=0.00)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.user.username} Wallet - USD {self.balance_usd}"

class Transaction(models.Model):
    TRANSACTION_TYPES = (
        ('deposit', 'Deposit'),
        ('withdrawal', 'Withdrawal'),
        ('ticket_purchase', 'Ticket Purchase'),
        ('win_payout', 'Win Payout'),
    )
    wallet = models.ForeignKey(Wallet, on_delete=models.CASCADE, related_name='transactions')
    amount_usd = models.DecimalField(max_digits=12, decimal_places=2)
    transaction_type = models.CharField(max_length=20, choices=TRANSACTION_TYPES)
    timestamp = models.DateTimeField(auto_now_add=True)
    reference = models.CharField(max_length=100, blank=True, null=True)
    
    def __str__(self):
        return f"{self.transaction_type} of USD {self.amount_usd} for {self.wallet.user.username}"

@receiver(post_save, sender=User)
def create_user_wallet(sender, instance, created, **kwargs):
    if created:
        Wallet.objects.create(user=instance)

class LotteryDraw(models.Model):
    DRAW_TYPE_CHOICES = (
        ('manual', 'Manual'),
        ('auto', 'Auto'),
    )
    winning_numbers = models.JSONField(null=True, blank=True, help_text="Can be set manually by admin for manual draws.")
    drawn_at = models.DateTimeField(null=True, blank=True)
    draw_type = models.CharField(max_length=10, choices=DRAW_TYPE_CHOICES, default='auto')
    is_active = models.BooleanField(default=True)
    
    # Provably fair fields
    server_seed = models.CharField(max_length=64, blank=True, null=True, help_text="Hidden until draw finishes")
    client_seed = models.CharField(max_length=64, blank=True, null=True, help_text="Public seed, e.g. blockchain hash")
    nonce = models.IntegerField(default=0)
    
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_draws')
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.server_seed and self.draw_type == 'auto':
            self.server_seed = secrets.token_hex(32)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Draw {self.id} - {'Active' if self.is_active else 'Completed'}"

class LotteryTicket(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='tickets')
    draw = models.ForeignKey(LotteryDraw, on_delete=models.CASCADE, related_name='tickets')
    picked_numbers = models.JSONField()
    is_winner = models.BooleanField(default=False)
    matched_count = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Ticket {self.id} for Draw {self.draw_id}"

class GameScore(models.Model):
    GAME_TYPE_CHOICES = (
        ('tetris', 'Tetris'),
        ('driving', 'Driving'),
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='scores')
    game_type = models.CharField(max_length=10, choices=GAME_TYPE_CHOICES)
    score = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user.username} - {self.game_type} - {self.score}"
