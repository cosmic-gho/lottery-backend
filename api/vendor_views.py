from decimal import Decimal, InvalidOperation
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Sum, Q
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from .models import (
    LotteryDraw,
    LotteryTicket,
    VendorProfile,
    VendorLedgerEntry,
    VendorPayoutRequest,
    VENDOR_CURRENCY,
    VENDOR_MIN_STAKE_NGN,
    VENDOR_FLAT_COMMISSION_NGN,
    VENDOR_BIG_WIN_THRESHOLD_NGN,
    VENDOR_PRIZE_MULTIPLIERS,
)
from .serializers import (
    LotteryDrawSerializer,
    LotteryTicketSerializer,
    VendorProfileSerializer,
    VendorLedgerEntrySerializer,
    VendorPayoutRequestSerializer,
    LOTTERY_PICK_COUNT,
    LOTTERY_NUMBER_MIN,
    LOTTERY_NUMBER_MAX,
)

User = get_user_model()


def _is_admin(user) -> bool:
    return bool(user and user.is_authenticated and (user.is_staff or getattr(user, 'role', None) == 'admin'))


def _get_active_vendor_profile(user):
    if not user or not user.is_authenticated:
        return None
    if getattr(user, 'role', None) not in ('vendor', 'admin') and not user.is_staff:
        return None
    try:
        vp = user.vendor_profile
    except VendorProfile.DoesNotExist:
        return None
    if not vp.is_active:
        return None
    return vp


def _parse_decimal(raw, field_name='amount'):
    try:
        val = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        return None, f'Invalid {field_name}.'
    if not val.is_finite():
        return None, f'Invalid {field_name}.'
    return val.quantize(Decimal('0.01')), None


def _validate_6_of_49(picked_numbers):
    if not isinstance(picked_numbers, list) or len(picked_numbers) != LOTTERY_PICK_COUNT:
        return None, f'Pick exactly {LOTTERY_PICK_COUNT} numbers (1-{LOTTERY_NUMBER_MAX}).'
    try:
        parsed = [int(n) for n in picked_numbers]
    except (TypeError, ValueError):
        return None, 'All picked numbers must be integers.'
    if len(set(parsed)) != LOTTERY_PICK_COUNT:
        return None, 'All 6 picked numbers must be unique.'
    if any(n < LOTTERY_NUMBER_MIN or n > LOTTERY_NUMBER_MAX for n in parsed):
        return None, f'All numbers must be between {LOTTERY_NUMBER_MIN} and {LOTTERY_NUMBER_MAX}.'
    return sorted(parsed), None


# ---------------------------------------------------------------------------
# Vendor POS Endpoints
# ---------------------------------------------------------------------------

