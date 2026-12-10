"""Business names for the business QR (individual sellers): clean, validate,
and refuse brand or authority names so nobody can pose as Timpbills, a bank,
a telco, Anchor or a regulator. The BVN name is always shown beside it too.

Matching ignores case, spaces and punctuation. Long names (5 or more
characters once squashed) match anywhere ("G.T. Bank Foods" is caught); short
ones only as a whole word, so "Gloria Foods" and "Cuba Ventures" pass.
"""

import re

from app.services.qr_errors import BusinessNameBlocked, BusinessNameInvalid

MIN_LEN = 3
MAX_LEN = 40
_ALLOWED = re.compile(r"[A-Za-z0-9 &'.,()\-]+")

# Squashed (lowercase, letters and digits only). Extend here.
# fmt: off
_BLOCKED_ANYWHERE = frozenset(
    {
        # Timpbills, partners, regulators
        "timpbills", "timpbill", "getanchor", "anchorbank", "centralbank", "nibss", "ndic",
        "efcc", "enaira", "interswitch", "remita",
        # banks
        "accessbank", "gtbank", "gtco", "guarantytrust", "zenithbank", "zenith", "firstbank",
        "unitedbankforafrica", "unionbank", "fidelity", "sterlingbank", "wemabank",
        "polarisbank", "ecobank", "stanbic", "keystonebank", "heritagebank", "jaizbank", "providus",
        "9psb", "ninepsb", "titantrust", "globusbank", "parallexbank", "suntrust", "taajbank",
        "lotusbank", "citibank", "standardchartered", "firstcitymonument",
        # fintechs and wallets
        "opay", "palmpay", "moniepoint", "kudabank", "paystack", "flutterwave", "chippercash",
        "vbank", "fairmoney", "carbonpay",
        # telcos
        "airtel", "globacom", "9mobile", "etisalat", "mtnnigeria",
    }
)
_BLOCKED_WORDS = frozenset(
    {
        "timp", "anchor", "cbn", "uba", "gtb", "fcmb", "kuda", "mtn", "glo", "firs", "nnpc",
        "sec", "cac", "npf", "ncc", "alat", "paga",
    }
)
# fmt: on


def clean(raw: str) -> str:
    return " ".join((raw or "").split())


def _squash(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _words(name: str) -> set[str]:
    return {w for w in re.split(r"[^a-z0-9]+", name.lower()) if w}


def is_blocked(name: str) -> bool:
    squashed = _squash(name)
    if any(b in squashed for b in _BLOCKED_ANYWHERE):
        return True
    return bool(_words(name) & _BLOCKED_WORDS)


def validate(raw: str) -> str:
    """The cleaned name, or ``BusinessNameInvalid`` / ``BusinessNameBlocked``."""
    name = clean(raw)
    if not MIN_LEN <= len(name) <= MAX_LEN or not _ALLOWED.fullmatch(name):
        raise BusinessNameInvalid()
    if sum(ch.isalpha() for ch in name) < 2:
        raise BusinessNameInvalid()
    if is_blocked(name):
        raise BusinessNameBlocked()
    return name
