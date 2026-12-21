from rest_framework import serializers
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from django.db.models import Q
from .models import (
    User, LotteryDraw, LotteryTicket, GameScore, GameRound, Wallet, Transaction,
    CryptoDeposit, VendorProfile, VendorLedgerEntry, VendorPayoutRequest,
)
from django.contrib.auth.password_validation import validate_password

LOTTERY_PICK_COUNT = 6
LOTTERY_NUMBER_MIN = 1
LOTTERY_NUMBER_MAX = 49

class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    def validate(self, attrs):
        username_or_email = attrs.get('username') or self.initial_data.get('email')
        if username_or_email:
            user = User.objects.filter(
                Q(username__iexact=username_or_email) | Q(email__iexact=username_or_email)
            ).first()
            if user:
                attrs['username'] = user.username

        return super().validate(attrs)


class WalletSerializer(serializers.ModelSerializer):
    class Meta:
        model = Wallet
        fields = ('balance_usd',)

class TransactionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Transaction
        fields = '__all__'


class CryptoDepositSerializer(serializers.ModelSerializer):
    """Read-only view of a user's crypto deposit for the polling UI. Never
    exposes anything the client could tamper with — all fields are read-only."""
    class Meta:
        model = CryptoDeposit
        fields = (
            'id', 'tx_hash', 'to_address', 'from_address',
            'amount_usd', 'status', 'confirmations', 'created_at', 'credited_at',
        )
        read_only_fields = fields


class VendorProfileSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username', read_only=True)
    email = serializers.EmailField(source='user.email', read_only=True)
    full_name = serializers.SerializerMethodField()

    def get_full_name(self, obj):
        name = f"{obj.user.first_name} {obj.user.last_name}".strip()
        return name or obj.user.username

    class Meta:
        model = VendorProfile
        fields = (
            'id', 'user', 'username', 'email', 'full_name',
            'vendor_code', 'shop_name', 'shop_address', 'phone', 'currency',
            'float_balance_ngn', 'commission_balance_ngn', 'commission_per_ticket_ngn',
            'is_active', 'created_at', 'updated_at',
        )
        read_only_fields = (
            'id', 'user', 'vendor_code', 'float_balance_ngn',
            'commission_balance_ngn', 'created_at', 'updated_at',
        )


class VendorLedgerEntrySerializer(serializers.ModelSerializer):
    vendor_code = serializers.CharField(source='vendor.vendor_code', read_only=True)
    shop_name = serializers.CharField(source='vendor.shop_name', read_only=True)

    class Meta:
        model = VendorLedgerEntry
        fields = (
            'id', 'vendor', 'vendor_code', 'shop_name', 'entry_type',
            'amount_ngn', 'balance_after_ngn', 'reference', 'created_at',
        )
        read_only_fields = fields


class UserSerializer(serializers.ModelSerializer):
    wallet = WalletSerializer(read_only=True)
    vendor_profile = VendorProfileSerializer(read_only=True)
    created_at = serializers.DateTimeField(source='date_joined', read_only=True)

    class Meta:
        model = User
        fields = (
            'id', 'username', 'email', 'first_name', 'last_name', 'phone',
            'country', 'state_city', 'role', 'password', 'wallet', 'vendor_profile', 'created_at',
        )
        extra_kwargs = {
            'password': {'write_only': True, 'validators': [validate_password]},
            # SECURITY: role must never be settable by the client. Registering with
            # role='admin' or PATCHing /users/me/ {role:'admin'} would otherwise grant
            # admin. Promotion happens only via the admin-only promote endpoint.
            'role': {'read_only': True},
        }

    def create(self, validated_data):
        user = User.objects.create_user(**validated_data)
        return user

class LotteryDrawSerializer(serializers.ModelSerializer):
    # SECURITY: the server_seed is the secret behind the provably-fair draw.
    # Revealing it while the draw is still active would let a player predict the
    # winning numbers. Expose it only once the draw is settled (is_active=False),
    # so the published hash can be verified after the fact.
    server_seed = serializers.SerializerMethodField()

    def get_server_seed(self, obj):
        return obj.server_seed if not obj.is_active else None

    def validate_winning_numbers(self, value):
        if value in (None, []):
            return value
        if len(value) != LOTTERY_PICK_COUNT:
            raise serializers.ValidationError(f'Winning numbers must contain exactly {LOTTERY_PICK_COUNT} numbers.')
        if len(set(value)) != len(value):
            raise serializers.ValidationError('Winning numbers must be unique.')
        if any(number < LOTTERY_NUMBER_MIN or number > LOTTERY_NUMBER_MAX for number in value):
            raise serializers.ValidationError(
                f'Winning numbers must be between {LOTTERY_NUMBER_MIN} and {LOTTERY_NUMBER_MAX}.'
            )
        return sorted(value)

    class Meta:
        model = LotteryDraw
        fields = (
            'id', 'title', 'scheduled_draw_at', 'winning_numbers', 'drawn_at', 'draw_type', 'is_active',
            'server_seed', 'hashed_server_seed', 'client_seed', 'nonce',
            'created_by', 'created_at',
        )
        # Draw outcomes must not be settable through the generic serializer.
        # The winning numbers are produced by the server-side resolve endpoint;
        # allowing a client PATCH here is exactly the P0 tampering hole.
        read_only_fields = (
            'winning_numbers', 'drawn_at', 'is_active', 'server_seed',
            'hashed_server_seed', 'nonce', 'created_by',
        )

