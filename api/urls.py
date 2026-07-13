from django.urls import path, include
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from .views import UserViewSet, LotteryDrawViewSet, LotteryTicketViewSet, GameScoreViewSet, AdminStatsViewSet
from .stripe_views import create_checkout_session, stripe_webhook

router = DefaultRouter()
router.register(r'users', UserViewSet, basename='user')
router.register(r'lottery/draws', LotteryDrawViewSet, basename='draw')
router.register(r'lottery/tickets', LotteryTicketViewSet, basename='ticket')
router.register(r'games', GameScoreViewSet, basename='game')
router.register(r'admin', AdminStatsViewSet, basename='admin')

urlpatterns = [
    path('auth/token/', TokenObtainPairView.as_view(), name='token_obtain_pair'),
    path('auth/token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    path('wallet/create-checkout-session/', create_checkout_session, name='create_checkout_session'),
    path('wallet/stripe-webhook/', stripe_webhook, name='stripe_webhook'),
    path('', include(router.urls)),
]
