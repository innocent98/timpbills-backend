"""Review Focus 2: no outbound path may spend money set aside in pockets.

Every way money leaves goes through one of these checks:

* user to user send: ``AnchorMoneyService.send_p2p`` (``spendable_now``:
  ``available_balance`` minus money still in flight to Anchor);
* bills, data, airtime, electricity, cable, education, gift cards, betting and
  ePIN on an Anchor wallet: ``BillService`` -> ``debit_for_purchase``
  (``spendable_now`` under the money lock);
* the same purchases on a legacy Paystack wallet: ``WalletService.debit``
  with ``respect_holds=True`` (under the wallet row lock);
* bank transfer: ``AnchorBankTransferService._send_locked`` (``spendable_now``; and the quote
  pre-check in ``transfers.py``);
* electricity's early pre-flight in ``bills.py``.

The behaviour tests below spend against a wallet whose money is mostly in a
pocket; the source sweep fails if a money module compares a raw ``balance``
with an amount anywhere but ``WalletService``.
"""
# ruff: noqa: F811  (pytest fixtures imported from the P2P test module)

import re
from decimal import Decimal
from pathlib import Path

import pytest

from app.core.config import settings
from app.db.models._enums import TransactionStatus, TransactionType, WalletProvider
from app.db.models.app_setting import AppSetting
from app.db.models.wallet import Wallet
from app.services.anchor_money_service import CODE_INSUFFICIENT, DebitOutcome
from app.services.pocket_service import PocketService
from app.services.transaction_service import TransactionService
from app.services.wallet_service import InsufficientBalance, WalletService
from tests.services.test_bill_service_anchor import _no_public_switch  # noqa: F401
from tests.services.test_anchor_money_service_p2p import (  # noqa: F401 (fixtures)
    _bal,
    _enabled,
    _send,
    env,
    notified,
)


@pytest.fixture(autouse=True)
def _pockets_on(monkeypatch):
    monkeypatch.setattr(settings, "POCKETS_ENABLED", True)


async def _save(env, uid, amount):
    svc = PocketService(env.db, env.redis, money=env.svc)
    p = svc.create(uid, name="Rent", target_amount="100000", colour="green")
    await svc.deposit(uid, p.id, amount, key=f"save-{uid}")
    return p


async def test_every_outbound_path_uses_available_balance_p2p(env):
    await _save(env, env.a, "4950.00")
    with pytest.raises(InsufficientBalance):
        await _send(env, "100.00")
    assert _bal(env, env.a) == Decimal("5000.00")
    await _send(env, "50.00")
    assert _bal(env, env.a) == Decimal("4950.00")


async def test_every_outbound_path_uses_available_balance_anchor_purchase(env):
    """Bills, gift cards, betting and ePIN all debit through here."""
    await _save(env, env.a, "4950.00")
    tx = TransactionService(db=env.db).create(
        user_id=env.a, type=TransactionType.gift_card, amount=Decimal("100.00"), meta={}
    )
    result = await env.svc.debit_for_purchase(tx)
    assert (result.outcome, result.code) == (DebitOutcome.failed, CODE_INSUFFICIENT)
    env.db.expire_all()
    assert env.db.get(type(tx), tx.id).status == TransactionStatus.failed
    assert _bal(env, env.a) == Decimal("5000.00")


async def test_purchase_counts_another_purchase_still_in_flight(env):
    """Review finding 1: Anchor cannot see pockets or holds, so its own
    balance check no longer backs ours. A purchase whose outcome is unknown
    (book row left ``sending``, mirror not yet debited) must count against
    the next purchase, or the two together could spend pocket money."""
    from app.integrations.anchor.errors import AnchorUnavailable

    await _save(env, env.a, "3900.00")  # 1,100.00 left to spend
    txs = TransactionService(db=env.db)
    orig_lookup, orig_create = env.fake.get_transfer_by_reference, env.fake.create_book_transfer
    calls = {"n": 0}

    async def flaky(ref):  # the pre-send lookup works, the follow-up fails
        calls["n"] += 1
        if calls["n"] >= 2:
            raise AnchorUnavailable(503, "x")
        return await orig_lookup(ref)

    async def boom(**_k):
        raise AnchorUnavailable(503, "x")

    env.fake.create_book_transfer = boom
    env.fake.get_transfer_by_reference = flaky
    first = txs.create(
        user_id=env.a, type=TransactionType.gift_card, amount=Decimal("1000.00"), meta={}
    )
    assert (await env.svc.debit_for_purchase(first)).outcome is DebitOutcome.unknown
    assert env.svc.in_flight_outbound_total(env.a) == Decimal("1000.00")
    assert env.svc.spendable_now(env.a) == Decimal("100.00")

    env.fake.get_transfer_by_reference, env.fake.create_book_transfer = orig_lookup, orig_create
    second = txs.create(
        user_id=env.a, type=TransactionType.gift_card, amount=Decimal("1000.00"), meta={}
    )
    result = await env.svc.debit_for_purchase(second)
    assert (result.outcome, result.code) == (DebitOutcome.failed, CODE_INSUFFICIENT)
    assert _bal(env, env.a) == Decimal("5000.00")


