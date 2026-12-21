from django.db import models
from django.contrib.auth.models import AbstractUser
from django.utils.translation import gettext_lazy as _
from django.db.models.signals import post_save
from django.dispatch import receiver
from decimal import Decimal
import hashlib
import secrets
import string


VENDOR_CURRENCY = 'NGN'
VENDOR_MIN_STAKE_NGN = Decimal('500.00')
VENDOR_FLAT_COMMISSION_NGN = Decimal('50.00')
VENDOR_BIG_WIN_THRESHOLD_NGN = Decimal('50000.00')
VENDOR_PRIZE_MULTIPLIERS = {
    3: Decimal('2'),
    4: Decimal('10'),
    5: Decimal('100'),
    6: Decimal('1000'),
}


def generate_unique_code(prefix: str, digits: int = 4, suffix: int = 3) -> str:
    num_part = ''.join(secrets.choice(string.digits) for _ in range(digits))
    if suffix > 0:
        alpha_part = ''.join(secrets.choice('ABCDEFGHJKLMNPQRSTUVWXYZ23456789') for _ in range(suffix))
        return f"{prefix}-{num_part}-{alpha_part}"
    return f"{prefix}-{num_part}"


class User(AbstractUser):
    ROLE_CHOICES = (
        ('user', 'User'),
        ('vendor', 'Vendor'),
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
        ('game_bet', 'Game Bet'),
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
    title = models.CharField(max_length=120, blank=True, default='Daily 6/49 Draw')
    scheduled_draw_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Expected date & time when the winning numbers will be drawn."
    )
    winning_numbers = models.JSONField(null=True, blank=True, help_text="Can be set manually by admin for manual draws.")
    drawn_at = models.DateTimeField(null=True, blank=True)
    draw_type = models.CharField(max_length=10, choices=DRAW_TYPE_CHOICES, default='auto')
    is_active = models.BooleanField(default=True)
    
    # Provably fair fields
    server_seed = models.CharField(max_length=64, blank=True, null=True, help_text="Hidden until draw finishes")
    hashed_server_seed = models.CharField(max_length=64, blank=True, null=True, help_text="Public SHA-256 commitment, published before the draw closes")
    client_seed = models.CharField(max_length=64, blank=True, null=True, help_text="Public seed, e.g. blockchain hash")
    nonce = models.IntegerField(default=0)

    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_draws')
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        # Always commit a server seed up front so every draw is auditable via a
        # published hash, then reveal the seed only after the draw is settled.
        if not self.server_seed:
            self.server_seed = secrets.token_hex(32)
        if self.server_seed and not self.hashed_server_seed:
            self.hashed_server_seed = hashlib.sha256(self.server_seed.encode()).hexdigest()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Draw {self.id} - {'Active' if self.is_active else 'Completed'}"

class LotteryTicket(models.Model):
    PAYOUT_STATUS_CHOICES = (
        ('none', 'None'),
        ('unclaimed', 'Unclaimed Win'),
        ('requested', 'Payout Requested'),
        ('approved', 'Approved'),
        ('paid', 'Paid'),
        ('rejected', 'Rejected'),
    )

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='tickets')
    draw = models.ForeignKey(LotteryDraw, on_delete=models.CASCADE, related_name='tickets')
    picked_numbers = models.JSONField()
    is_winner = models.BooleanField(default=False)
    matched_count = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    # Walk-in vendor POS fields (nullable/defaulted for backwards compatibility)
    ticket_code = models.CharField(max_length=24, unique=True, null=True, blank=True, db_index=True)
    is_vendor_ticket = models.BooleanField(default=False, db_index=True)
    sold_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='sold_tickets'
    )
    customer_name = models.CharField(max_length=150, blank=True)
    customer_phone = models.CharField(max_length=30, blank=True)
    stake_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('5.00'))
    currency = models.CharField(max_length=10, default='USD')
    potential_win_amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    win_amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    payout_status = models.CharField(
        max_length=16, choices=PAYOUT_STATUS_CHOICES, default='none', db_index=True
    )

    def save(self, *args, **kwargs):
        if not self.ticket_code:
            for _ in range(10):
                candidate = generate_unique_code('SHM', digits=4, suffix=3)
                if not LotteryTicket.objects.filter(ticket_code=candidate).exists():
                    self.ticket_code = candidate
                    break
        super().save(*args, **kwargs)

    def __str__(self):
        code = self.ticket_code or f"#{self.id}"
        return f"Ticket {code} for Draw {self.draw_id}"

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


