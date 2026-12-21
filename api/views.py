from rest_framework import viewsets, permissions, status
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.response import Response
from rest_framework_simplejwt.views import TokenObtainPairView
from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.utils.http import urlsafe_base64_encode, urlsafe_base64_decode
from django.utils.encoding import force_bytes, force_str
from django.core.mail import send_mail
from django.db import transaction
from django.conf import settings
from decimal import Decimal, InvalidOperation
from rest_framework.exceptions import ValidationError, PermissionDenied
from rest_framework.throttling import ScopedRateThrottle
from .models import LotteryDraw, LotteryTicket, GameScore, Wallet, Transaction, CryptoDeposit, VendorProfile, VendorPayoutRequest
from .serializers import (
    UserSerializer, LotteryDrawSerializer, LotteryTicketSerializer, 
    GameScoreSerializer, TransactionSerializer, CryptoDepositSerializer,
    CustomTokenObtainPairSerializer
)
from .coinbase_commerce import create_charge, verify_webhook_signature, handle_webhook_event
from . import crypto_service, crypto_deposits

User = get_user_model()

class CustomTokenObtainPairView(TokenObtainPairView):
    serializer_class = CustomTokenObtainPairSerializer


class UserViewSet(viewsets.ModelViewSet):
    serializer_class = UserSerializer

    def get_permissions(self):
        if self.action in ('create', 'password_reset', 'password_reset_confirm'):
            return [permissions.AllowAny()]
        if self.action in ('promote', 'list'):
            return [permissions.IsAdminUser()]
        return [permissions.IsAuthenticated()]

    def get_queryset(self):
        # SECURITY: a regular user may only ever address their own record.
        # Without this, /users/, /users/<id>/ (GET/PATCH/DELETE) leaked and let
        # anyone edit or delete any account (IDOR + privilege escalation).
        user = self.request.user
        if not user.is_authenticated:
            return User.objects.none()
        if user.is_staff or getattr(user, 'role', None) == 'admin':
            return User.objects.all()
        return User.objects.filter(id=user.id)

    @action(detail=False, methods=['get', 'put', 'patch'])
    def me(self, request):
        if request.method in ['PUT', 'PATCH']:
            serializer = self.get_serializer(request.user, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            serializer.save()
            return Response(serializer.data)

        user = User.objects.select_related('wallet', 'vendor_profile').get(id=request.user.id)
        serializer = self.get_serializer(user)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def transactions(self, request):
        transactions = Transaction.objects.filter(wallet__user=request.user).order_by('-timestamp')
        serializer = TransactionSerializer(transactions, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAdminUser])
    def promote(self, request, pk=None):
        """Admin-only role change. Replaces the client-side promoteToAdmin PATCH."""
        target = self.get_object()
        new_role = request.data.get('role', 'admin')
        if new_role not in ('admin', 'vendor', 'user'):
            return Response({'detail': "role must be 'admin', 'vendor', or 'user'."}, status=status.HTTP_400_BAD_REQUEST)
        target.role = new_role
        target.is_staff = (new_role == 'admin')
        target.save(update_fields=['role', 'is_staff'])
        if new_role == 'vendor':
            shop_name = (request.data.get('shop_name') or '').strip() or f"{target.first_name or target.username}'s Shop"
            VendorProfile.objects.get_or_create(
                user=target,
                defaults={'shop_name': shop_name, 'phone': target.phone, 'is_active': True},
            )
        return Response(UserSerializer(target).data)

    @action(detail=False, methods=['post'])
    def withdraw(self, request):
        try:
            amount = Decimal(str(request.data.get('amount', 0)))
        except (InvalidOperation, TypeError, ValueError):
            return Response({"detail": "Invalid withdrawal amount"}, status=status.HTTP_400_BAD_REQUEST)
        payout_method = request.data.get('payout_method', 'Bank Transfer')
        if amount <= 0:
            return Response({"detail": "Invalid withdrawal amount"}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            wallet = Wallet.objects.select_for_update().get(user=request.user)
            if wallet.balance_usd < amount:
                return Response({"detail": "Insufficient wallet balance for withdrawal"}, status=status.HTTP_400_BAD_REQUEST)

            wallet.balance_usd -= amount
            wallet.save()

            Transaction.objects.create(
                wallet=wallet,
                amount_usd=-amount,
                transaction_type='withdrawal',
                reference=f'Withdrawal via {payout_method}'
            )
        return Response({"detail": f"Successfully requested withdrawal of ${amount}", "balance_usd": wallet.balance_usd})

    @action(detail=False, methods=['post'], permission_classes=[permissions.AllowAny])
    def password_reset(self, request):
        """
        Step 1 of a secure reset: e-mail a signed, expiring token to the address
        on file. Always responds identically whether or not the account exists,
        so it cannot be used to enumerate users, and it NEVER changes a password
        (that only happens in password_reset_confirm with a valid token).
        """
        email = request.data.get('email')
        if not email:
            return Response({"detail": "Email is required"}, status=status.HTTP_400_BAD_REQUEST)

        user = User.objects.filter(email__iexact=email).first()
        if user:
            uid = urlsafe_base64_encode(force_bytes(user.pk))
            token = default_token_generator.make_token(user)
            reset_link = f"{getattr(settings, 'FRONTEND_URL', '')}/reset-password?uid={uid}&token={token}"
            try:
                send_mail(
                    subject="Reset your password",
                    message=f"Use this link to reset your password: {reset_link}",
                    from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', None),
                    recipient_list=[user.email],
                    fail_silently=True,
                )
            except Exception:
                pass
        return Response({"detail": "If an account with that email exists, a reset link has been sent."})

    @action(detail=False, methods=['post'], url_path='password-reset-confirm', permission_classes=[permissions.AllowAny])
    def password_reset_confirm(self, request):
        """Step 2: verify uid+token, then set the new password."""
        uidb64 = request.data.get('uid')
        token = request.data.get('token')
        new_password = request.data.get('new_password')
        if not (uidb64 and token and new_password):
            return Response({"detail": "uid, token and new_password are required."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            uid = force_str(urlsafe_base64_decode(uidb64))
            user = User.objects.get(pk=uid)
        except (TypeError, ValueError, OverflowError, User.DoesNotExist):
            return Response({"detail": "Invalid or expired reset link."}, status=status.HTTP_400_BAD_REQUEST)

        if not default_token_generator.check_token(user, token):
            return Response({"detail": "Invalid or expired reset link."}, status=status.HTTP_400_BAD_REQUEST)

        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError as DjangoValidationError
        try:
            validate_password(new_password, user)
        except DjangoValidationError as exc:
            return Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)

        user.set_password(new_password)
        user.save(update_fields=['password'])
        return Response({"detail": "Password reset successfully. You can now log in."})

class LotteryDrawViewSet(viewsets.ModelViewSet):
    queryset = LotteryDraw.objects.all().order_by('-created_at')
    serializer_class = LotteryDrawSerializer

    def get_permissions(self):
        if self.action in ['active_draw', 'list', 'retrieve']:
            return [permissions.AllowAny()]
        return [permissions.IsAdminUser()]

    def perform_create(self, serializer):
        # Stamp the creator; the model.save() commits server_seed + its hash.
        serializer.save(created_by=self.request.user)

    @action(detail=False, methods=['get'], url_path='active-draw')
    def active_draw(self, request):
        draw = LotteryDraw.objects.filter(is_active=True).first()
        if draw:
            serializer = self.get_serializer(draw)
            return Response(serializer.data)
        return Response({'detail': 'No active draw.'}, status=status.HTTP_404_NOT_FOUND)

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAdminUser])
    def resolve(self, request, pk=None):
        """
        Admin-only settlement. The server generates provably-fair winning numbers
        (for auto draws), pays winners atomically, and closes the draw. The
        client can NEVER supply winning numbers or force a draw closed — that was
        the P0 tampering hole in the old client-driven PATCH.
        """
        from .tasks import resolve_lottery_draw
        draw = self.get_object()
        if not draw.is_active:
            return Response({'detail': 'Draw is already resolved.'}, status=status.HTTP_400_BAD_REQUEST)

        # A manual draw may have its real-world winning numbers supplied here by
        # the admin; auto draws ignore any client-provided numbers entirely.
        if draw.draw_type == 'manual':
            numbers = request.data.get('winning_numbers')
            if numbers is not None:
                # Reuse the serializer's field validation (count/range/uniqueness).
                validated = self.get_serializer().validate_winning_numbers(numbers)
                draw.winning_numbers = validated
                draw.save(update_fields=['winning_numbers'])

        result = resolve_lottery_draw(draw.id)
        draw.refresh_from_db()
        data = self.get_serializer(draw).data
        data['result'] = result
        return Response(data)

