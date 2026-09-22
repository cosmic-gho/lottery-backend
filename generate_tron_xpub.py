#!/usr/bin/env python3
"""
Generate / verify the watch-only Tron ACCOUNT xpub for self-custody deposits.

This is a ONE-TIME operational tool. It produces the TRON_ACCOUNT_XPUB value the
backend needs (BIP44 account path m/44'/195'/0') and PROVES that the server's
watch-only address derivation matches the seed that actually controls the funds.

  ##########################################################################
  #  SECURITY — READ THIS                                                  #
  #                                                                        #
  #  The MNEMONIC (seed phrase) controls EVERY deposit your users ever     #
  #  send. Anyone who gets it can drain all deposited USDT. The xpub       #
  #  CANNOT spend — it can only WATCH — which is exactly why only the      #
  #  xpub goes on the server.                                             #
  #                                                                        #
  #   * Real money: generate the seed on an AIR-GAPPED machine, or use a   #
  #     hardware wallet (Ledger/Trezor) and export its Tron account xpub.  #
  #   * NEVER put the mnemonic in .env, the database, git, this repo, or   #
  #     any website. Write it on paper / cold storage.                    #
  #   * Only TRON_ACCOUNT_XPUB (the xpub) belongs in the server's .env.    #
  ##########################################################################

Usage (run from the backend/ directory):

  # 1) Generate a brand-new wallet (prints a fresh 24-word mnemonic + xpub):
  python generate_tron_xpub.py

  # 2) Derive the xpub from a mnemonic you already have (e.g. hardware wallet):
  python generate_tron_xpub.py --mnemonic "word1 word2 ... word24"

  # 3) Verify-only: given an xpub, print the first addresses so you can cross-
  #    check them against another wallet (no seed needed, fully watch-only):
  python generate_tron_xpub.py --xpub "xpub6..."

By default it prints the first 5 deposit addresses (indexes 0-4) — the exact
addresses the backend will hand your first users — so you can confirm them
against an independent wallet BEFORE taking real funds.
"""

import argparse
import sys

try:
    from bip_utils import (
        Bip39MnemonicGenerator, Bip39SeedGenerator, Bip39WordsNum,
        Bip44, Bip44Coins, Bip44Changes,
    )
except ImportError:
    sys.exit("bip_utils is not installed. Run:  pip install bip_utils")


COIN = Bip44Coins.TRON
N_PREVIEW = 5


def account_from_seed(seed_bytes):
    """BIP44 account-level context m/44'/195'/0' (this one holds private keys)."""
    return Bip44.FromSeed(seed_bytes, COIN).Purpose().Coin().Account(0)


def public_xpub(account):
    """Export the account-level extended PUBLIC key as an xpub string.

    bip_utils 2.12+ exposes this as ToExtended(); older 2.x used ToExtendedKey().
    """
    pub = account.PublicKey()
    fn = getattr(pub, 'ToExtended', None) or getattr(pub, 'ToExtendedKey', None)
    if fn is None:  # pragma: no cover - version guard
        raise AttributeError('bip_utils public key has no ToExtended/ToExtendedKey')
    return fn()


def derive_from_xpub(xpub, index):
    """EXACTLY how the server derives addresses (watch-only).

    Keep this in sync with api/crypto_deposits.py: derive_tron_address().
    """
    return (
        Bip44.FromExtendedKey(xpub, COIN)
        .Change(Bip44Changes.CHAIN_EXT)
        .AddressIndex(index)
        .PublicKey()
        .ToAddress()
    )


def preview_and_verify(xpub, account=None):
    print(f"\nTRON_ACCOUNT_XPUB=\n{xpub}\n")
    print(f"First {N_PREVIEW} deposit addresses  (m/44'/195'/0'/0/i):")
    ok = True
    for i in range(N_PREVIEW):
        watch_addr = derive_from_xpub(xpub, i)
        line = f"  [{i}] {watch_addr}"
        if account is not None:
            # Cross-check: derive the SAME index straight from the seed context.
            # If watch-only == full-seed, the xpub is correct and the seed
            # provably controls every deposit address the server will issue.
            full_addr = (
                account.Change(Bip44Changes.CHAIN_EXT)
                .AddressIndex(i)
                .PublicKey()
                .ToAddress()
            )
            match = full_addr == watch_addr
            ok = ok and match
            line += "   " + ("OK match" if match else f"MISMATCH != {full_addr}")
        print(line)
    if account is not None:
        print(
            "\nVerification: "
            + ("PASSED — xpub matches the seed." if ok
               else "FAILED — do NOT use this xpub.")
        )
    return ok


def main():
    ap = argparse.ArgumentParser(description="Generate/verify the Tron account xpub.")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--mnemonic", help="Existing BIP39 mnemonic to derive from.")
    g.add_argument("--xpub", help="Existing account xpub to verify (watch-only).")
    ap.add_argument(
        "--words", type=int, default=24, choices=[12, 15, 18, 21, 24],
        help="Word count when generating a new mnemonic (default 24).",
    )
    args = ap.parse_args()

    # Verify-only mode: no seed involved, just show what this xpub yields.
    if args.xpub:
        preview_and_verify(args.xpub.strip())
        return

    if args.mnemonic:
        mnemonic = args.mnemonic.strip()
    else:
        words_map = {
            12: Bip39WordsNum.WORDS_NUM_12, 15: Bip39WordsNum.WORDS_NUM_15,
            18: Bip39WordsNum.WORDS_NUM_18, 21: Bip39WordsNum.WORDS_NUM_21,
            24: Bip39WordsNum.WORDS_NUM_24,
        }
        mnemonic = str(Bip39MnemonicGenerator().FromWordsNumber(words_map[args.words]))
        print("\n" + "=" * 76)
        print("NEW MNEMONIC (write on paper / cold storage — controls ALL funds):")
        print("=" * 76)
        print(f"\n  {mnemonic}\n")

    seed_bytes = Bip39SeedGenerator(mnemonic).Generate()
    account = account_from_seed(seed_bytes)
    xpub = public_xpub(account)
    ok = preview_and_verify(xpub, account)
    print("\nPut the xpub above into backend/.env as TRON_ACCOUNT_XPUB.")
    print("Keep the mnemonic OFFLINE. Never commit it or send it anywhere.")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
