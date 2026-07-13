from rest_framework import serializers
from .models import User, LotteryDraw, LotteryTicket, GameScore, Wallet, Transaction
from django.contrib.auth.password_validation import validate_password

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
    class Meta:
        model = LotteryDraw
        fields = '__all__'

class LotteryTicketSerializer(serializers.ModelSerializer):
    draw_details = LotteryDrawSerializer(source='draw', read_only=True)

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