class LotteryTicketViewSet(viewsets.ModelViewSet):
    serializer_class = LotteryTicketSerializer
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'purchases'

    def get_queryset(self):
        # Users can only see their own tickets, admins see all
        user = self.request.user
        if user.is_staff or getattr(user, 'role', None) == 'admin':
            return LotteryTicket.objects.select_related('draw', 'user').all()
        return LotteryTicket.objects.select_related('draw', 'user').filter(user=user)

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
        qs = GameScore.objects.all().order_by('-score')
        mine = self.request.query_params.get('mine')
        if mine in ('1', 'true', 'True'):
            qs = qs.filter(user=self.request.user)
        game_type = self.request.query_params.get('game_type')
        if game_type:
            qs = qs.filter(game_type=game_type)
        return qs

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
        total_vendors = VendorProfile.objects.filter(is_active=True).count()
        pending_payouts = VendorPayoutRequest.objects.filter(status='pending').count()
        active_draw = LotteryDraw.objects.filter(is_active=True).order_by('-created_at').first()
        return Response({
            'total_users': total_users,
            'total_tickets': total_tickets,
            'total_draws': total_draws,
            'total_vendors': total_vendors,
            'pending_payouts': pending_payouts,
            'active_draw': LotteryDrawSerializer(active_draw).data if active_draw else None,
        })