class LotteryTicketSerializer(serializers.ModelSerializer):
    draw_details = LotteryDrawSerializer(source='draw', read_only=True)
    lottery_draws = LotteryDrawSerializer(source='draw', read_only=True)
    profiles = UserSerializer(source='user', read_only=True)
    vendor_details = serializers.SerializerMethodField()
    has_payout_request = serializers.SerializerMethodField()

    def get_vendor_details(self, obj):
        if not obj.sold_by:
            return None
        vp = getattr(obj.sold_by, 'vendor_profile', None)
        full_name = f"{obj.sold_by.first_name} {obj.sold_by.last_name}".strip() or obj.sold_by.username
        if vp:
            return {
                'id': vp.id,
                'user_id': obj.sold_by_id,
                'vendor_code': vp.vendor_code,
                'shop_name': vp.shop_name,
                'shop_address': vp.shop_address,
                'phone': vp.phone or obj.sold_by.phone,
                'vendor_name': full_name,
            }
        return {
            'user_id': obj.sold_by_id,
            'vendor_code': f"VND-{obj.sold_by_id}",
            'shop_name': full_name,
            'shop_address': '',
            'phone': obj.sold_by.phone,
            'vendor_name': full_name,
        }

    def get_has_payout_request(self, obj):
        return hasattr(obj, 'payout_request')

    def validate_picked_numbers(self, value):
        if len(value) != LOTTERY_PICK_COUNT:
            raise serializers.ValidationError(f'Pick exactly {LOTTERY_PICK_COUNT} numbers.')
        if len(set(value)) != len(value):
            raise serializers.ValidationError('Picked numbers must be unique.')
        if any(number < LOTTERY_NUMBER_MIN or number > LOTTERY_NUMBER_MAX for number in value):
            raise serializers.ValidationError(
                f'Picked numbers must be between {LOTTERY_NUMBER_MIN} and {LOTTERY_NUMBER_MAX}.'
            )
        return sorted(value)

    def validate(self, attrs):
        draw = attrs.get('draw')
        if draw and not draw.is_active:
            raise serializers.ValidationError({'draw': 'Tickets can only be purchased for an active draw.'})
        return attrs

    class Meta:
        model = LotteryTicket
        fields = '__all__'
        read_only_fields = (
            'user', 'is_winner', 'matched_count', 'ticket_code', 'is_vendor_ticket',
            'sold_by', 'stake_amount', 'currency', 'potential_win_amount',
            'win_amount', 'payout_status',
        )


class VendorPayoutRequestSerializer(serializers.ModelSerializer):
    ticket_code = serializers.CharField(source='ticket.ticket_code', read_only=True)
    draw_id = serializers.IntegerField(source='ticket.draw_id', read_only=True)
    draw_title = serializers.CharField(source='ticket.draw.title', read_only=True)
    picked_numbers = serializers.JSONField(source='ticket.picked_numbers', read_only=True)
    winning_numbers = serializers.JSONField(source='ticket.draw.winning_numbers', read_only=True)
    matched_count = serializers.IntegerField(source='ticket.matched_count', read_only=True)
    stake_amount = serializers.DecimalField(
        source='ticket.stake_amount', max_digits=12, decimal_places=2, read_only=True
    )
    reviewed_by_username = serializers.CharField(source='reviewed_by.username', read_only=True, default=None)

    class Meta:
        model = VendorPayoutRequest
        fields = (
            'id', 'ticket', 'ticket_code', 'draw_id', 'draw_title',
            'picked_numbers', 'winning_numbers', 'matched_count', 'stake_amount',
            'vendor', 'vendor_code_snapshot', 'vendor_shop_name_snapshot',
            'vendor_name_snapshot', 'vendor_phone_snapshot',
            'customer_name', 'customer_phone', 'customer_id_type', 'customer_id_number',
            'payout_method', 'bank_name', 'account_number', 'account_name',
            'amount_ngn', 'currency', 'requires_direct_admin_payout', 'notes',
            'status', 'payment_reference', 'admin_notes', 'reimbursed_to_vendor_float',
            'reviewed_by', 'reviewed_by_username', 'reviewed_at', 'created_at', 'updated_at',
        )
        read_only_fields = (
            'id', 'vendor', 'vendor_code_snapshot', 'vendor_shop_name_snapshot',
            'vendor_name_snapshot', 'vendor_phone_snapshot',
            'customer_name', 'amount_ngn', 'currency', 'requires_direct_admin_payout',
            'status', 'payment_reference', 'admin_notes', 'reimbursed_to_vendor_float',
            'reviewed_by', 'reviewed_at', 'created_at', 'updated_at',
        )

class GameScoreSerializer(serializers.ModelSerializer):
    user_details = UserSerializer(source='user', read_only=True)

    class Meta:
        model = GameScore
        fields = '__all__'
        read_only_fields = ('user',)


class GameRoundSerializer(serializers.ModelSerializer):
    """
    Public view of a casino round.

    SECURITY: ``server_seed`` and ``server_state`` decide the outcome (mine
    positions, crash point, dice roll). They MUST stay secret while the round is
    still ``active`` — otherwise a player could read the result before acting.
    ``server_seed`` is revealed only once the round is settled so the player can
    verify it against ``hashed_server_seed``; ``server_state`` is never exposed
    through the API at all.
    """

    server_seed = serializers.SerializerMethodField()

    class Meta:
        model = GameRound
        fields = (
            'id', 'game_type', 'status', 'bet_amount', 'multiplier', 'payout',
            'hashed_server_seed', 'client_seed', 'nonce', 'public_state',
            'server_seed', 'created_at', 'settled_at',
        )
        read_only_fields = fields

    def get_server_seed(self, obj):
        # Reveal the seed only after the round is no longer active.
        return obj.server_seed if obj.status != 'active' else None
