from rest_framework import serializers
from .models import User, LotteryDraw, LotteryTicket, GameScore, Wallet, Transaction
from django.contrib.auth.password_validation import validate_password

LOTTERY_PICK_COUNT = 6
LOTTERY_NUMBER_MIN = 1
LOTTERY_NUMBER_MAX = 49

class WalletSerializer(serializers.ModelSerializer):
    class Meta:
        model = Wallet
        fields = ('balance_usd',)

class TransactionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Transaction
        fields = '__all__'


class UserSerializer(serializers.ModelSerializer):
    wallet = WalletSerializer(read_only=True)
    created_at = serializers.DateTimeField(source='date_joined', read_only=True)

    class Meta:
        model = User
        fields = ('id', 'username', 'email', 'first_name', 'last_name', 'phone', 'country', 'state_city', 'role', 'password', 'wallet', 'created_at')
        extra_kwargs = {
            'password': {'write_only': True, 'validators': [validate_password]},
        }

    def create(self, validated_data):
        user = User.objects.create_user(**validated_data)
        return user

class LotteryDrawSerializer(serializers.ModelSerializer):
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
        fields = '__all__'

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
