try:
    import stripe
except ImportError:  # pragma: no cover - depends on local environment
    stripe = None
from django.conf import settings
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from .models import Wallet, Transaction
from decimal import Decimal

if stripe is not None:
    stripe.api_key = getattr(settings, 'STRIPE_SECRET_KEY', 'sk_test_placeholder')

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def create_checkout_session(request):
    if stripe is None:
        return Response({'error': 'Stripe SDK is not installed on this server.'}, status=503)
    try:
        amount_usd = request.data.get('amount')
        if not amount_usd:
            return Response({'error': 'Amount is required'}, status=400)
            
        amount_cents = int(Decimal(str(amount_usd)) * 100)
        frontend_url = getattr(settings, 'FRONTEND_URL', 'http://localhost:3000').rstrip('/')

        session = stripe.checkout.Session.create(
            payment_method_types=['card'],
            line_items=[{
                'price_data': {
                    'currency': 'usd',
                    'product_data': {
                        'name': 'Wallet Deposit',
                    },
                    'unit_amount': amount_cents,
                },
                'quantity': 1,
            }],
            mode='payment',
            # Redirect back to frontend profile
            success_url=f'{frontend_url}/profile?success=true',
            cancel_url=f'{frontend_url}/profile?canceled=true',
            client_reference_id=str(request.user.id),
        )
        return Response({'url': session.url})
    except Exception as e:
        return Response({'error': str(e)}, status=400)

@csrf_exempt
def stripe_webhook(request):
    if stripe is None:
        return HttpResponse(status=503)
    payload = request.body
    sig_header = request.META.get('HTTP_STRIPE_SIGNATURE')
    endpoint_secret = getattr(settings, 'STRIPE_WEBHOOK_SECRET', 'whsec_placeholder')
    event = None

    try:
        if endpoint_secret != 'whsec_placeholder':
            event = stripe.Webhook.construct_event(payload, sig_header, endpoint_secret)
        else:
            import json
            event = json.loads(payload)
    except Exception as e:
        return HttpResponse(status=400)

    if event.get('type') == 'checkout.session.completed':
        session = event.get('data', {}).get('object', {})
        
        client_reference_id = session.get('client_reference_id')
        amount_total = session.get('amount_total', 0)
        
        if client_reference_id and amount_total:
            amount_usd = Decimal(str(amount_total)) / 100
            
            try:
                wallet = Wallet.objects.get(user__id=int(client_reference_id))
                
                payment_intent = session.get('payment_intent')
                if not Transaction.objects.filter(reference=payment_intent).exists():
                    wallet.balance_usd += amount_usd
                    wallet.save()
                    
                    Transaction.objects.create(
                        wallet=wallet,
                        amount_usd=amount_usd,
                        transaction_type='deposit',
                        reference=payment_intent
                    )
            except Wallet.DoesNotExist:
                pass

    return HttpResponse(status=200)
