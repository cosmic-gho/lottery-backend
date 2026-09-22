"""
Crypto-deposit service layer: the DB-mutating operations for the self-custody
USDT-TRC20 flow. Kept as plain functions (no Celery) so they can be unit-tested
directly; the Celery task in ``tasks.py`` is a thin wrapper over ``scan_all``.

Money-safety invariants enforced here:
  * Address assignment uses a monotonic, never-reused ``derivation_index``.
  * Crediting is idempotent: keyed on (tx_hash, to_address) via get_or_create,
    then guarded by ``status`` inside a locked atomic block, so the same
    on-chain payment can never credit a wallet twice — even across concurrent
    scans or retries.
  * We credit the ACTUAL received on-chain amount (integer base units → 2-dp
    Decimal, truncated), never a client-supplied number.
"""
from __future__ import annotations

import logging
from decimal import Decimal

from django.db import transaction, IntegrityError
from django.utils import timezone

from .models import DepositAddress, CryptoDeposit, Wallet, Transaction
from . import crypto_deposits as cd

logger = logging.getLogger(__name__)

_MAX_ASSIGN_RETRIES = 5


def assign_deposit_address(user) -> DepositAddress:
    """
    Return the user's deposit address, deriving and persisting a new one on
    first use. Watch-only: the address comes from the account xpub, never a
    private key.

    Safe under concurrency: the derivation_index is taken as max+1 under a row
    lock, and unique constraints on both ``user`` and ``derivation_index`` are
    caught and retried so two requests can never mint two addresses for one
    user or reuse an index.
    """
    existing = DepositAddress.objects.filter(user=user).first()
    if existing:
        return existing

    if not cd.is_crypto_configured():
        raise cd.CryptoConfigError(
            'Crypto deposits are not configured (missing TRON_ACCOUNT_XPUB or bip_utils).'
        )

    last_exc: Exception | None = None
    for _ in range(_MAX_ASSIGN_RETRIES):
        try:
            with transaction.atomic():
                last = (
                    DepositAddress.objects
                    .select_for_update()
                    .order_by('-derivation_index')
                    .first()
                )
                next_index = 0 if last is None else last.derivation_index + 1
                address = cd.derive_tron_address(next_index)
                return DepositAddress.objects.create(
                    user=user,
                    address=address,
                    derivation_index=next_index,
                    asset='USDT-TRC20',
                )
        except IntegrityError as exc:
            # Either another request grabbed this index, or created this user's
            # address first. Re-check for the user's address, else retry.
            last_exc = exc
            existing = DepositAddress.objects.filter(user=user).first()
            if existing:
                return existing
            continue

    raise cd.CryptoConfigError(
        f'Could not assign a deposit address after {_MAX_ASSIGN_RETRIES} attempts.'
    ) from last_exc