class GameRound(models.Model):
    """
    A single server-authoritative casino round. Outcomes are decided on the
    server (see api.game_engine) and money only ever moves inside an atomic
    transaction in the view layer. ``server_seed`` stays hidden until the round
    is settled so the round is provably fair.
    """
    GAME_TYPE_CHOICES = (
        ('dice', 'Dice'),
        ('mines', 'Mines'),
        ('wheel', 'Fortune Wheel'),
        ('aviator', 'Aviator'),
    )
    STATUS_CHOICES = (
        ('active', 'Active'),        # in-progress stateful round (mines/aviator)
        ('won', 'Won'),
        ('lost', 'Lost'),
        ('cashed_out', 'Cashed Out'),
    )

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='game_rounds')
    game_type = models.CharField(max_length=10, choices=GAME_TYPE_CHOICES)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='active')
    bet_amount = models.DecimalField(max_digits=12, decimal_places=2)
    multiplier = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    payout = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    # Provably-fair fields
    server_seed = models.CharField(max_length=64)                 # hidden until settled
    hashed_server_seed = models.CharField(max_length=64)          # public commitment
    client_seed = models.CharField(max_length=64)
    nonce = models.IntegerField(default=0)

    # server_state: secret data (mine positions, crash point) never sent while active.
    # public_state: safe-to-reveal progress (revealed tiles, bet start time, etc.).
    server_state = models.JSONField(default=dict, blank=True)
    public_state = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    settled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ('-created_at',)
        indexes = [models.Index(fields=['user', 'game_type', 'status'])]

    @property
    def is_active(self):
        return self.status == 'active'

    def __str__(self):
        return f"{self.game_type} #{self.id} ({self.user.username}) {self.status}"


class DepositAddress(models.Model):
    """
    A watch-only crypto deposit address assigned to a single user.

    The address is *derived* from an account-level extended PUBLIC key (xpub)
    at ``derivation_index`` (BIP44 path ``m/44'/195'/0'/0/{index}`` for Tron).
    The server never holds a private key — funds are self-custodied by whoever
    controls the xpub's seed offline. See ``api.crypto_deposits`` for derivation.

    One address per user (OneToOne). ``derivation_index`` is a monotonic,
    never-reused counter so two users can never share an address.
    """
    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name='deposit_address'
    )
    # Tron base58 address (starts with 'T', 34 chars). Unique across all users.
    address = models.CharField(max_length=64, unique=True, db_index=True)
    # BIP44 address_index used to derive `address`. Unique + never reused.
    derivation_index = models.PositiveIntegerField(unique=True)
    # Which asset/chain this address is for (future-proofing; only one for now).
    asset = models.CharField(max_length=20, default='USDT-TRC20')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('derivation_index',)

    def __str__(self):
        return f"{self.user.username} → {self.address} ({self.asset})"


class CryptoDeposit(models.Model):
    """
    A single on-chain transfer detected to a user's DepositAddress.

    Idempotency is the whole point: ``unique_together (tx_hash, to_address)``
    means the same on-chain payment can only ever create one row, and the
    wallet is credited exactly once (guarded by ``status`` inside an atomic
    ``select_for_update`` block in the scanner task). We always credit the
    ACTUAL amount received on-chain (``amount_base_units``), never a
    client-supplied figure.
    """
    STATUS_PENDING = 'pending'      # seen on-chain, not yet enough confirmations
    STATUS_CONFIRMED = 'confirmed'  # confirmed but not yet credited (transient)
    STATUS_CREDITED = 'credited'    # wallet credited — terminal, never re-credit
    STATUS_FAILED = 'failed'        # permanently rejected (e.g. below minimum)
    STATUS_CHOICES = (
        (STATUS_PENDING, 'Pending'),
        (STATUS_CONFIRMED, 'Confirmed'),
        (STATUS_CREDITED, 'Credited'),
        (STATUS_FAILED, 'Failed'),
    )

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='crypto_deposits'
    )
    deposit_address = models.ForeignKey(
        DepositAddress, on_delete=models.CASCADE, related_name='deposits'
    )

    tx_hash = models.CharField(max_length=80, db_index=True)
    to_address = models.CharField(max_length=64)
    from_address = models.CharField(max_length=64, blank=True)

    # Raw on-chain amount in the token's smallest unit (USDT-TRC20 = 6 decimals).
    # Integer, so no float drift; converted to `amount_usd` (Decimal) on credit.
    amount_base_units = models.BigIntegerField(default=0)
    amount_usd = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    status = models.CharField(
        max_length=12, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True
    )
    block_number = models.BigIntegerField(null=True, blank=True)
    confirmations = models.IntegerField(default=0)

    # The ledger Transaction created when we credit; null until credited.
    transaction = models.OneToOneField(
        Transaction, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='crypto_deposit'
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    credited_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ('-created_at',)
        # Idempotency key: one on-chain transfer to one address == one row.
        unique_together = (('tx_hash', 'to_address'),)
        indexes = [
            models.Index(fields=['user', 'status']),
        ]

    def __str__(self):
        return f"{self.amount_usd} USD via {self.tx_hash[:10]}… ({self.status})"


class VendorProfile(models.Model):
    """
    A registered physical shop / agent vendor who sells 6/49 lottery tickets
    to walk-in cash customers in NGN. Vendors operate on a pre-funded NGN
    float balance and earn a flat ₦50 commission on every ticket sold (>= ₦500).
    """
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='vendor_profile')
    vendor_code = models.CharField(max_length=20, unique=True, db_index=True)
    shop_name = models.CharField(max_length=150)
    shop_address = models.CharField(max_length=255, blank=True)
    phone = models.CharField(max_length=30, blank=True)
    currency = models.CharField(max_length=10, default=VENDOR_CURRENCY)
    float_balance_ngn = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    commission_balance_ngn = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    commission_per_ticket_ngn = models.DecimalField(
        max_digits=10, decimal_places=2, default=VENDOR_FLAT_COMMISSION_NGN
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        if not self.vendor_code:
            for _ in range(10):
                candidate = generate_unique_code('VND', digits=4, suffix=0)
                if not VendorProfile.objects.filter(vendor_code=candidate).exists():
                    self.vendor_code = candidate
                    break
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.shop_name} ({self.vendor_code}) - ₦{self.float_balance_ngn}"


