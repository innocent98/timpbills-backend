"""reconcile_dva_funding re-drives a stuck DVA credit for an Anchor wallet by
forwarding it through Master (L11), never by crediting the mirror."""

from decimal import Decimal

from app.db.models._enums import (
    BookPurpose,
    BookStatus,
    TransactionStatus,
    WalletProvider,
)
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.transaction import Transaction
from app.db.models.wallet import Wallet
from tests.workers.test_reconcile_dva_funding import (
    _run_sweep,
    _seed_funding_tx,
    _seed_user_wallet,
)


def test_stuck_credit_on_anchor_wallet_is_forwarded_not_credited(db_session, monkeypatch):
    from app.workers.tasks import anchor_tasks

    sent: list[str] = []
    monkeypatch.setattr(
        anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: sent.append(rid)
    )
    user, wallet = _seed_user_wallet(db_session, balance="100.00")
    wallet.provider = WalletProvider.anchor
    db_session.commit()
    tx = _seed_funding_tx(db_session, user, amount="5000.00")

    assert _run_sweep(db_session)["recovered"] == 1
    db_session.expire_all()
    assert db_session.query(Wallet).filter_by(user_id=user.id).one().balance == Decimal("100.00")
    fresh = db_session.query(Transaction).filter_by(id=tx.id).one()
    assert fresh.status == TransactionStatus.processing
    assert fresh.meta["forwarded_to_anchor"] is True
    (book,) = db_session.query(AnchorBookTransfer).filter_by(user_id=user.id).all()
    assert book.purpose == BookPurpose.dva_forward and book.status == BookStatus.queued
    assert book.amount_kobo == 500_000 and sent == [str(book.id)]

    # a second tick finds nothing pending: no second forward
    assert _run_sweep(db_session)["checked"] == 0
    assert db_session.query(AnchorBookTransfer).filter_by(user_id=user.id).count() == 1


def test_sweep_locks_the_wallet_before_the_transaction_row(db_session):
    """Same order as the live webhook (wallet, then tx): the reverse can deadlock."""
    from sqlalchemy import event

    user, _wallet = _seed_user_wallet(db_session, balance="100.00")
    _seed_funding_tx(db_session, user, amount="5000.00")
    locked: list[str] = []

    @event.listens_for(db_session, "do_orm_execute")
    def _spy(state):
        stmt = state.statement
        if state.is_select and getattr(stmt, "_for_update_arg", None) is not None:
            names = [d["entity"].__name__ for d in stmt.column_descriptions if d.get("entity")]
            locked.extend(names)

    try:
        assert _run_sweep(db_session)["recovered"] == 1
    finally:
        event.remove(db_session, "do_orm_execute", _spy)
    assert locked.index("Wallet") < locked.index("Transaction")
