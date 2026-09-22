import requests
import hmac
import hashlib
from decimal import Decimal
from django.conf import settings
from django.db import transaction
from .models import Wallet, Transaction

COINBASE_API_KEY = getattr(settings, 'COINBASE_COMMERCE_API_KEY', '')
COINBASE_WEBHOOK_SECRET = getattr(settings, 'COINBASE_COMMERCE_WEBHOOK_SECRET', '')


def create_charge(amount_usd, user, description="Deposit"):
    """
    Create a Coinbase Commerce charge for a deposit.
    Returns the charge data including checkout URL and charge code.
    """
    if not COINBASE_API_KEY:
        return {'error': 'Coinbase API key not configured'}
    
    url = "https://api.commerce.coinbase.com/charges"
    
    payload = {
        "name": "Lottery Platform Deposit",
        "description": description,
        "local_price": {
            "amount": str(amount_usd),
            "currency": "USD"
        },
        "pricing_type": "fixed_price",
        "metadata": {
            "user_id": str(user.id),
            "username": user.username,
            "deposit_amount": str(amount_usd)
        },
        "redirect_url": f"{getattr(settings, 'FRONTEND_URL', 'http://localhost:3000')}/wallet?status=success",
        "cancel_url": f"{getattr(settings, 'FRONTEND_URL', 'http://localhost:3000')}/wallet?status=cancelled"
    }
    
    headers = {
        "X-CC-Api-Key": COINBASE_API_KEY,
        "X-CC-Version": "2018-03-22",
        "Content-Type": "application/json"
    }
    
    try:
        response = requests.post(url, json=payload, headers=headers, timeout=30)
        response.raise_for_status()
        return response.json()
    except requests.exceptions.RequestException as e:
        return {'error': f'Request failed: {str(e)}'}


def verify_webhook_signature(payload, signature):
    """
    Verify the webhook signature from Coinbase.
    """
    if not COINBASE_WEBHOOK_SECRET:
        return False
    
    expected_signature = hmac.new(
        COINBASE_WEBHOOK_SECRET.encode('utf-8'),
        payload,
        hashlib.sha256
    ).hexdigest()
    
    return hmac.compare_digest(expected_signature, signature)


def handle_webhook_event(event_data):
    """
    Process Coinbase Commerce webhook events.
    Handles charge:confirmed to credit user wallet.
    """
    event_type = event_data.get('event', {}).get('type')
    
    if event_type != 'charge:confirmed':
        return {'status': 'ignored', 'reason': f'Event type {event_type} not processed'}
    
    charge_data = event_data.get('event', {}).get('data', {})
    metadata = charge_data.get('metadata', {})
    
    user_id = metadata.get('user_id')
    deposit_amount = metadata.get('deposit_amount')
    
    if not user_id or not deposit_amount:
        return {'error': 'Missing metadata in webhook'}
    
    try:
        with transaction.atomic():
            wallet = Wallet.objects.select_for_update().get(user_id=user_id)
            amount = Decimal(deposit_amount)
            
            # Credit wallet
            wallet.balance_usd += amount
            wallet.save()
            
            # Create transaction record
            Transaction.objects.create(
                wallet=wallet,
                amount_usd=amount,
                transaction_type='deposit',
                reference=f'Coinbase Deposit - Charge: {charge_data.get("code", "unknown")}'
            )
            
            return {
                'status': 'success',
                'user_id': user_id,
                'amount_credited': str(amount),
                'new_balance': str(wallet.balance_usd)
            }
            
    except Wallet.DoesNotExist:
        return {'error': f'Wallet not found for user {user_id}'}
    except Exception as e:
        return {'error': f'Processing failed: {str(e)}'}


def get_charge_status(charge_code):
    """
    Check the status of a charge.
    """
    if not COINBASE_API_KEY:
        return {'error': 'Coinbase API key not configured'}
    
    url = f"https://api.commerce.coinbase.com/charges/{charge_code}"
    
    headers = {
        "X-CC-Api-Key": COINBASE_API_KEY,
        "X-CC-Version": "2018-03-22"
    }
    
    try:
        response = requests.get(url, headers=headers, timeout=30)
        response.raise_for_status()
        return response.json()
    except requests.exceptions.RequestException as e:
        return {'error': f'Request failed: {str(e)}'}