class VendorLedgerEntry(models.Model):
    """Immutable NGN audit log for vendor float and commission movements."""
    ENTRY_TYPES = (
        ('float_topup', 'Float Top-Up'),
        ('ticket_sale_debit', 'Ticket Sale Debit'),
        ('commission_credit', 'Commission Earned'),
        ('commission_withdraw', 'Commission Withdrawal'),
        ('payout_reimbursement', 'Payout Reimbursement'),
    )
    vendor = models.ForeignKey(VendorProfile, on_delete=models.CASCADE, related_name='ledger_entries')
    entry_type = models.CharField(max_length=30, choices=ENTRY_TYPES)
    amount_ngn = models.DecimalField(max_digits=14, decimal_places=2)
    balance_after_ngn = models.DecimalField(max_digits=14, decimal_places=2)
    reference = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-created_at',)

    def __str__(self):
        return f"{self.vendor.vendor_code} {self.entry_type} ₦{self.amount_ngn}"


class VendorPayoutRequest(models.Model):
    """
    Payout claim for a winning walk-in vendor ticket. Captures both the
    walk-in customer's details AND a locked snapshot of the vendor who sold
    the ticket. Wins >= ₦50,000 strictly require direct bank transfer to the
    customer reviewed by Admin.
    """
    PAYOUT_METHOD_CHOICES = (
        ('bank_transfer_to_customer', 'Direct Bank Transfer to Customer'),
        ('cash_via_vendor', 'Cash Paid via Vendor Shop (Under ₦50,000)'),
    )
    STATUS_CHOICES = (
        ('pending', 'Pending Review'),
        ('approved', 'Approved'),
        ('paid', 'Paid'),
        ('rejected', 'Rejected'),
    )

    ticket = models.OneToOneField(LotteryTicket, on_delete=models.CASCADE, related_name='payout_request')
    vendor = models.ForeignKey(VendorProfile, on_delete=models.PROTECT, related_name='payout_requests')
    requested_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name='submitted_payout_requests'
    )

    # Customer details (customer_name locked from ticket)
    customer_name = models.CharField(max_length=150)
    customer_phone = models.CharField(max_length=30)
    customer_id_type = models.CharField(max_length=50, blank=True)
    customer_id_number = models.CharField(max_length=80, blank=True)

    # Payout method & bank details
    payout_method = models.CharField(max_length=40, choices=PAYOUT_METHOD_CHOICES)
    bank_name = models.CharField(max_length=120, blank=True)
    account_number = models.CharField(max_length=40, blank=True)
    account_name = models.CharField(max_length=150, blank=True)
    amount_ngn = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=10, default=VENDOR_CURRENCY)
    requires_direct_admin_payout = models.BooleanField(default=False)
    notes = models.TextField(blank=True)

    # Vendor snapshot (who sold the ticket)
    vendor_code_snapshot = models.CharField(max_length=20)
    vendor_shop_name_snapshot = models.CharField(max_length=150)
    vendor_name_snapshot = models.CharField(max_length=150)
    vendor_phone_snapshot = models.CharField(max_length=30, blank=True)

    # Admin review audit
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default='pending', db_index=True)
    payment_reference = models.CharField(max_length=120, blank=True)
    admin_notes = models.TextField(blank=True)
    reimbursed_to_vendor_float = models.BooleanField(default=False)
    reviewed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='reviewed_payout_requests'
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('-created_at',)

    def __str__(self):
        return f"Payout {self.ticket.ticket_code} - ₦{self.amount_ngn} ({self.status})"
