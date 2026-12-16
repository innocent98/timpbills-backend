from decimal import Decimal
from uuid import uuid4

from app.db.models._enums import TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User


def make_user(db):
    s = uuid4().hex[:8]
    u = User(
        email=f"p2p_{s}@example.com",
        phone=f"+234803{s[:7]}",
        full_name="P2P Test",
        password_hash="x",
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def make_tx(db, user, tx_type=TransactionType.p2p_sent):
    tx = Transaction(
        user_id=user.id,
        reference=f"ref_{uuid4().hex}",
        type=tx_type,
        amount=Decimal("100.00"),
    )
    db.add(tx)
    db.commit()
    db.refresh(tx)
    return tx
