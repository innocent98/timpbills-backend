"""Favourites: a user's saved Timpbills people and bank accounts (max 50).

Private to the owner: every query filters on ``user_id``. A Timpbills favourite
keeps only the other user's id and reads name and account number live, through
the same reachability rule as a lookup, so a person who can no longer receive
shows as "Timpbills user" with no account number or ref (and can be removed).
Adding is idempotent per person / per bank account.
"""

from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.anchor_account import AnchorAccount
from app.db.models.favourite import KIND_BANK, KIND_TIMPBILLS, MAX_FAVOURITES, Favourite
from app.db.models.user import User
from app.services.anchor_money_errors import PaymentsUnavailable
from app.services.anchor_rollout import anchor_enabled_for
from app.services.bank_transfer_lookup_service import BankTransferLookupService
from app.services.p2p_errors import BankNotSupported
from app.services.p2p_recipient_service import FALLBACK_NAME, P2PRecipientService, display_name
from app.utils.masking import mask_account_number


class FavouritesLimit(Exception):
    """The user already has MAX_FAVOURITES saved."""


class FavouriteNotFound(Exception):
    """Unknown id, or not the caller's: one answer for both."""


class FavouritesService:
    def __init__(
        self, db: Session, recipients: P2PRecipientService, lookup: BankTransferLookupService
    ) -> None:
        self._db = db
        self._recipients = recipients
        self._lookup = lookup

    # reading ----------------------------------------------------------

    def list(self, user: User) -> list[dict]:
        rows = (
            self._db.query(Favourite)
            .filter(Favourite.user_id == user.id)
            .order_by(Favourite.created_at.desc(), Favourite.id.desc())
            .limit(MAX_FAVOURITES)
            .all()
        )
        person_ids = [r.counterparty_user_id for r in rows if r.kind == KIND_TIMPBILLS]
        people: dict[UUID, User] = {}
        numbers: dict[UUID, str | None] = {}
        if person_ids:
            people = {
                u.id: u
                for u in self._recipients.reachable_users(user.id)
                .filter(User.id.in_(person_ids))
                .all()
                if anchor_enabled_for(self._db, u)
            }
            numbers = dict(
                self._db.query(AnchorAccount.user_id, AnchorAccount.account_number)
                .filter(AnchorAccount.user_id.in_(list(people)))
                .all()
            )
        return [self._view(user, r, people, numbers) for r in rows]

    def _view(self, caller: User, row: Favourite, people, numbers) -> dict:
        if row.kind == KIND_BANK:
            return {
                "id": str(row.id),
                "kind": KIND_BANK,
                "name": row.name,
                "account_number": row.account_number,
                "bank_code": row.bank_code,
                "bank_name": row.bank_name,
                "recipient_ref": None,
            }
        person = people.get(row.counterparty_user_id)
        if person is None:  # cannot receive any more: neutral, nothing identifying
            return {
                "id": str(row.id),
                "kind": KIND_TIMPBILLS,
                "name": FALLBACK_NAME,
                "account_number": None,
                "bank_code": None,
                "bank_name": None,
                "recipient_ref": None,
            }
        return {
            "id": str(row.id),
            "kind": KIND_TIMPBILLS,
            "name": display_name(person),
            # Masked on purpose: a favourite is added from a lookup ref, and the
            # lookup answers name + ref only. The ref is all a send needs.
            "account_number": mask_account_number(numbers.get(person.id)),
            "bank_code": None,
            "bank_name": None,
            "recipient_ref": self._recipients.issue_ref(caller.id, person.id),
        }

    # adding -----------------------------------------------------------

    def _lock_and_count(self, user: User) -> int:
        # Serialise this user's adds so two requests cannot both pass the cap.
        self._db.query(User.id).filter(User.id == user.id).with_for_update().first()
        return self._db.query(Favourite).filter(Favourite.user_id == user.id).count()

    def _save(self, user: User, existing_q, new: Favourite) -> tuple[Favourite, bool]:
        count = self._lock_and_count(user)
        existing = existing_q.first()
        if existing is not None:
            return existing, False
        if count >= MAX_FAVOURITES:
            raise FavouritesLimit()
        try:
            with self._db.begin_nested():
                self._db.add(new)
            self._db.commit()
        except IntegrityError:
            self._db.rollback()  # a parallel add of the same target won the race
            winner = existing_q.first()
            if winner is None:
                raise
            return winner, False
        return new, True

    def add_timpbills(self, user: User, recipient_ref: str) -> tuple[dict, bool]:
        """Raises RecipientExpired (bad / foreign / old ref) or RecipientNotFound
        (person cannot receive, or is the caller)."""
        person_id = self._recipients.read_ref(recipient_ref, user.id)
        person = self._recipients.resolve_by_id(person_id, user.id)
        q = self._db.query(Favourite).filter(
            Favourite.user_id == user.id,
            Favourite.kind == KIND_TIMPBILLS,
            Favourite.counterparty_user_id == person.id,
        )
        row, created = self._save(
            user,
            q,
            Favourite(
                user_id=user.id,
                kind=KIND_TIMPBILLS,
                counterparty_user_id=person.id,
                name=display_name(person),
            ),
        )
        log.info("favourite add kind=timpbills user=%s created=%s", user.id, created)
        return self._one(user, row), created

    async def add_bank(
        self,
        user: User,
        *,
        beneficiary_ref: str | None,
        account_number: str | None,
        bank_code: str | None,
        name: str | None,
    ) -> tuple[dict, bool]:
        """Raises BeneficiaryExpired (bad / foreign / old ref) or BankNotSupported
        (typed code not in our bank list)."""
        if beneficiary_ref is not None:
            ben = self._lookup.read_beneficiary_ref(beneficiary_ref, user.id)
            code, number = ben.bank_code, ben.account_number
            label, bank_name = " ".join(ben.account_name.split())[:120], ben.bank_name[:120]
        else:
            assert account_number and bank_code and name
            code, number, label = bank_code, account_number, name
            bank_name = await self._bank_name(code)
        q = self._db.query(Favourite).filter(
            Favourite.user_id == user.id,
            Favourite.kind == KIND_BANK,
            Favourite.bank_code == code,
            Favourite.account_number == number,
        )
        row, created = self._save(
            user,
            q,
            Favourite(
                user_id=user.id,
                kind=KIND_BANK,
                name=label or FALLBACK_NAME,
                account_number=number,
                bank_code=code,
                bank_name=bank_name,
            ),
        )
        log.info("favourite add kind=bank user=%s created=%s", user.id, created)
        return self._one(user, row), created

    async def _bank_name(self, code: str) -> str | None:
        """The name from our own bank list; never taken from the client. When
        the list is unavailable the favourite is saved without a bank name."""
        try:
            banks = await self._lookup.banks()
        except PaymentsUnavailable:
            return None
        for b in banks:
            if b["code"] == code:
                return str(b["name"])[:120]
        raise BankNotSupported()

    def _one(self, user: User, row: Favourite) -> dict:
        found = [v for v in self.list(user) if v["id"] == str(row.id)]
        return found[0]

    # removing ---------------------------------------------------------

    def delete(self, user: User, favourite_id: str) -> str:
        try:
            fid = UUID(favourite_id)
        except ValueError:
            raise FavouriteNotFound() from None
        row = (
            self._db.query(Favourite)
            .filter(Favourite.id == fid, Favourite.user_id == user.id)
            .first()
        )
        if row is None:
            raise FavouriteNotFound()
        self._db.delete(row)
        self._db.commit()
        return str(fid)
