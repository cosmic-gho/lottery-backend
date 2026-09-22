from rest_framework import serializers
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from django.db.models import Q
from .models import User, LotteryDraw, LotteryTicket, GameScore, GameRound, Wallet, Transaction, CryptoDeposit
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


class UserSerializer(serializers.ModelSerializer):
    wallet = WalletSerializer(read_only=True)
    created_at = serializers.DateTimeField(source='date_joined', read_only=True)

    class Meta:
        model = User
        fields = ('id', 'username', 'email', 'first_name', 'last_name', 'phone', 'country', 'state_city', 'role', 'password', 'wallet', 'created_at')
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
            'id', 'winning_numbers', 'drawn_at', 'draw_type', 'is_active',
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
        read_only_fields = ('user', 'is_winner', 'matched_count')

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