async def test_every_outbound_path_uses_available_balance_bill_service(
    db_session, _no_public_switch
):
    """End to end through ``BillService`` on both rails (airtime stands for
    every VTPass and Sogo purchase: they share the debit step)."""
    from tests.services.test_bill_service_anchor import _airtime, _env, _mirror

    for provider in (WalletProvider.anchor, WalletProvider.paystack):
        e = _env(db_session, provider=provider)
        # Pockets are Anchor only (P13); a Paystack wallet cannot deposit, so
        # set the figure directly: the debit check must still honour it.
        db_session.query(Wallet).filter_by(user_id=e.user.id).update(
            {"pockets_total": Decimal("4600.00")}
        )
        db_session.commit()
        with pytest.raises(InsufficientBalance):
            await _airtime(e, "500.00")
        assert _mirror(e) == Decimal("5000.00") and e.vt.airtime_calls == 0


def test_every_outbound_path_uses_available_balance_paystack_debit(env):
    env.db.query(Wallet).filter_by(user_id=env.a).update(
        {"provider": WalletProvider.paystack, "pockets_total": Decimal("4900.00")}
    )
    env.db.commit()
    ws = WalletService(db=env.db)
    with pytest.raises(InsufficientBalance):
        ws.debit(user_id=env.a, amount=Decimal("100.01"), respect_holds=True)
    ws.debit(user_id=env.a, amount=Decimal("100.00"), respect_holds=True)


async def test_every_outbound_path_uses_available_balance_bank(db_session, fake_redis):
    from types import SimpleNamespace

    from app.integrations.anchor.fake import FakeAnchorClient
    from app.services.anchor_money_service import AnchorMoneyService
    from tests.services import test_anchor_money_service_bank as bank

    a = bank._mk_user(db_session, "Ada", "Obi", bank.DEP_A, "5500000001", "50000.00")
    fake = FakeAnchorClient()
    fake.add_org_account(bank.MASTER, "MASTER")
    fake.set_balance(bank.DEP_A, 5_000_000)
    fake.set_balance(bank.MASTER, 100_000_000)
    benv = SimpleNamespace(
        db=db_session,
        redis=fake_redis,
        a=a.id,
        svc=AnchorMoneyService(db_session, fake, fake_redis),
    )
    BEN = bank.BEN
    db_session.add(AppSetting(key="anchor_bank_out_enabled", value="true"))
    db_session.commit()
    await _save(benv, benv.a, "49950.00")
    with pytest.raises(InsufficientBalance):
        await benv.svc.send_bank_transfer(
            user_id=benv.a,
            beneficiary=BEN,
            amount=Decimal("100.00"),
            narration=None,
            expected_fee=Decimal("0.00"),
            idem_key="b1",
        )
    db_session.expire_all()
    assert db_session.query(Wallet).filter_by(user_id=benv.a).one().balance == Decimal("50000.00")


# Money modules that pre-check a spend. A raw ``balance`` compared with an
# amount here would let pocket money (and held money) be spent.
_OUTBOUND = [
    "app/services/anchor_money_service.py",
    "app/services/anchor_bank_transfer_service.py",
    "app/services/bill_service.py",
    "app/services/gift_card_service.py",
    "app/services/betting_service.py",
    "app/services/epin_service.py",
    "app/services/money_request_service.py",
    "app/api/v1/endpoints/bills.py",
    "app/api/v1/endpoints/transfers.py",
    "app/api/v1/endpoints/wallet.py",
]
# ``x.balance`` or ``svc.balance(user_id=...)`` on either side of < <= > >=,
# also with something subtracted first (``w.balance - fee < amount``).
# Comparisons with a KYC cap are about the cap, not spending, and are allowed.
# Known limit: a comparison split across lines is not seen.
_RAW_CHECK = re.compile(
    r"\.balance\b(\(.*\))?(\s*-\s*[\w.()]+)*\s*[<>]=?|[<>]=?\s*[\w.]*\.balance\b"
)
_CAP = re.compile(r"\bcap\b|balance_cap")