@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def vendor_dashboard(request):
    """Summary stats, balances, active draw, recent tickets & ledger for logged-in vendor."""
    vp = _get_active_vendor_profile(request.user)
    if not vp:
        return Response(
            {'detail': 'Active vendor account required. Ask an admin to activate your shop.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    today_start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    vendor_tickets = LotteryTicket.objects.filter(sold_by=request.user, is_vendor_ticket=True)
    today_tickets = vendor_tickets.filter(created_at__gte=today_start)

    today_sales = today_tickets.aggregate(total=Sum('stake_amount'))['total'] or Decimal('0.00')
    total_sales = vendor_tickets.aggregate(total=Sum('stake_amount'))['total'] or Decimal('0.00')
    unclaimed_winners = vendor_tickets.filter(is_winner=True, payout_status='unclaimed').count()
    pending_payouts = VendorPayoutRequest.objects.filter(vendor=vp, status='pending').count()

    active_draw = LotteryDraw.objects.filter(is_active=True).order_by('-created_at').first()
    recent_tickets = vendor_tickets.select_related('draw', 'sold_by', 'sold_by__vendor_profile').order_by('-created_at')[:20]
    recent_ledger = VendorLedgerEntry.objects.filter(vendor=vp).order_by('-created_at')[:20]

    return Response({
        'vendor': VendorProfileSerializer(vp).data,
        'rules': {
            'currency': VENDOR_CURRENCY,
            'min_stake_ngn': str(VENDOR_MIN_STAKE_NGN),
            'commission_per_ticket_ngn': str(vp.commission_per_ticket_ngn),
            'big_win_threshold_ngn': str(VENDOR_BIG_WIN_THRESHOLD_NGN),
            'prize_multipliers': {str(k): str(v) for k, v in VENDOR_PRIZE_MULTIPLIERS.items()},
        },
        'stats': {
            'tickets_sold_today': today_tickets.count(),
            'sales_today_ngn': str(today_sales),
            'total_tickets_sold': vendor_tickets.count(),
            'total_sales_ngn': str(total_sales),
            'unclaimed_winners': unclaimed_winners,
            'pending_payouts': pending_payouts,
        },
        'active_draw': LotteryDrawSerializer(active_draw).data if active_draw else None,
        'recent_tickets': LotteryTicketSerializer(recent_tickets, many=True).data,
        'recent_ledger': VendorLedgerEntrySerializer(recent_ledger, many=True).data,
    })


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def vendor_sell_ticket(request):
    """
    Sell a 6/49 walk-in lottery ticket for cash in NGN.
    - Minimum stake: ₦500.00
    - Debits full stake_amount from the vendor's pre-funded NGN float balance.
    - Credits flat ₦50.00 commission to vendor's commission_balance_ngn.
    - Locks customer_name, numbers, draw, and vendor onto the verifiable ticket.
    """
    vp_check = _get_active_vendor_profile(request.user)
    if not vp_check:
        return Response(
            {'detail': 'Active vendor account required to sell walk-in tickets.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    customer_name = (request.data.get('customer_name') or '').strip()
    customer_phone = (request.data.get('customer_phone') or '').strip()
    draw_id = request.data.get('draw_id') or request.data.get('draw')
    picked_numbers_raw = request.data.get('picked_numbers')
    stake_raw = request.data.get('stake_amount')

    if not customer_name or len(customer_name) < 2:
        return Response({'detail': 'Customer full name is required.'}, status=status.HTTP_400_BAD_REQUEST)

    stake_ngn, err = _parse_decimal(stake_raw, 'stake_amount')
    if err:
        return Response({'detail': err}, status=status.HTTP_400_BAD_REQUEST)
    if stake_ngn < VENDOR_MIN_STAKE_NGN:
        return Response(
            {'detail': f'Minimum stake is ₦{VENDOR_MIN_STAKE_NGN:,.2f} (500 NGN).'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    picked_numbers, num_err = _validate_6_of_49(picked_numbers_raw)
    if num_err:
        return Response({'detail': num_err}, status=status.HTTP_400_BAD_REQUEST)

    with transaction.atomic():
        vp = VendorProfile.objects.select_for_update().get(pk=vp_check.pk)
        if not vp.is_active:
            return Response({'detail': 'Your vendor account is suspended.'}, status=status.HTTP_403_FORBIDDEN)

        if draw_id:
            draw = LotteryDraw.objects.filter(pk=draw_id, is_active=True).first()
        else:
            draw = LotteryDraw.objects.filter(is_active=True).order_by('-created_at').first()

        if not draw:
            return Response(
                {'detail': 'No active 6/49 draw available right now.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if vp.float_balance_ngn < stake_ngn:
            return Response(
                {
                    'detail': (
                        f'Insufficient vendor float balance. '
                        f'Required: ₦{stake_ngn:,.2f}, Available: ₦{vp.float_balance_ngn:,.2f}. '
                        f'Please top up your float.'
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        commission = vp.commission_per_ticket_ngn or VENDOR_FLAT_COMMISSION_NGN
        potential_win = (stake_ngn * VENDOR_PRIZE_MULTIPLIERS[6]).quantize(Decimal('0.01'))

        ticket = LotteryTicket.objects.create(
            user=request.user,
            sold_by=request.user,
            draw=draw,
            picked_numbers=picked_numbers,
            is_vendor_ticket=True,
            customer_name=customer_name,
            customer_phone=customer_phone,
            stake_amount=stake_ngn,
            currency=VENDOR_CURRENCY,
            potential_win_amount=potential_win,
            win_amount=Decimal('0.00'),
            payout_status='none',
        )

        # Debit vendor float for ticket stake
        vp.float_balance_ngn -= stake_ngn
        vp.commission_balance_ngn += commission
        vp.save(update_fields=['float_balance_ngn', 'commission_balance_ngn', 'updated_at'])

        VendorLedgerEntry.objects.create(
            vendor=vp,
            entry_type='ticket_sale_debit',
            amount_ngn=-stake_ngn,
            balance_after_ngn=vp.float_balance_ngn,
            reference=f'6/49 Ticket {ticket.ticket_code} for {customer_name} (Draw #{draw.id})',
            created_by=request.user,
        )

        VendorLedgerEntry.objects.create(
            vendor=vp,
            entry_type='commission_credit',
            amount_ngn=commission,
            balance_after_ngn=vp.commission_balance_ngn,
            reference=f'Commission (₦{commission}) on Ticket {ticket.ticket_code}',
            created_by=request.user,
        )

    ticket = LotteryTicket.objects.select_related('draw', 'sold_by', 'sold_by__vendor_profile').get(pk=ticket.pk)
    return Response({
        'detail': f'Ticket {ticket.ticket_code} generated! ₦{stake_ngn:,.2f} debited from float (+₦{commission:,.2f} commission).',
        'ticket': LotteryTicketSerializer(ticket).data,
        'vendor': VendorProfileSerializer(vp).data,
    }, status=status.HTTP_201_CREATED)


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def vendor_tickets_list(request):
    """List tickets sold by the authenticated vendor with optional search & winner filters."""
    vp = _get_active_vendor_profile(request.user)
    if not vp and not _is_admin(request.user):
        return Response({'detail': 'Vendor access required.'}, status=status.HTTP_403_FORBIDDEN)

    qs = LotteryTicket.objects.filter(is_vendor_ticket=True).select_related(
        'draw', 'sold_by', 'sold_by__vendor_profile'
    ).order_by('-created_at')

    if not _is_admin(request.user):
        qs = qs.filter(sold_by=request.user)

    q = (request.query_params.get('q') or '').strip()
    if q:
        qs = qs.filter(
            Q(ticket_code__icontains=q)
            | Q(customer_name__icontains=q)
            | Q(customer_phone__icontains=q)
        )

    winners_only = request.query_params.get('winners_only')
    if winners_only in ('1', 'true', 'True'):
        qs = qs.filter(is_winner=True)

    payout_status = request.query_params.get('payout_status')
    if payout_status:
        qs = qs.filter(payout_status=payout_status)

    return Response(LotteryTicketSerializer(qs[:100], many=True).data)


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def verify_ticket_by_code(request, ticket_code):
    """
    Public ticket verification endpoint.
    Allows walk-in customers (or vendors scanning a QR code) to verify that a
    physical receipt is genuine, check expected draw time, and see win/payout status.
    """
    code = ticket_code.strip().upper()
    ticket = LotteryTicket.objects.select_related(
        'draw', 'sold_by', 'sold_by__vendor_profile'
    ).filter(ticket_code__iexact=code).first()

    if not ticket:
        return Response(
            {'detail': f'Ticket "{code}" not found. Beware of forged tickets.'},
            status=status.HTTP_404_NOT_FOUND,
        )

    data = LotteryTicketSerializer(ticket).data
    # Attach payout request summary if one exists
    payout_req = getattr(ticket, 'payout_request', None)
    if payout_req:
        data['payout_request_status'] = payout_req.status
        data['payout_request_id'] = payout_req.id
        data['payout_method'] = payout_req.payout_method
    else:
        data['payout_request_status'] = None
        data['payout_request_id'] = None
        data['payout_method'] = None

    # Mask customer phone slightly for public unauthenticated callers
    if not request.user.is_authenticated and data.get('customer_phone'):
        ph = data['customer_phone']
        if len(ph) > 6:
            data['customer_phone'] = f"{ph[:4]}****{ph[-3:]}"

    return Response(data)


@api_view(['GET', 'POST'])
@permission_classes([permissions.IsAuthenticated])
def vendor_payout_requests(request):
    """
    GET: List payout requests submitted by this vendor.
    POST: Submit a payout request for a winning walk-in ticket.
      - Captures customer details (customer_name locked from ticket) + vendor snapshot.
      - Enforces ₦50,000 threshold: wins >= ₦50,000 MUST be paid via direct bank
        transfer to the customer and reviewed by Admin.
    """
    vp = _get_active_vendor_profile(request.user)
    if not vp and not _is_admin(request.user):
        return Response({'detail': 'Active vendor account required.'}, status=status.HTTP_403_FORBIDDEN)

    if request.method == 'GET':
        qs = VendorPayoutRequest.objects.select_related('ticket', 'ticket__draw', 'vendor', 'reviewed_by')
        if not _is_admin(request.user):
            qs = qs.filter(vendor=vp)
        return Response(VendorPayoutRequestSerializer(qs[:100], many=True).data)

    # POST: create (or resubmit if previously rejected)
    ticket_code = (request.data.get('ticket_code') or '').strip().upper()
    ticket_id = request.data.get('ticket_id') or request.data.get('ticket')
    customer_phone = (request.data.get('customer_phone') or '').strip()
    customer_id_type = (request.data.get('customer_id_type') or '').strip()
    customer_id_number = (request.data.get('customer_id_number') or '').strip()
    payout_method = (request.data.get('payout_method') or 'bank_transfer_to_customer').strip()
    bank_name = (request.data.get('bank_name') or '').strip()
    account_number = (request.data.get('account_number') or '').strip()
    account_name = (request.data.get('account_name') or '').strip()
    notes = (request.data.get('notes') or '').strip()

    if not ticket_code and not ticket_id:
        return Response({'detail': 'ticket_code or ticket_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

    with transaction.atomic():
        if ticket_code:
            ticket = LotteryTicket.objects.select_for_update(of=('self',)).select_related(
                'draw', 'sold_by', 'sold_by__vendor_profile'
            ).filter(ticket_code__iexact=ticket_code).first()
        else:
            ticket = LotteryTicket.objects.select_for_update(of=('self',)).select_related(
                'draw', 'sold_by', 'sold_by__vendor_profile'
            ).filter(pk=ticket_id).first()

        if not ticket or not ticket.is_vendor_ticket:
            return Response({'detail': 'Walk-in vendor ticket not found.'}, status=status.HTTP_404_NOT_FOUND)

        if not _is_admin(request.user) and ticket.sold_by_id != request.user.id:
            return Response(
                {'detail': 'You can only request payouts for tickets sold by your shop.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        if ticket.draw.is_active:
            return Response(
                {'detail': 'This draw has not closed yet. Payout can only be requested after draw resolution.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not ticket.is_winner or ticket.win_amount <= 0:
            return Response({'detail': 'This ticket is not a winning ticket.'}, status=status.HTTP_400_BAD_REQUEST)

        if ticket.payout_status in ('requested', 'approved', 'paid'):
            return Response(
                {'detail': f'A payout has already been {ticket.payout_status} for ticket {ticket.ticket_code}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        seller_user = ticket.sold_by
        seller_vp = getattr(seller_user, 'vendor_profile', None) or vp
        if not seller_vp:
            return Response({'detail': 'Selling vendor profile not found.'}, status=status.HTTP_400_BAD_REQUEST)

        win_ngn = ticket.win_amount
        is_big_win = win_ngn >= VENDOR_BIG_WIN_THRESHOLD_NGN

        if payout_method not in ('bank_transfer_to_customer', 'cash_via_vendor'):
            return Response({'detail': 'Invalid payout_method.'}, status=status.HTTP_400_BAD_REQUEST)

        if is_big_win and payout_method != 'bank_transfer_to_customer':
            return Response(
                {
                    'detail': (
                        f'Wins of ₦{VENDOR_BIG_WIN_THRESHOLD_NGN:,.0f} and above require direct bank transfer '
                        f'to the customer approved by Admin.'
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        final_customer_phone = customer_phone or ticket.customer_phone
        if not final_customer_phone:
            return Response({'detail': 'Customer phone number is required for payout verification.'}, status=status.HTTP_400_BAD_REQUEST)

        if payout_method == 'bank_transfer_to_customer':
            if not (bank_name and account_number and account_name):
                return Response(
                    {'detail': 'Customer Bank Name, Account Number, and Account Name are required for bank transfer payouts.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        seller_full_name = (
            f"{seller_user.first_name} {seller_user.last_name}".strip() or seller_user.username
            if seller_user else seller_vp.shop_name
        )

        # Handle resubmission after a previous rejection cleanly
        existing = VendorPayoutRequest.objects.filter(ticket=ticket).first()
        if existing:
            if existing.status != 'rejected':
                return Response({'detail': 'Payout request already exists for this ticket.'}, status=status.HTTP_400_BAD_REQUEST)
            existing.customer_phone = final_customer_phone
            existing.customer_id_type = customer_id_type
            existing.customer_id_number = customer_id_number
            existing.payout_method = payout_method
            existing.bank_name = bank_name
            existing.account_number = account_number
            existing.account_name = account_name
            existing.notes = notes
            existing.requires_direct_admin_payout = is_big_win
            existing.status = 'pending'
            existing.admin_notes = ''
            existing.reviewed_by = None
            existing.reviewed_at = None
            existing.save()
            payout_req = existing
        else:
            payout_req = VendorPayoutRequest.objects.create(
                ticket=ticket,
                vendor=seller_vp,
                requested_by=request.user,
                customer_name=ticket.customer_name or 'Walk-in Customer',
                customer_phone=final_customer_phone,
                customer_id_type=customer_id_type,
                customer_id_number=customer_id_number,
                payout_method=payout_method,
                bank_name=bank_name,
                account_number=account_number,
                account_name=account_name,
                amount_ngn=win_ngn,
                currency=ticket.currency or VENDOR_CURRENCY,
                requires_direct_admin_payout=is_big_win,
                notes=notes,
                vendor_code_snapshot=seller_vp.vendor_code,
                vendor_shop_name_snapshot=seller_vp.shop_name,
                vendor_name_snapshot=seller_full_name,
                vendor_phone_snapshot=seller_vp.phone or (seller_user.phone if seller_user else ''),
                status='pending',
            )

        ticket.payout_status = 'requested'
        ticket.save(update_fields=['payout_status'])

    return Response(
        {
            'detail': f'Payout request submitted for {ticket.ticket_code} (₦{win_ngn:,.2f}). Awaiting admin approval.',
            'payout_request': VendorPayoutRequestSerializer(payout_req).data,
        },
        status=status.HTTP_201_CREATED,
    )


# ---------------------------------------------------------------------------
# Admin Vendor & Payout Management Endpoints
# ---------------------------------------------------------------------------

@api_view(['GET', 'POST'])
@permission_classes([permissions.IsAdminUser])
def admin_vendors_list_or_create(request):
    """
    GET: List all registered vendor shops and their float/commission balances.
    POST: Register/promote an existing user to Vendor with shop details and optional initial NGN float.
    """
    if request.method == 'GET':
        vendors = VendorProfile.objects.select_related('user').order_by('-created_at')
        return Response(VendorProfileSerializer(vendors, many=True).data)

    user_id = request.data.get('user_id')
    shop_name = (request.data.get('shop_name') or '').strip()
    shop_address = (request.data.get('shop_address') or '').strip()
    phone = (request.data.get('phone') or '').strip()
    initial_float_raw = request.data.get('initial_float_ngn', '0')
    commission_raw = request.data.get('commission_per_ticket_ngn', str(VENDOR_FLAT_COMMISSION_NGN))

    if not user_id or not shop_name:
        return Response({'detail': 'user_id and shop_name are required.'}, status=status.HTTP_400_BAD_REQUEST)

    initial_float, err1 = _parse_decimal(initial_float_raw, 'initial_float_ngn')
    if err1 or initial_float < 0:
        return Response({'detail': 'initial_float_ngn must be a non-negative number.'}, status=status.HTTP_400_BAD_REQUEST)

    commission_per_ticket, err2 = _parse_decimal(commission_raw, 'commission_per_ticket_ngn')
    if err2 or commission_per_ticket < 0:
        return Response({'detail': 'commission_per_ticket_ngn must be a non-negative number.'}, status=status.HTTP_400_BAD_REQUEST)

    target_user = User.objects.filter(pk=user_id).first()
    if not target_user:
        return Response({'detail': 'User not found.'}, status=status.HTTP_404_NOT_FOUND)

    with transaction.atomic():
        if target_user.role != 'admin':
            target_user.role = 'vendor'
            target_user.save(update_fields=['role'])

        vp, created = VendorProfile.objects.get_or_create(
            user=target_user,
            defaults={
                'shop_name': shop_name,
                'shop_address': shop_address,
                'phone': phone or target_user.phone,
                'commission_per_ticket_ngn': commission_per_ticket,
                'is_active': True,
            },
        )
        if not created:
            vp.shop_name = shop_name
            vp.shop_address = shop_address
            if phone:
                vp.phone = phone
            vp.commission_per_ticket_ngn = commission_per_ticket
            vp.is_active = True
            vp.save()

        if initial_float > 0:
            vp = VendorProfile.objects.select_for_update().get(pk=vp.pk)
            vp.float_balance_ngn += initial_float
            vp.save(update_fields=['float_balance_ngn', 'updated_at'])
            VendorLedgerEntry.objects.create(
                vendor=vp,
                entry_type='float_topup',
                amount_ngn=initial_float,
                balance_after_ngn=vp.float_balance_ngn,
                reference=f'Initial vendor float funded by {request.user.username}',
                created_by=request.user,
            )

    return Response(VendorProfileSerializer(vp).data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([permissions.IsAdminUser])
def admin_fund_vendor_float(request, vendor_id):
    """Admin credits a vendor's NGN float balance when they deposit cash/bank transfer to HQ."""
    amount_ngn, err = _parse_decimal(request.data.get('amount_ngn'), 'amount_ngn')
    if err or amount_ngn <= 0:
        return Response({'detail': 'amount_ngn must be greater than 0.'}, status=status.HTTP_400_BAD_REQUEST)

    reference = (request.data.get('reference') or '').strip() or f'Float top-up by {request.user.username}'

    with transaction.atomic():
        vp = VendorProfile.objects.select_for_update().filter(pk=vendor_id).first()
        if not vp:
            return Response({'detail': 'Vendor not found.'}, status=status.HTTP_404_NOT_FOUND)

        vp.float_balance_ngn += amount_ngn
        vp.save(update_fields=['float_balance_ngn', 'updated_at'])

        entry = VendorLedgerEntry.objects.create(
            vendor=vp,
            entry_type='float_topup',
            amount_ngn=amount_ngn,
            balance_after_ngn=vp.float_balance_ngn,
            reference=reference,
            created_by=request.user,
        )

    return Response({
        'detail': f'Funded ₦{amount_ngn:,.2f} to {vp.shop_name} ({vp.vendor_code}).',
        'vendor': VendorProfileSerializer(vp).data,
        'ledger_entry': VendorLedgerEntrySerializer(entry).data,
    })


@api_view(['POST'])
@permission_classes([permissions.IsAdminUser])
def admin_toggle_vendor_active(request, vendor_id):
    """Admin activates or suspends a vendor shop."""
    vp = VendorProfile.objects.filter(pk=vendor_id).first()
    if not vp:
        return Response({'detail': 'Vendor not found.'}, status=status.HTTP_404_NOT_FOUND)
    vp.is_active = not vp.is_active
    vp.save(update_fields=['is_active', 'updated_at'])
    return Response(VendorProfileSerializer(vp).data)


@api_view(['GET'])
@permission_classes([permissions.IsAdminUser])
def admin_payout_requests_list(request):
    """Admin queue of all vendor payout requests (includes Customer + Vendor + Ticket details)."""
    qs = VendorPayoutRequest.objects.select_related(
        'ticket', 'ticket__draw', 'vendor', 'reviewed_by'
    ).order_by('-created_at')

    status_filter = request.query_params.get('status')
    if status_filter and status_filter != 'all':
        qs = qs.filter(status=status_filter)

    return Response(VendorPayoutRequestSerializer(qs[:200], many=True).data)


@api_view(['POST'])
@permission_classes([permissions.IsAdminUser])
def admin_process_payout_request(request, request_id):
    """
    Admin approves, marks paid, or rejects a vendor payout request.
    If action == 'paid' and payout_method == 'cash_via_vendor' and reimburse_vendor_float=True,
    the vendor's NGN float is automatically reimbursed inside the same atomic transaction.
    """
    action_type = (request.data.get('action') or '').strip().lower()
    if action_type not in ('approve', 'paid', 'reject'):
        return Response({'detail': "action must be 'approve', 'paid', or 'reject'."}, status=status.HTTP_400_BAD_REQUEST)

    payment_reference = (request.data.get('payment_reference') or '').strip()
    admin_notes = (request.data.get('admin_notes') or '').strip()
    reimburse_vendor_float = bool(request.data.get('reimburse_vendor_float', False))

    with transaction.atomic():
        pr = VendorPayoutRequest.objects.select_for_update(of=('self',)).select_related('ticket', 'vendor').filter(pk=request_id).first()
        if not pr:
            return Response({'detail': 'Payout request not found.'}, status=status.HTTP_404_NOT_FOUND)

        if pr.status == 'paid':
            return Response({'detail': 'This payout request has already been marked as PAID.'}, status=status.HTTP_400_BAD_REQUEST)

        ticket = LotteryTicket.objects.select_for_update().get(pk=pr.ticket_id)

        if action_type == 'approve':
            pr.status = 'approved'
            ticket.payout_status = 'approved'
        elif action_type == 'paid':
            pr.status = 'paid'
            ticket.payout_status = 'paid'
            if payment_reference:
                pr.payment_reference = payment_reference

            # Optional reimbursement to vendor float for small cash-at-shop wins (< ₦50,000)
            if (
                reimburse_vendor_float
                and pr.payout_method == 'cash_via_vendor'
                and not pr.requires_direct_admin_payout
                and not pr.reimbursed_to_vendor_float
            ):
                vp = VendorProfile.objects.select_for_update().get(pk=pr.vendor_id)
                vp.float_balance_ngn += pr.amount_ngn
                vp.save(update_fields=['float_balance_ngn', 'updated_at'])
                VendorLedgerEntry.objects.create(
                    vendor=vp,
                    entry_type='payout_reimbursement',
                    amount_ngn=pr.amount_ngn,
                    balance_after_ngn=vp.float_balance_ngn,
                    reference=f'Cash payout reimbursement for winning ticket {ticket.ticket_code}',
                    created_by=request.user,
                )
                pr.reimbursed_to_vendor_float = True
        elif action_type == 'reject':
            pr.status = 'rejected'
            ticket.payout_status = 'rejected'

        if admin_notes:
            pr.admin_notes = admin_notes
        pr.reviewed_by = request.user
        pr.reviewed_at = timezone.now()
        pr.save()
        ticket.save(update_fields=['payout_status'])

    return Response({
        'detail': f'Payout request for {ticket.ticket_code} updated to {pr.status.upper()}.',
        'payout_request': VendorPayoutRequestSerializer(pr).data,
    })
