from django.contrib import admin
from .models import User, LotteryDraw, LotteryTicket, GameScore, Wallet, Transaction
from .tasks import resolve_lottery_draw

@admin.register(User)
class UserAdmin(admin.ModelAdmin):
    list_display = ('username', 'email', 'role', 'phone', 'country')
    search_fields = ('username', 'email', 'phone')

@admin.register(Wallet)
class WalletAdmin(admin.ModelAdmin):
    list_display = ('user', 'balance_usd')
    search_fields = ('user__username',)

@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin):
    list_display = ('wallet', 'amount_usd', 'transaction_type', 'timestamp')
    list_filter = ('transaction_type',)
    search_fields = ('wallet__user__username',)

@admin.register(LotteryDraw)
class LotteryDrawAdmin(admin.ModelAdmin):
    list_display = ('id', 'is_active', 'drawn_at', 'draw_type')
    list_filter = ('is_active', 'draw_type')
    readonly_fields = ('server_seed',) # Ensure seed can't be tampered with by admin

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        # Resolves the active draw immediately once winning numbers are provided in Django admin.
        if obj.is_active and obj.winning_numbers:
            resolve_lottery_draw(obj.id)

@admin.register(LotteryTicket)
class LotteryTicketAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'draw', 'is_winner', 'matched_count')
    list_filter = ('is_winner', 'draw')
    search_fields = ('user__username',)

@admin.register(GameScore)
class GameScoreAdmin(admin.ModelAdmin):
    list_display = ('user', 'game_type', 'score', 'created_at')
    list_filter = ('game_type',)
    search_fields = ('user__username',)
