from django.urls import path, include
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import TokenRefreshView
from .views import (
    UserViewSet, LotteryDrawViewSet, LotteryTicketViewSet,
    GameScoreViewSet, AdminStatsViewSet, CoinbaseDepositViewSet,
    CryptoDepositViewSet, CustomTokenObtainPairView, coinbase_webhook
)
from .stripe_views import create_checkout_session, stripe_webhook
from . import game_views

router = DefaultRouter()
router.register(r'users', UserViewSet, basename='user')
router.register(r'lottery/draws', LotteryDrawViewSet, basename='draw')
router.register(r'lottery/tickets', LotteryTicketViewSet, basename='ticket')
router.register(r'games', GameScoreViewSet, basename='game')
router.register(r'admin', AdminStatsViewSet, basename='admin')
router.register(r'wallet/coinbase', CoinbaseDepositViewSet, basename='coinbase_deposit')
router.register(r'wallet/crypto', CryptoDepositViewSet, basename='crypto_deposit')

urlpatterns = [
    path('auth/token/', CustomTokenObtainPairView.as_view(), name='token_obtain_pair'),
    path('auth/token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    path('wallet/create-checkout-session/', create_checkout_session, name='create_checkout_session'),
    path('wallet/stripe-webhook/', stripe_webhook, name='stripe_webhook'),
    path('wallet/coinbase-webhook/', coinbase_webhook, name='coinbase_webhook'),

    # Server-authoritative casino endpoints (outcomes + payouts decided server-side)
    path('games/dice/play/', game_views.dice_play, name='dice_play'),
    path('games/wheel/play/', game_views.wheel_play, name='wheel_play'),
    path('games/mines/start/', game_views.mines_start, name='mines_start'),
    path('games/mines/reveal/', game_views.mines_reveal, name='mines_reveal'),
    path('games/mines/cashout/', game_views.mines_cashout, name='mines_cashout'),
    path('games/aviator/bet/', game_views.aviator_bet, name='aviator_bet'),
    path('games/aviator/cashout/', game_views.aviator_cashout, name='aviator_cashout'),

    path('', include(router.urls)),
]
