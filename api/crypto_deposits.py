"""
Self-custody crypto-deposit helpers: watch-only HD address derivation (Tron)
and a thin TronGrid read client for detecting inbound USDT-TRC20 transfers.

Design invariants (money-safety):
  * The server is WATCH-ONLY. It derives addresses from an account-level
    extended PUBLIC key (xpub) and never possesses a private key. Whoever holds
    the seed behind the xpub custodies the funds offline.
  * All on-chain amount math uses integer base units (USDT-TRC20 has 6 decimals)
    and converts to a 2-dp Decimal with ROUND_DOWN — we credit only what was
    fully received, never a rounded-up or client-supplied figure.
  * Finality comes from TronGrid `only_confirmed=true`, which returns transfers
    only from solidified (irreversible) Tron blocks. That is a stronger gate
    than counting N confirmations and cannot be reorged away.

`bip_utils` is imported lazily so this module imports (and Django boots, and
`py_compile` passes) even when the library isn't installed. The feature is
disabled unless TRON_ACCOUNT_XPUB is configured AND bip_utils is importable.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_DOWN
from typing import Iterable

from django.conf import settings


# --- Config accessors (read from Django settings, which read the env) --------

# Mainnet USDT-TRC20 contract. Overridable for testnet (e.g. Nile/Shasta).
_DEFAULT_USDT_CONTRACT = 'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t'
_DEFAULT_TRONGRID_BASE = 'https://api.trongrid.io'


def get_account_xpub() -> str:
    return getattr(settings, 'TRON_ACCOUNT_XPUB', '') or ''


def get_usdt_contract() -> str:
    return getattr(settings, 'USDT_TRC20_CONTRACT', _DEFAULT_USDT_CONTRACT) or _DEFAULT_USDT_CONTRACT


def get_usdt_decimals() -> int:
    return int(getattr(settings, 'USDT_DECIMALS', 6))


def get_trongrid_base_url() -> str:
    return (getattr(settings, 'TRONGRID_BASE_URL', _DEFAULT_TRONGRID_BASE) or _DEFAULT_TRONGRID_BASE).rstrip('/')


def get_trongrid_api_key() -> str:
    return getattr(settings, 'TRONGRID_API_KEY', '') or ''


def get_min_confirmations() -> int:
    # Extra safety knob. `only_confirmed=true` already guarantees Tron finality,
    # so 0 is a safe default; raise it if you want an additional margin.
    return int(getattr(settings, 'TRON_MIN_CONFIRMATIONS', 0))


def get_min_deposit_usd() -> Decimal:
    raw = getattr(settings, 'CRYPTO_MIN_DEPOSIT_USD', '1.00')
    return Decimal(str(raw))


class CryptoConfigError(RuntimeError):
    """Raised when the crypto-deposit feature is used but not configured."""


class TronGridError(RuntimeError):
    """Raised when a TronGrid request fails or returns an unexpected shape."""


def is_bip_utils_available() -> bool:
    try:
        import bip_utils  # noqa: F401
        return True
    except Exception:
        return False


def is_crypto_configured() -> bool:
    """True only if we can actually derive addresses (xpub set + lib present)."""
    return bool(get_account_xpub()) and is_bip_utils_available()


# --- Pure amount helpers (no I/O, no deps — unit-tested in the sandbox) -------

def base_units_to_usd(base_units: int, decimals: int | None = None) -> Decimal:
    """
    Convert an integer on-chain amount (token smallest unit) to a 2-dp USD
    Decimal. USDT is treated 1:1 with USD. Truncates (ROUND_DOWN) so we never
    credit more than was actually received.
    """
    if decimals is None:
        decimals = get_usdt_decimals()
    if base_units < 0:
        raise ValueError('base_units must be non-negative')
    value = Decimal(int(base_units)) / (Decimal(10) ** int(decimals))
    return value.quantize(Decimal('0.01'), rounding=ROUND_DOWN)


def usd_to_base_units(amount_usd: Decimal, decimals: int | None = None) -> int:
    """Inverse of base_units_to_usd (handy for tests / minimum checks)."""
    if decimals is None:
        decimals = get_usdt_decimals()
    return int((Decimal(str(amount_usd)) * (Decimal(10) ** int(decimals))).to_integral_value(rounding=ROUND_DOWN))


_BASE58_ALPHABET = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'


def is_valid_tron_address(address: str) -> bool:
    """Lightweight guard: Tron base58 addresses start with 'T', are 34 chars,
    and use the base58 alphabet. (Full checksum validation is done by bip_utils
    when addresses are derived; this just rejects obvious garbage cheaply.)"""
    if not isinstance(address, str) or len(address) != 34 or not address.startswith('T'):
        return False
    return all(c in _BASE58_ALPHABET for c in address)


# --- Watch-only HD derivation (Tron, BIP44 coin type 195) --------------------

def derive_tron_address(index: int, xpub: str | None = None) -> str:
    """
    Derive the Tron deposit address at BIP44 path m/44'/195'/0'/0/{index} from
    the account-level xpub. Watch-only: only public keys are involved.

    Requires `bip_utils`; raises CryptoConfigError if the feature isn't
    configured so callers can surface a clean 503 instead of a 500.
    """
    if index < 0:
        raise ValueError('derivation index must be non-negative')

    xpub = xpub if xpub is not None else get_account_xpub()
    if not xpub:
        raise CryptoConfigError('TRON_ACCOUNT_XPUB is not configured.')

    try:
        from bip_utils import Bip44, Bip44Coins, Bip44Changes
    except Exception as exc:  # pragma: no cover - env-dependent
        raise CryptoConfigError(
            'bip_utils is not installed; run `pip install bip_utils` to enable '
            'crypto deposits.'
        ) from exc

    try:
        # xpub must be the BIP44 ACCOUNT-level key (m/44'/195'/0'). We then take
        # the external chain (change=0) and the requested address index — both
        # non-hardened, so derivation works from a public key alone.
        acct = Bip44.FromExtendedKey(xpub, Bip44Coins.TRON)
        addr_ctx = acct.Change(Bip44Changes.CHAIN_EXT).AddressIndex(index)
        address = addr_ctx.PublicKey().ToAddress()
    except Exception as exc:
        raise CryptoConfigError(f'Failed to derive Tron address: {exc}') from exc

    if not is_valid_tron_address(address):  # pragma: no cover - defensive
        raise CryptoConfigError('Derived an invalid Tron address; check TRON_ACCOUNT_XPUB.')
    return address


# --- TronGrid read client -----------------------------------------------------

def _trongrid_get(path: str, params: dict) -> dict:
    """GET a TronGrid endpoint and return parsed JSON, or raise TronGridError."""
    import requests  # top-level dep; imported here to keep module import cheap

    url = f'{get_trongrid_base_url()}{path}'
    headers = {'Accept': 'application/json'}
    api_key = get_trongrid_api_key()
    if api_key:
        headers['TRON-PRO-API-KEY'] = api_key

    try:
        resp = requests.get(url, params=params, headers=headers, timeout=15)
    except requests.RequestException as exc:
        raise TronGridError(f'TronGrid request failed: {exc}') from exc

    if resp.status_code != 200:
        raise TronGridError(f'TronGrid returned HTTP {resp.status_code}: {resp.text[:200]}')

    try:
        return resp.json()
    except ValueError as exc:
        raise TronGridError('TronGrid returned non-JSON response.') from exc


def normalize_trc20_transfer(item: dict, usdt_contract: str) -> dict | None:
    """
    Reduce a raw TronGrid trc20 transfer record to the fields we persist, or
    return None if it isn't a confirmable inbound USDT transfer.
    """
    if not isinstance(item, dict):
        return None
    if item.get('type') not in (None, 'Transfer'):
        return None

    token = item.get('token_info') or {}
    contract = token.get('address') or ''
    # Only accept transfers of the exact USDT contract we watch.
    if contract.strip().lower() != usdt_contract.strip().lower():
        return None

    tx_hash = item.get('transaction_id') or item.get('txID') or ''
    to_addr = item.get('to') or ''
    from_addr = item.get('from') or ''
    raw_value = item.get('value', item.get('amount', '0'))
    try:
        value = int(str(raw_value))
    except (TypeError, ValueError):
        return None

    if not tx_hash or not to_addr or value <= 0:
        return None

    decimals = token.get('decimals')
    try:
        decimals = int(decimals) if decimals is not None else get_usdt_decimals()
    except (TypeError, ValueError):
        decimals = get_usdt_decimals()

    return {
        'tx_hash': tx_hash,
        'to_address': to_addr,
        'from_address': from_addr,
        'amount_base_units': value,
        'decimals': decimals,
        'block_timestamp': item.get('block_timestamp'),
    }


def fetch_incoming_usdt_transfers(
    address: str,
    min_timestamp_ms: int | None = None,
    max_pages: int = 5,
    page_size: int = 50,
) -> list[dict]:
    """
    Return confirmed inbound USDT-TRC20 transfers to `address`, newest first,
    as normalized dicts (see normalize_trc20_transfer). Only irreversible
    transfers are returned (only_confirmed=true).

    `min_timestamp_ms` lets the scanner ask only for transfers at/after the last
    one it processed, so each poll stays cheap. Pagination is bounded by
    `max_pages` as a safety cap.
    """
    if not is_valid_tron_address(address):
        raise ValueError(f'Refusing to query an invalid Tron address: {address!r}')

    usdt_contract = get_usdt_contract()
    results: list[dict] = []
    fingerprint: str | None = None

    for _ in range(max(1, max_pages)):
        params = {
            'only_confirmed': 'true',
            'only_to': 'true',
            'contract_address': usdt_contract,
            'limit': page_size,
            'order_by': 'block_timestamp,desc',
        }
        if min_timestamp_ms is not None:
            params['min_timestamp'] = int(min_timestamp_ms)
        if fingerprint:
            params['fingerprint'] = fingerprint

        payload = _trongrid_get(f'/v1/accounts/{address}/transactions/trc20', params)
        data = payload.get('data') or []
        for item in data:
            norm = normalize_trc20_transfer(item, usdt_contract)
            if norm:
                results.append(norm)

        meta = payload.get('meta') or {}
        fingerprint = meta.get('fingerprint')
        if not fingerprint or not data:
            break

    return results


def get_active_deposit_addresses() -> Iterable[str]:
    """Helper for the scanner: all active deposit addresses to poll."""
    from .models import DepositAddress
    return list(
        DepositAddress.objects.filter(is_active=True).values_list('address', flat=True)
    )
