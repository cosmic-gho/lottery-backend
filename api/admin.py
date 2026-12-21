from django.contrib import admin
from .models import (
    User, LotteryDraw, LotteryTicket, GameScore, Wallet, Transaction,
    VendorProfile, VendorLedgerEntry, VendorPayoutRequest,
)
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
    list_display = ('id', 'title', 'is_active', 'scheduled_draw_at', 'drawn_at', 'draw_type')
    list_filter = ('is_active', 'draw_type')
    readonly_fields = ('server_seed',) # Ensure seed can't be tampered with by admin

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        # Resolves the active draw immediately once winning numbers are provided in Django admin.
        if obj.is_active and obj.winning_numbers:
            resolve_lottery_draw(obj.id)

@admin.register(LotteryTicket)
class LotteryTicketAdmin(admin.ModelAdmin):
    list_display = ('ticket_code', 'user', 'sold_by', 'customer_name', 'draw', 'stake_amount', 'currency', 'is_winner', 'win_amount', 'payout_status')
    list_filter = ('is_vendor_ticket', 'is_winner', 'payout_status', 'draw')
    search_fields = ('ticket_code', 'customer_name', 'customer_phone', 'user__username')

@admin.register(VendorProfile)
class VendorProfileAdmin(admin.ModelAdmin):
    list_display = ('vendor_code', 'shop_name', 'user', 'float_balance_ngn', 'commission_balance_ngn', 'is_active')
    list_filter = ('is_active',)
    search_fields = ('vendor_code', 'shop_name', 'user__username', 'phone')

@admin.register(VendorLedgerEntry)
class VendorLedgerEntryAdmin(admin.ModelAdmin):
    list_display = ('vendor', 'entry_type', 'amount_ngn', 'balance_after_ngn', 'reference', 'created_at')
    list_filter = ('entry_type',)
    search_fields = ('vendor__vendor_code', 'vendor__shop_name', 'reference')

@admin.register(VendorPayoutRequest)
class VendorPayoutRequestAdmin(admin.ModelAdmin):
    list_display = ('ticket', 'customer_name', 'vendor_shop_name_snapshot', 'amount_ngn', 'payout_method', 'status', 'created_at')
    list_filter = ('status', 'payout_method', 'requires_direct_admin_payout')
    search_fields = ('ticket__ticket_code', 'customer_name', 'customer_phone', 'vendor_code_snapshot')

@admin.register(GameScore)
class GameScoreAdmin(admin.ModelAdmin):
    list_display = ('user', 'game_type', 'score', 'created_at')
    list_filter = ('game_type',)
    search_fields = ('user__username',)