def record_and_credit_deposit(norm: dict, deposit_address: DepositAddress) -> tuple[CryptoDeposit, bool]:
    """
    Idempotently record a confirmed inbound transfer and credit the wallet.

    ``norm`` is a normalized transfer (see crypto_deposits.normalize_trc20_transfer).
    Returns ``(deposit, credited_now)`` where ``credited_now`` is True only on
    the call that actually moved money (subsequent calls are no-ops).

    Assumes the transfer is already CONFIRMED on-chain (the scanner only fetches
    ``only_confirmed=true`` transfers), so a confirmed transfer is credited
    immediately.
    """
    tx_hash = norm['tx_hash']
    to_address = norm['to_address']

    # Defense in depth: the amount must match the address we think it's for.
    if to_address != deposit_address.address:
        logger.warning(
            'Skipping transfer %s: to_address %s != deposit_address %s',
            tx_hash, to_address, deposit_address.address,
        )
        return _phantom_failed(norm, deposit_address), False

    decimals = norm.get('decimals', cd.get_usdt_decimals())
    amount_usd = cd.base_units_to_usd(norm['amount_base_units'], decimals)
    min_deposit = cd.get_min_deposit_usd()

    with transaction.atomic():
        deposit, _created = CryptoDeposit.objects.get_or_create(
            tx_hash=tx_hash,
            to_address=to_address,
            defaults={
                'user': deposit_address.user,
                'deposit_address': deposit_address,
                'from_address': norm.get('from_address', '') or '',
                'amount_base_units': int(norm['amount_base_units']),
                'amount_usd': amount_usd,
                'status': CryptoDeposit.STATUS_PENDING,
                'block_number': norm.get('block_number'),
            },
        )

        # Re-select under a row lock so the credit decision is serialized: two
        # concurrent scans of the same tx will queue here, and only the first
        # past the status guard credits.
        deposit = CryptoDeposit.objects.select_for_update().get(pk=deposit.pk)

        if deposit.status == CryptoDeposit.STATUS_CREDITED:
            return deposit, False  # already credited — idempotent no-op
        if deposit.status == CryptoDeposit.STATUS_FAILED:
            return deposit, False  # permanently rejected

        # Below the configured minimum → reject permanently (don't keep re-scanning).
        if amount_usd < min_deposit:
            deposit.amount_usd = amount_usd
            deposit.status = CryptoDeposit.STATUS_FAILED
            deposit.save(update_fields=['amount_usd', 'status', 'updated_at'])
            logger.info('Rejected sub-minimum crypto deposit %s (%s USD)', tx_hash, amount_usd)
            return deposit, False

        # Credit the wallet atomically, locking it against concurrent bets.
        wallet = Wallet.objects.select_for_update().get(user=deposit_address.user)
        wallet.balance_usd += amount_usd
        wallet.save(update_fields=['balance_usd', 'updated_at'])

        ledger = Transaction.objects.create(
            wallet=wallet,
            amount_usd=amount_usd,
            transaction_type='deposit',
            reference=f'USDT-TRC20 deposit {tx_hash[:16]}',
        )

        deposit.amount_usd = amount_usd
        deposit.status = CryptoDeposit.STATUS_CREDITED
        deposit.transaction = ledger
        deposit.credited_at = timezone.now()
        deposit.save(update_fields=[
            'amount_usd', 'status', 'transaction', 'credited_at', 'updated_at',
        ])

    logger.info('Credited crypto deposit %s: %s USD to %s', tx_hash, amount_usd, deposit_address.user)
    return deposit, True


def _phantom_failed(norm: dict, deposit_address: DepositAddress) -> CryptoDeposit:
    """Record (but never credit) a transfer whose to_address didn't match."""
    deposit, _ = CryptoDeposit.objects.get_or_create(
        tx_hash=norm['tx_hash'],
        to_address=norm['to_address'],
        defaults={
            'user': deposit_address.user,
            'deposit_address': deposit_address,
            'from_address': norm.get('from_address', '') or '',
            'amount_base_units': int(norm.get('amount_base_units', 0)),
            'amount_usd': Decimal('0'),
            'status': CryptoDeposit.STATUS_FAILED,
        },
    )
    return deposit


def scan_address(deposit_address: DepositAddress, max_pages: int = 3) -> dict:
    """Poll one address for confirmed inbound USDT and credit any new deposits."""
    transfers = cd.fetch_incoming_usdt_transfers(deposit_address.address, max_pages=max_pages)
    seen = 0
    credited = 0
    for norm in transfers:
        seen += 1
        _deposit, credited_now = record_and_credit_deposit(norm, deposit_address)
        if credited_now:
            credited += 1
    return {'address': deposit_address.address, 'seen': seen, 'credited': credited}


def scan_all(max_pages: int = 3) -> dict:
    """
    Poll every active deposit address. Returns a summary. Never raises for a
    single-address RPC failure — it logs and moves on, so one bad address can't
    stall crediting for everyone.
    """
    if not cd.is_crypto_configured():
        return {'status': 'skipped', 'reason': 'crypto deposits not configured'}

    addresses = list(DepositAddress.objects.filter(is_active=True).select_related('user'))
    total_seen = 0
    total_credited = 0
    errors = 0
    for da in addresses:
        try:
            result = scan_address(da, max_pages=max_pages)
            total_seen += result['seen']
            total_credited += result['credited']
        except Exception as exc:  # noqa: BLE001 - one address must not kill the sweep
            errors += 1
            logger.exception('Failed scanning deposit address %s: %s', da.address, exc)

    return {
        'status': 'ok',
        'addresses': len(addresses),
        'seen': total_seen,
        'credited': total_credited,
        'errors': errors,
    }