# Self-custody crypto deposits (USDT-TRC20)

class CryptoDepositViewSet(viewsets.ViewSet):
    """
    Watch-only crypto deposits. The server hands each user a unique Tron address
    derived from a public xpub (no private keys server-side) and a Celery task
    credits the wallet once an inbound USDT-TRC20 transfer is confirmed on-chain.
    Wallet balance is NEVER changed by this endpoint — only by the scanner.
    """
    permission_classes = [permissions.IsAuthenticated]

    @action(detail=False, methods=['get', 'post'], url_path='deposit-address')
    def deposit_address(self, request):
        """Return (assigning on first use) this user's USDT-TRC20 deposit address."""
        if not crypto_deposits.is_crypto_configured():
            return Response(
                {'detail': 'Crypto deposits are not available right now.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        try:
            addr = crypto_service.assign_deposit_address(request.user)
        except crypto_deposits.CryptoConfigError:
            return Response(
                {'detail': 'Crypto deposits are not available right now.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response({
            'address': addr.address,
            'asset': addr.asset,
            'network': 'Tron (TRC-20)',
            'min_deposit_usd': str(crypto_deposits.get_min_deposit_usd()),
            'confirmations_required': crypto_deposits.get_min_confirmations(),
        })

    @action(detail=False, methods=['get'])
    def deposits(self, request):
        """List this user's crypto deposits (newest first) for status polling."""
        qs = CryptoDeposit.objects.filter(user=request.user).order_by('-created_at')[:50]
        return Response(CryptoDepositSerializer(qs, many=True).data)


# Coinbase Commerce Integration

class CoinbaseDepositViewSet(viewsets.ViewSet):
    """Handle Coinbase Commerce deposits"""
    permission_classes = [permissions.IsAuthenticated]
    
    @action(detail=False, methods=['post'])
    def create_charge(self, request):
        """Create a new deposit charge"""
        amount = request.data.get('amount')
        if not amount:
            return Response(
                {'error': 'Amount is required'}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            amount_decimal = Decimal(str(amount))
            if amount_decimal <= 0:
                raise ValueError
        except (ValueError, TypeError):
            return Response(
                {'error': 'Invalid amount'}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Create charge via Coinbase Commerce
        result = create_charge(
            amount_usd=amount_decimal,
            user=request.user,
            description=f"Deposit ${amount_decimal} to Lottery Wallet"
        )
        
        if 'error' in result:
            return Response(
                {'error': result['error']}, 
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
        
        # Extract hosted URL and charge code
        charge_data = result.get('data', {})
        hosted_url = charge_data.get('hosted_url')
        charge_code = charge_data.get('code')
        
        return Response({
            'hosted_url': hosted_url,
            'charge_code': charge_code,
            'amount_usd': str(amount_decimal)
        })
    
    @action(detail=False, methods=['get'])
    def check_status(self, request):
        """Check the status of a charge"""
        from .coinbase_commerce import get_charge_status
        
        charge_code = request.query_params.get('charge_code')
        if not charge_code:
            return Response(
                {'error': 'charge_code is required'}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        result = get_charge_status(charge_code)
        
        if 'error' in result:
            return Response(
                {'error': result['error']}, 
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
        
        return Response(result)


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def coinbase_webhook(request):
    """
    Handle Coinbase Commerce webhooks.
    This endpoint receives payment confirmations.
    """
    # Get the raw request body
    payload = request.body
    
    # Get signature from header
    signature = request.headers.get('X-CC-Webhook-Signature', '')
    
    # Verify webhook signature
    if not verify_webhook_signature(payload, signature):
        return Response(
            {'error': 'Invalid signature'}, 
            status=status.HTTP_401_UNAUTHORIZED
        )
    
    # Parse the event data
    try:
        event_data = request.data
    except Exception:
        return Response(
            {'error': 'Invalid JSON'}, 
            status=status.HTTP_400_BAD_REQUEST
        )
    
    # Process the webhook event
    result = handle_webhook_event(event_data)
    
    if 'error' in result:
        return Response(result, status=status.HTTP_400_BAD_REQUEST)
    
    return Response(result, status=status.HTTP_200_OK)
