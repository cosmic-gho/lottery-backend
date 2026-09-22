"""
Server-authoritative, provably-fair game engine.

Every casino outcome in this application MUST be produced here, on the server,
inside an atomic wallet transaction. The client is never trusted to decide a
result, a multiplier, or a payout.

Provably-fair scheme (industry standard, HMAC-SHA256):

  * The server generates a secret ``server_seed`` and publishes only its
    SHA-256 hash (the "commitment") *before* the round is played.
  * The player may supply a ``client_seed`` (any string). A per-player,
    monotonically increasing ``nonce`` guarantees each round is unique.
  * The outcome is derived deterministically from
    ``HMAC_SHA256(server_seed, "<client_seed>:<nonce>:<cursor>")``.
  * After the round settles, the server reveals ``server_seed`` so the player
    can recompute the result and confirm the commitment hash matches.

House edge is applied here, on the server, and can never be tampered with from
the browser.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import secrets
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Iterator

# --------------------------------------------------------------------------- #
# Tunable house parameters (server-side only)
# --------------------------------------------------------------------------- #
HOUSE_EDGE = Decimal("0.03")          # 3% -> 97% RTP for dice / crash
DICE_MIN_TARGET = Decimal("2")        # bounds dice multiplier range
DICE_MAX_TARGET = Decimal("98")
MINES_TOTAL_TILES = 25
MINES_MIN = 1
MINES_MAX = 24
AVIATOR_GROWTH_K = 0.09               # multiplier growth rate per second
AVIATOR_MAX_MULTIPLIER = Decimal("1000.00")

# Betting limits (server-enforced; the client can never widen these)
MIN_BET = Decimal("0.10")
MAX_BET = Decimal("10000.00")
MAX_PAYOUT = Decimal("100000.00")     # per-round payout cap protecting the house

# Fortune wheel: equal-probability slots. EV is intentionally < 1.0 (house edge).
# mean([0,1.5,2,0,3,0,1.2,0]) = 7.7 / 8 = 0.9625  ->  ~3.75% house edge.
WHEEL_SLOTS = [
    Decimal("0.0"), Decimal("1.5"), Decimal("2.0"), Decimal("0.0"),
    Decimal("3.0"), Decimal("0.0"), Decimal("1.2"), Decimal("0.0"),
]

TWO_PLACES = Decimal("0.01")


# --------------------------------------------------------------------------- #
# Provably-fair primitives
# --------------------------------------------------------------------------- #
def generate_server_seed() -> str:
    """A fresh 256-bit secret seed (kept hidden until the round is revealed)."""
    return secrets.token_hex(32)


def generate_client_seed() -> str:
    """Default client seed if the player does not supply one."""
    return secrets.token_hex(8)


def hash_server_seed(server_seed: str) -> str:
    """Public commitment shown to the player *before* the outcome is known."""
    return hashlib.sha256(server_seed.encode()).hexdigest()


def _hmac_digest(server_seed: str, client_seed: str, nonce: int, cursor: int) -> bytes:
    message = f"{client_seed}:{nonce}:{cursor}".encode()
    return hmac.new(server_seed.encode(), message, hashlib.sha256).digest()


def float_stream(server_seed: str, client_seed: str, nonce: int) -> Iterator[float]:
    """
    Deterministic stream of floats in [0, 1) derived from the seeds.
    Consumes 4 bytes of HMAC output per float (32 bits of entropy).
    """
    cursor = 0
    while True:
        digest = _hmac_digest(server_seed, client_seed, nonce, cursor)
        for i in range(0, len(digest), 4):
            value = int.from_bytes(digest[i:i + 4], "big")
            yield value / 0x100000000
        cursor += 1


def _first_float(server_seed: str, client_seed: str, nonce: int) -> float:
    return next(float_stream(server_seed, client_seed, nonce))


def _q(value: Decimal, rounding=ROUND_HALF_UP) -> Decimal:
    """Quantize money/multiplier to 2 decimal places."""
    return value.quantize(TWO_PLACES, rounding=rounding)


# --------------------------------------------------------------------------- #
# DICE
# --------------------------------------------------------------------------- #
def dice_multiplier(target: Decimal, direction: str) -> Decimal:
    """Fair multiplier for a dice bet, with the house edge applied."""
    if direction == "over":
        win_chance = (Decimal("100") - target) / Decimal("100")
    else:  # "under"
        win_chance = target / Decimal("100")
    if win_chance <= 0:
        return Decimal("0.00")
    raw = (Decimal("1") - HOUSE_EDGE) / win_chance
    return _q(raw, rounding=ROUND_DOWN)


def play_dice(server_seed: str, client_seed: str, nonce: int, target: Decimal, direction: str):
    """
    Returns (roll, won, multiplier). ``roll`` is in [0, 100).
    The server decides the roll; the client only chose target/direction.
    """
    roll_value = Decimal(str(_first_float(server_seed, client_seed, nonce) * 100))
    roll = _q(roll_value, rounding=ROUND_DOWN)
    if direction == "over":
        won = roll > target
    else:
        won = roll < target
    multiplier = dice_multiplier(target, direction) if won else Decimal("0.00")
    return roll, won, multiplier


# --------------------------------------------------------------------------- #
# FORTUNE WHEEL
# --------------------------------------------------------------------------- #
def play_wheel(server_seed: str, client_seed: str, nonce: int):
    """Returns (slot_index, multiplier). Server chooses the slot uniformly."""
    index = int(_first_float(server_seed, client_seed, nonce) * len(WHEEL_SLOTS))
    index = min(index, len(WHEEL_SLOTS) - 1)
    return index, WHEEL_SLOTS[index]


# --------------------------------------------------------------------------- #
# MINES
# --------------------------------------------------------------------------- #
def mines_positions(server_seed: str, client_seed: str, nonce: int, mines: int, total: int = MINES_TOTAL_TILES):
    """
    Deterministically place ``mines`` bombs on a ``total``-tile grid using a
    Fisher-Yates shuffle driven by the provably-fair float stream.
    Returns a sorted list of mined tile indices.
    """
    gen = float_stream(server_seed, client_seed, nonce)
    indices = list(range(total))
    for i in range(total - 1, 0, -1):
        j = int(next(gen) * (i + 1))
        if j > i:
            j = i
        indices[i], indices[j] = indices[j], indices[i]
    return sorted(indices[:mines])


def mines_multiplier(mines: int, gems_revealed: int, total: int = MINES_TOTAL_TILES) -> Decimal:
    """
    Fair cash-out multiplier after revealing ``gems_revealed`` safe tiles,
    with the house edge applied. Standard hypergeometric mines formula.
    """
    if gems_revealed <= 0:
        return Decimal("1.00")
    multiplier = Decimal("1")
    for i in range(gems_revealed):
        multiplier *= Decimal(total - i) / Decimal(total - mines - i)
    multiplier *= (Decimal("1") - HOUSE_EDGE)
    return _q(multiplier, rounding=ROUND_DOWN)


# --------------------------------------------------------------------------- #
# AVIATOR (crash)
# --------------------------------------------------------------------------- #
def aviator_crash_point(server_seed: str, client_seed: str, nonce: int) -> Decimal:
    """
    Provably-fair crash multiplier.

    The crash point follows the standard heavy-tailed distribution
    ``(1 - HOUSE_EDGE) / (1 - x)`` with ``x`` uniform in ``[0, 1)``. For a player
    who always cashes out at target ``T`` this yields RTP == ``1 - HOUSE_EDGE``
    for every ``T`` (the low tail that rounds down to 1.00 *is* the house edge),
    so no separate instant-bust rule is needed. The result is clamped to
    ``[1.00, AVIATOR_MAX_MULTIPLIER]``.
    """
    x = _first_float(server_seed, client_seed, nonce)  # in [0, 1)
    raw = (Decimal("1") - HOUSE_EDGE) / (Decimal("1") - Decimal(str(x)))
    crash = _q(raw, rounding=ROUND_DOWN)
    if crash < Decimal("1.00"):
        crash = Decimal("1.00")
    return min(crash, AVIATOR_MAX_MULTIPLIER)


def aviator_multiplier_at(elapsed_seconds: float) -> Decimal:
    """The (monotonic) multiplier shown at ``elapsed_seconds`` into a round."""
    if elapsed_seconds <= 0:
        return Decimal("1.00")
    value = Decimal(str(math.exp(AVIATOR_GROWTH_K * elapsed_seconds)))
    return _q(value, rounding=ROUND_DOWN)


def money(value: Decimal) -> Decimal:
    """Quantize a currency amount to cents (round half up)."""
    return _q(Decimal(value), rounding=ROUND_HALF_UP)


# --------------------------------------------------------------------------- #
# LOTTERY (provably-fair number draw)
# --------------------------------------------------------------------------- #
def lottery_numbers(server_seed: str, client_seed: str, nonce: int,
                    count: int = 6, low: int = 1, high: int = 49) -> list:
    """
    Deterministically draw ``count`` unique numbers in ``[low, high]`` from the
    provably-fair float stream (partial Fisher-Yates over the candidate pool).

    Because the draw's ``server_seed`` is committed as a published hash *before*
    tickets close and revealed *after* settlement, anyone can recompute these
    numbers and confirm the operator did not pick them to avoid paying winners.
    """
    pool = list(range(low, high + 1))
    if count > len(pool):
        raise ValueError('count exceeds the size of the number pool')
    gen = float_stream(server_seed, client_seed, nonce)
    n = len(pool)
    for i in range(n - 1, n - 1 - count, -1):
        j = int(next(gen) * (i + 1))
        if j > i:
            j = i
        pool[i], pool[j] = pool[j], pool[i]
    return sorted(pool[n - count:])
