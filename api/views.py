from rest_framework import viewsets, permissions, status
from rest_framework.decorators import action
from rest_framework.response import Response
from django.contrib.auth import get_user_model
from django.db import transaction
from decimal import Decimal
from rest_framework.exceptions import ValidationError
from rest_framework.throttling import ScopedRateThrottle
from .models import LotteryDraw, LotteryTicket, GameScore, Wallet, Transaction
from .serializers import UserSerializer, LotteryDrawSerializer, LotteryTicketSerializer, GameScoreSerializer, TransactionSerializer

User = get_user_model()

class UserViewSet(viewsets.ModelViewSet):
    queryset = User.objects.all()
    serializer_class = UserSerializer

    def get_permissions(self):
        if self.action == 'create':
            return [permissions.AllowAny()]
        return [permissions.IsAuthenticated()]

    @action(detail=False, methods=['get', 'put', 'patch'])
    def me(self, request):
        if request.method in ['PUT', 'PATCH']:
            serializer = self.get_serializer(request.user, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            serializer.save()
            return Response(serializer.data)
            
        user = User.objects.select_related('wallet').get(id=request.user.id)
        serializer = self.get_serializer(user)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def transactions(self, request):
        transactions = Transaction.objects.filter(wallet__user=request.user).order_by('-timestamp')
        serializer = TransactionSerializer(transactions, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['post'])
    def deposit(self, request):
        amount = Decimal(str(request.data.get('amount', 0)))
        if amount <= 0:
            return Response({"detail": "Invalid deposit amount"}, status=status.HTTP_400_BAD_REQUEST)
        
        with transaction.atomic():
            wallet = Wallet.objects.select_for_update().get(user=request.user)
            wallet.balance_usd += amount
            wallet.save()
            
            Transaction.objects.create(
                wallet=wallet,
                amount_usd=amount,
                transaction_type='deposit',
                reference='User Deposit'
            )
        return Response({"detail": f"Successfully deposited ${amount}", "balance_usd": wallet.balance_usd})

class LotteryDrawViewSet(viewsets.ModelViewSet):
    queryset = LotteryDraw.objects.all().order_by('-created_at')
    serializer_class = LotteryDrawSerializer
    
    def get_permissions(self):
        if self.action in ['active_draw', 'list', 'retrieve']:
            return [permissions.AllowAny()]
        return [permissions.IsAdminUser()]

    @action(detail=False, methods=['get'], url_path='active-draw')
    def active_draw(self, request):
        draw = LotteryDraw.objects.filter(is_active=True).first()
        if draw:
            serializer = self.get_serializer(draw)
            return Response(serializer.data)
        return Response({'detail': 'No active draw.'}, status=status.HTTP_404_NOT_FOUND)

class LotteryTicketViewSet(viewsets.ModelViewSet):
    serializer_class = LotteryTicketSerializer
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'purchases'

    def get_queryset(self):
        # Users can only see their own tickets, admins see all
        if self.request.user.role == 'admin':
            return LotteryTicket.objects.all()
        return LotteryTicket.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        user = self.request.user
        ticket_price = Decimal('5.00') # Fixed price: $5.00

        with transaction.atomic():
            wallet = Wallet.objects.select_for_update().get(user=user)
            if wallet.balance_usd < ticket_price:
                raise ValidationError({"detail": "Insufficient balance. Ticket costs $5.00."})
            
            wallet.balance_usd -= ticket_price
            wallet.save()

            Transaction.objects.create(
                wallet=wallet,
                amount_usd=-ticket_price,
                transaction_type='ticket_purchase',
                reference='Lottery Ticket Purchase'
            )
            
            serializer.save(user=user)

class GameScoreViewSet(viewsets.ModelViewSet):
    serializer_class = GameScoreSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return GameScore.objects.all().order_by('-score')

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @action(detail=False, methods=['get'])
    def leaderboard(self, request):
        game_type = request.query_params.get('game_type', 'tetris')
        scores = GameScore.objects.filter(game_type=game_type).order_by('-score')[:10]
        serializer = self.get_serializer(scores, many=True)
        return Response(serializer.data)

class AdminStatsViewSet(viewsets.ViewSet):
    permission_classes = [permissions.IsAdminUser]

    @action(detail=False, methods=['get'])
    def stats(self, request):
        total_users = User.objects.count()
        total_tickets = LotteryTicket.objects.count()
        total_draws = LotteryDraw.objects.count()
        return Response({
            'total_users': total_users,
            'total_tickets': total_tickets,
            'total_draws': total_draws
        })