def test_source_sweep_catches_a_raw_balance_check():
    for line in (
        "    if wallet_svc.balance(user_id=UUID(str(user.id))) < body.amount:",
        "if wallet is None or wallet.balance < amount:",
        "if amount > w.balance:",
        "if w.balance - fee < amount:",
        "if wallet.balance - held - fee >= amount:",
    ):
        assert _RAW_CHECK.search(line), line
    assert not _RAW_CHECK.search("if wallets.available_balance(user_id=u) < quote.total:")
    # Only a real cap comparison is exempt, not any line containing "cap".
    assert _CAP.search("if w.balance + amount > w.balance_cap:")
    assert not _CAP.search("if captured.balance < amount:")


def test_every_outbound_path_uses_available_balance_source_sweep():
    root = Path(__file__).resolve().parents[2]
    offenders = []
    for rel in _OUTBOUND:
        for n, line in enumerate((root / rel).read_text().splitlines(), 1):
            code = line.split("#", 1)[0]
            if _RAW_CHECK.search(code) and not _CAP.search(code):
                offenders.append(f"{rel}:{n}: {line.strip()}")
    assert offenders == [], "outbound checks must use available_balance:\n" + "\n".join(offenders)


# ── lead condition 1: pocket money is never spent by an ordinary debit ───────


def test_unforced_debit_into_pockets_is_refused_and_nothing_moves(env):
    """Whatever the caller asked about holds, ``debit`` without a named
    ``forced`` cause refuses to go into pocket money (and so never runs the
    shortfall rule)."""
    env.db.query(Wallet).filter_by(user_id=env.a).update({"pockets_total": Decimal("4900.00")})
    env.db.commit()
    ws = WalletService(db=env.db)
    for respect_holds in (False, True):
        with pytest.raises(InsufficientBalance):
            ws.debit(user_id=env.a, amount=Decimal("100.01"), respect_holds=respect_holds)
    env.db.expire_all()
    w = env.db.query(Wallet).filter_by(user_id=env.a).one()
    assert (w.balance, w.pockets_total) == (Decimal("5000.00"), Decimal("4900.00"))
    ws.debit(user_id=env.a, amount=Decimal("100.00"))  # exactly the free money


_DEBIT_CALL = re.compile(r"\.debit\(")


def _calls(text: str):
    """Yield (line number, full call text) for each ``.debit(`` call."""
    for m in _DEBIT_CALL.finditer(text):
        depth, i = 0, m.end() - 1
        while True:
            depth += {"(": 1, ")": -1}.get(text[i], 0)
            if depth == 0:
                break
            i += 1
        yield text.count("\n", 0, m.start()) + 1, text[m.start() : i + 1]


def test_every_wallet_debit_is_a_checked_spend_or_names_its_forced_cause():
    """Each ``WalletService.debit`` caller is either a customer spend that
    checks holds and pockets (``respect_holds=True``) or a debit that cannot be
    refused and says why (``forced=ForcedDebit.<cause>``). A new caller with
    neither fails here, so it cannot reach pocket money by default."""
    root = Path(__file__).resolve().parents[2]
    seen, offenders = [], []
    for path in sorted((root / "app").rglob("*.py")):
        text = path.read_text()
        for n, call in _calls(text):
            if call.startswith(".debit(self") or "def debit" in text.splitlines()[n - 1]:
                continue
            rel = f"{path.relative_to(root)}:{n}"
            seen.append(rel)
            if "respect_holds=True" not in call and "forced=ForcedDebit." not in call:
                offenders.append(rel)
    assert offenders == [], "debit callers without a check or a forced cause: " + str(offenders)
    assert len(seen) >= 8, seen  # the sweep really found the callers


def test_every_purchase_debits_through_the_bill_service():
    """Gift cards, betting and ePIN buy through ``BillService``: its two debit
    points (``debit_for_purchase`` on Anchor, ``debit(respect_holds=True)`` on
    Paystack) are the only ones, so the behaviour tests above cover them all."""
    root = Path(__file__).resolve().parents[2]
    for rel in (
        "app/services/gift_card_service.py",
        "app/services/betting_service.py",
        "app/services/epin_service.py",
    ):
        text = (root / rel).read_text()
        assert ".debit(" not in text and "debit_for_purchase(" not in text, rel
    users = sorted(
        str(p.relative_to(root))
        for p in (root / "app").rglob("*.py")
        if "debit_for_purchase(" in p.read_text() and p.name != "anchor_money_service.py"
    )
    # The virtual card fee (cards C3) is the one other Anchor purchase debit. The
    # spendable check (holds, pockets, money on its way out) is inside
    # ``debit_for_purchase`` itself, so the behaviour tests above cover it too.
    assert users == ["app/services/bill_service.py", "app/services/card_service.py"]
