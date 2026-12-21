from django.urls import path, include
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import TokenRefreshView
from .views import (
    UserViewSet, LotteryDrawViewSet, LotteryTicketViewSet,
    GameScoreViewSet, AdminStatsViewSet, CoinbaseDepositViewSet,
    CryptoDepositViewSet, CustomTokenObtainPairView, coinbase_webhook
)
from .stripe_views import create_checkout_session, stripe_webhook
from . import game_views, vendor_views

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

    # Local Vendor POS & Walk-In Ticket endpoints (NGN, 6/49, ₦50 flat commission)
    path('vendor/dashboard/', vendor_views.vendor_dashboard, name='vendor_dashboard'),
    path('vendor/sell-ticket/', vendor_views.vendor_sell_ticket, name='vendor_sell_ticket'),
    path('vendor/tickets/', vendor_views.vendor_tickets_list, name='vendor_tickets_list'),
    path('vendor/payout-requests/', vendor_views.vendor_payout_requests, name='vendor_payout_requests'),
    path('tickets/verify/<str:ticket_code>/', vendor_views.verify_ticket_by_code, name='verify_ticket_by_code'),

    # Admin Vendor & Payout management endpoints
    path('admin/vendors/', vendor_views.admin_vendors_list_or_create, name='admin_vendors'),
    path('admin/vendors/<int:vendor_id>/fund-float/', vendor_views.admin_fund_vendor_float, name='admin_fund_vendor_float'),
    path('admin/vendors/<int:vendor_id>/toggle-active/', vendor_views.admin_toggle_vendor_active, name='admin_toggle_vendor_active'),
    path('admin/payout-requests/', vendor_views.admin_payout_requests_list, name='admin_payout_requests'),
    path('admin/payout-requests/<int:request_id>/process/', vendor_views.admin_process_payout_request, name='admin_process_payout_request'),

    path('', include(router.urls)),
]
