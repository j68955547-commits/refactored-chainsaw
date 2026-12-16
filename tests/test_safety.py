"""The package must not grow a signer, a key store, or a referral link."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN_ROOTS = [ROOT / "desk", ROOT / "config", ROOT / "README.md", ROOT / "tests"]

# Split so this file does not contain the contiguous banned strings.
BANNED = [
    "fomo" + ".family",
    "savip" + "ww",
    "aidesk" + ".trade/go",
    "quick" + "scout",
    "?r" + "=",
    "send" + "Transaction",
    "sign" + "Transaction",
    "from " + "solders",
    "nacl" + ".signing",
    "Key" + "pair(",
    "bip" + "39",
]


def test_public_addresses_and_signature_shape():
    from desk.base58 import is_pubkey, is_signature
    from tests.support import MINT_A, MINT_B, POOL, SIG

    assert is_pubkey(MINT_A)
    assert is_pubkey(MINT_B)
    assert is_pubkey(POOL)
    assert is_signature(SIG)
    assert MINT_A != MINT_B


def test_repo_has_no_referral_or_signing_surface():
    offenders: list[str] = []
    files: list[Path] = []
    for root in SCAN_ROOTS:
        if root.is_file():
            files.append(root)
        else:
            files.extend(path for path in root.rglob("*") if path.is_file() and path.suffix in {".py", ".toml", ".md"})
    for path in files:
        if path.name == "test_safety.py":
            continue
        text = path.read_text(encoding="utf-8")
        for needle in BANNED:
            if needle in text:
                offenders.append(f"{path.relative_to(ROOT)} contains {needle}")
    assert offenders == []
