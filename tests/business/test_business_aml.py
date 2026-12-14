"""Task B6: AML for business accounts (Review Focus 5).

Officer and name screening, the risk rating, the ₦10,000,000 corporate
threshold, suspension and the account freeze, the periodic review and the four
business monitoring rules. Placeholder identity numbers only.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.aml_alert import AmlAlert
from app.db.models.aml_case import AmlCase
from app.db.models.business import Business
from app.db.models.business_account import BusinessAccount
from app.db.models.business_ledger_entry import BusinessLedgerEntry
from app.db.models.business_officer import BusinessOfficer
from app.db.models.screening_result import ScreeningResult
from app.db.models.user import User
from app.db.models.watchlist_entry import WatchlistEntry
from app.integrations.anchor.fake_business import reset_fake_business_anchor
from app.schemas.business import OfficerCreate
from app.services import business_freeze_service as freeze
from app.services import business_review_service as reviews
from app.services import business_risk_service as risk
from app.services import business_screening as screening
from app.services import user_access_service as access
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.aml import screening as screening_engine
from app.services.aml import str_export, watchlist_service
from app.services.aml.engine import Engine
from app.services.aml.screening import ScreeningMatch, entry_key
from app.services.business_account_service import BusinessAccountService
from app.services.business_compliance_service import BusinessComplianceService, ComplianceError
from app.services.business_kyb import BusinessKybService
from app.services.business_service import BusinessError, BusinessService
from tests.business._factories import (
    OWNER2_BVN,
    make_business,
    make_officer,
    make_user,
    officer_payload,
)
from tests.business.test_business_kyb import FILE_DOCS, _on, _ready
from tests.services.aml._data import seed_rules

API = "/api/v1/admin/businesses"
CSRF = {"X-CSRF-Token": "csrf-test-token"}
REQUIRED = [*FILE_DOCS, "RC_NUMBER", "TIN"]


@pytest.fixture
def fake():
    return reset_fake_business_anchor()


def _admin(db, role: AdminRole = AdminRole.compliance) -> AdminUser:
    a = AdminUser(
        email=f"{uuid.uuid4().hex[:8]}@example.com",
        password_hash="x",
        full_name="Placeholder",
        role=role,
    )
    db.add(a)
    db.commit()
    return a


def _listed(db, name: str, list_type: str = "sanctions") -> None:
    key, display = entry_key("name", name)
    db.add(
        WatchlistEntry(
            kind="name",
            value_key=key,
            display=display,
            list_type=list_type,
            note="test entry",
            added_by=_admin(db).id,
        )
    )
    db.commit()


def _r13(db, business: Business) -> list[AmlAlert]:
    return [
        a
        for a in db.query(AmlAlert).filter(AmlAlert.rule_code == "R13").all()
        if a.context.get("business_id") == str(business.id)
    ]


def _officer(db, business: Business, first_name: str) -> BusinessOfficer:
    return (
        db.query(BusinessOfficer)
        .filter_by(business_id=business.id, first_name=first_name, removed_at=None)
        .one()
    )


def _account(db, business: Business, deposit: str | None = None) -> BusinessAccount:
    acct = BusinessAccount(
        business_id=business.id,
        anchor_deposit_account_id=deposit or f"dep-{uuid.uuid4().hex[:12]}",
        account_number_masked="******0000",
    )
    db.add(acct)
    db.commit()
    return acct


def _money_in(db, acct: BusinessAccount, amount: str, *, at: datetime, payer: User | None = None):
    db.add(
        BusinessLedgerEntry(
            business_account_id=acct.id,
            amount=Decimal(amount),
            source="merchant_qr",
            payer_user_id=payer.id if payer else None,
            created_at=at,
        )
    )
    db.commit()


async def _active(db, fake) -> tuple[Business, BusinessAccount]:
    """An active business with its fake Anchor account."""
    _on(db)
    b = _ready(db)
    b = await BusinessKybService(db, fake).send_to_anchor(b.id)
    acct = await BusinessAccountService(db, fake).open_account(b.id)
    db.refresh(b)
    assert acct is not None and b.status == "active"
    return b, acct


# ── screening ───────────────────────────────────────────────────────────────


def test_officers_screened_on_submit_and_change(db_session):
    db = db_session
    _on(db)
    _listed(db, "Chidi Placeholder", "internal")
    b = _ready(db, status="changes_requested")
    owner = db.get(User, b.owner_user_id)
    service = BusinessService(db)

    with pytest.raises(BusinessError) as exc:
        service.submit(owner, b.id, REQUIRED)
    assert exc.value.code == "SUBMIT_INCOMPLETE"
    chidi = _officer(db, b, "Chidi")
    assert chidi.screening == "possible_match"
    assert _officer(db, b, "Adaeze").screening == "clear"
    assert screening.business_name_status(db, b.id) == "clear"
    [alert] = _r13(db, b)
    assert alert.user_id == owner.id and alert.context["officer_id"] == str(chidi.id)
    # The customer is told only that details are still being looked at.
    assert "screen" not in str(service.officer_view(chidi, owner.id)).lower()

    # A change screens too.
    _listed(db, "Bola Placeholder", "internal")
    added = service.add_officer(owner, b.id, OfficerCreate(**officer_payload(bvn="22200000044")))
    assert added.screening == "possible_match"


def test_name_match_blocks_submit_with_neutral_words(db_session):
    db = db_session
    _on(db)
    _listed(db, "Placeholder Traders Ltd", "internal")
    b = _ready(db, status="changes_requested")
    owner = db.get(User, b.owner_user_id)
    with pytest.raises(BusinessError) as exc:
        BusinessService(db).submit(owner, b.id, REQUIRED)
    assert exc.value.details["missing"] == [
        {
            "code": "BUSINESS_DETAILS_PENDING",
            "message": "We are still checking some details. Please try again later.",
        }
    ]


def test_decided_match_is_not_raised_again_for_the_same_person(db_session):
    db = db_session
    _on(db)
    _listed(db, "Chidi Placeholder", "internal")
    b = _ready(db, status="changes_requested")
    admin = _admin(db)
    screening.screen_all(db, b)
    old = _officer(db, b, "Chidi")
    rows = screening.resolve_rows(
        db,
        subject_type=screening.OFFICER_SUBJECT,
        subject_ids=screening.officer_subject_ids(db, old),
        resolution=screening.FALSE_POSITIVE,
        admin_id=admin.id,
        note="different person",
    )
    assert len(rows) == 1
    old.removed_at = datetime.now(UTC)
    db.commit()
    again = make_officer(
        db, b, bvn=OWNER2_BVN, first_name="Chidi", is_owner=True, is_director=False
    )
    screening.screen_officer(db, b, again)
    assert again.screening == "clear" and len(_r13(db, b)) == 1


def test_confirmed_sanctions_match_is_raised_again_after_remove_and_add(db_session):
    db = db_session
    _on(db)
    _listed(db, "Chidi Placeholder")
    b = _ready(db, status="changes_requested")
    screening.screen_all(db, b)
    old = _officer(db, b, "Chidi")
    screening.resolve_rows(
        db,
        subject_type=screening.OFFICER_SUBJECT,
        subject_ids=screening.officer_subject_ids(db, old),
        resolution=screening.CONFIRMED,
        admin_id=_admin(db).id,
        note="same person",
    )
    old.screening = "confirmed_match"
    old.removed_at = datetime.now(UTC)
    db.commit()
    again = make_officer(
        db, b, bvn=OWNER2_BVN, first_name="Chidi", is_owner=True, is_director=False
    )
    screening.screen_officer(db, b, again)
    assert again.screening == "possible_match"


@pytest.mark.parametrize(("pep", "expected"), [(True, "clear"), (False, "possible_match")])
def test_only_a_pep_acceptance_is_remembered_from_a_confirmed_row(db_session, pep, expected):
    """A sanctions decision also closes the rows of the person's other records,
    which are never marked confirmed themselves."""
    db = db_session
    _on(db)
    _listed(db, "Chidi Placeholder", "pep" if pep else "sanctions")
    b = _ready(db, status="changes_requested")
    screening.screen_all(db, b)
    old = _officer(db, b, "Chidi")
    screening.resolve_rows(
        db,
        subject_type=screening.OFFICER_SUBJECT,
        subject_ids=screening.officer_subject_ids(db, old),
        resolution=screening.CONFIRMED,
        admin_id=_admin(db).id,
        note="same person",
        pep=pep,
    )
    old.removed_at = datetime.now(UTC)  # still "possible_match" itself
    db.commit()
    again = make_officer(
        db, b, bvn=OWNER2_BVN, first_name="Chidi", is_owner=True, is_director=False
    )
    screening.screen_officer(db, b, again)
    assert again.screening == expected


def test_false_positive_does_not_carry_to_another_name(db_session, monkeypatch):
    """A provider that matches loosely may return one entry for two names."""

    class Loose:
        name = "loose"

        def screen(self, name, dob, ids):
            return [
                ScreeningMatch(
                    source="loose",
                    list_type="sanctions",
                    kind="name",
                    display="Entry One",
                    entry_id="e1",
                )
            ]

    monkeypatch.setattr(screening_engine, "get_provider", lambda _db: Loose())
    db = db_session
    b = make_business(db, make_user(db))
    screening.screen_business_name(db, b)
    screening.resolve_rows(
        db,
        subject_type=screening.BUSINESS_SUBJECT,
        subject_ids=[str(b.id)],
        resolution=screening.FALSE_POSITIVE,
        admin_id=_admin(db).id,
        note="different company",
    )
    screening.screen_business_name(db, b)  # same name: not raised again
    assert screening.business_name_status(db, b.id) == "clear"
    b.legal_name = "Another Placeholder Ltd"
    screening.screen_business_name(db, b)
    assert screening.business_name_status(db, b.id) == "possible_match"


def test_officer_with_an_open_match_cannot_be_removed(db_session):
    db = db_session
    _on(db)
    _listed(db, "Chidi Placeholder", "internal")
    b = _ready(db, status="changes_requested")
    owner = db.get(User, b.owner_user_id)
    screening.screen_all(db, b)
    db.commit()
    with pytest.raises(BusinessError) as exc:
        BusinessService(db).remove_officer(owner, b.id, _officer(db, b, "Chidi").id)
    assert exc.value.code == "OFFICER_DETAILS_PENDING" and exc.value.status == 409
    assert _officer(db, b, "Chidi").removed_at is None


@pytest.mark.parametrize(
    "status",
    [
        "draft",
        "submitted",
        "changes_requested",
        "kyb_submitted",
        "awaiting_documents",
        "kyb_manual_review",
        "kyb_rejected",
    ],
)
def test_sanctions_match_rejects_from_every_state_before_verification(db_session, status):
    db = db_session
    _listed(db, "Placeholder Traders Ltd")
    b = make_business(db, make_user(db), status=status)
    screening.screen_business_name(db, b)
    db.commit()
    BusinessComplianceService(db).name_screening_decision(
        _admin(db), b.id, decision="sanctions", note="listed company"
    )
    db.expire_all()
    assert db.get(Business, b.id).status == "rejected"
    assert db.query(AmlCase).count() == 1


@pytest.mark.parametrize("status", ["verified", "active", "under_review"])
def test_suspend_and_lift_return_to_where_it_was(db_session, monkeypatch, status):
    db = db_session
    monkeypatch.setattr(freeze, "enqueue_business", lambda _id: None)
    b = make_business(db, make_user(db), status=status)
    service = BusinessComplianceService(db)
    admin = _admin(db)
    service.suspend(admin, b.id, reason_code="customer_request", note="owner asked us")
    assert db.get(Business, b.id).status == "suspended"
    service.reactivate(admin, b.id, note="owner asked us again")
    assert db.get(Business, b.id).status == status


def test_lift_with_an_account_never_leaves_it_waiting_as_verified(db_session, monkeypatch):
    db = db_session
    monkeypatch.setattr(freeze, "enqueue_business", lambda _id: None)
    b = make_business(db, make_user(db), status="verified")
    service = BusinessComplianceService(db)
    admin = _admin(db)
    service.suspend(admin, b.id, reason_code="customer_request", note="owner asked us")
    _account(db, b)  # opened while it was suspended
    service.reactivate(admin, b.id, note="owner asked us again")
    assert db.get(Business, b.id).status == "active"


def test_business_match_is_not_resolved_from_the_watch_list_screen(db_session):
    db = db_session
    _on(db)
    _listed(db, "Placeholder Traders Ltd", "internal")
    b = _ready(db)
    screening.screen_business_name(db, b)
    db.commit()
    row = db.query(ScreeningResult).filter_by(subject_type="business").one()
    with pytest.raises(watchlist_service.ScreeningError) as exc:
        watchlist_service.resolve_screening(
            db,
            actor=_admin(db),
            result_id=row.id,
            resolution="false_positive",
            note="not them",
        )
    assert exc.value.code == "SCREENING_DECIDE_ON_BUSINESS"


@pytest.mark.asyncio
async def test_confirmed_sanctions_match_rejects_and_opens_case(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    _on(db)
    _listed(db, "Chidi Placeholder")
    b = _ready(db)
    screening.screen_all(db, b)
    db.commit()
    chidi = _officer(db, b, "Chidi")
    await login_admin(role=AdminRole.compliance)

    r = await client.post(
        f"{API}/{b.id}/officers/{chidi.id}/screening",
        json={"decision": "sanctions", "note": "same person, same birth date"},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["status"] == "rejected" and data["risk_rating"] == "high"
    db.expire_all()
    case = db.query(AmlCase).one()
    assert case.user_id == b.owner_user_id and case.priority == "high"


@pytest.mark.asyncio
async def test_name_sanctions_match_suspends_a_verified_business(db_session, fake, monkeypatch):
    db = db_session
    queued: list = []
    monkeypatch.setattr(freeze, "enqueue_business", queued.append)
    b, acct = await _active(db, fake)
    _listed(db, "Placeholder Traders Ltd")
    admin = _admin(db)
    service = BusinessComplianceService(db)
    service.rescreen(admin, b.id)

    service.name_screening_decision(admin, b.id, decision="sanctions", note="listed company")
    db.refresh(b)
    assert b.status == "suspended" and b.compliance_suspend_reason == "sanctions_match"
    assert queued == [b.id]
    assert await freeze.converge(db, fake, b.id) == "frozen"
    with pytest.raises(ComplianceError) as exc:
        service.reactivate(admin, b.id, note="please lift")
    assert exc.value.code == "BUSINESS_SANCTIONS_CONFIRMED"


@pytest.mark.asyncio
async def test_account_opened_while_suspended_is_frozen_at_once(db_session, fake, monkeypatch):
    db = db_session
    queued: list = []
    monkeypatch.setattr(freeze, "enqueue_business", queued.append)
    _on(db)
    b = _ready(db)
    b = await BusinessKybService(db, fake).send_to_anchor(b.id)
    assert b.status == "verified"
    service = BusinessAccountService(db, fake)

    async def suspend_meanwhile() -> None:
        BusinessComplianceService(db).suspend(
            _admin(db), b.id, reason_code="customer_request", note="owner asked us"
        )
        queued.clear()

    found = service._find_or_create

    async def find_then_suspend(customer_id):
        out = await found(customer_id)
        await suspend_meanwhile()
        return out

    monkeypatch.setattr(service, "_find_or_create", find_then_suspend)
    account = await service.open_account(b.id)
    assert account is not None and account.status == "frozen"
    assert queued == [b.id]


# ── risk rating ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"is_pep": True}, "pep_officer"),
        ({"nationality": "GH"}, "foreign_officer"),
        ({"screening": "possible_match"}, "screening_match"),
    ],
)
def test_risk_rules_raise_to_high_for_an_officer(db_session, change, reason):
    db = db_session
    b = make_business(db, make_user(db))
    officer = make_officer(db, b)
    assert risk.apply_rules(db, b) is False and b.risk_rating == "medium"
    for key, value in change.items():
        setattr(officer, key, value)
    assert risk.apply_rules(db, b) is True
    assert b.risk_rating == "high" and b.risk_reasons == [reason]


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"industry": "gaming_betting"}, "high_risk_industry"),
        ({"date_of_registration": date.today() - timedelta(days=30)}, "new_business"),
    ],
)
def test_risk_rules_raise_to_high_for_the_business(db_session, fields, reason):
    db = db_session
    b = make_business(db, make_user(db), **fields)
    make_officer(db, b)
    risk.apply_rules(db, b)
    assert b.risk_rating == "high" and b.risk_reasons == [reason]


@pytest.mark.asyncio
async def test_lowering_high_rating_needs_approval(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    b = make_business(db, make_user(db), industry="gaming_betting")
    make_officer(db, b)
    risk.apply_rules(db, b)
    db.commit()
    await login_admin(role=AdminRole.compliance)

    r = await client.post(
        f"{API}/{b.id}/risk-rating",
        json={"rating": "medium", "reason": "licensed and reviewed on site"},
        headers=CSRF,
    )
    assert r.status_code == 202, r.text
    approval_id = uuid.UUID(r.json()["data"]["approval"]["id"])
    db.expire_all()
    assert db.get(Business, b.id).risk_rating == "high"

    AdminApprovalService.approve(db, approver=_admin(db), approval_id=approval_id)
    db.expire_all()
    b = db.get(Business, b.id)
    assert b.risk_rating == "medium"
    # The reasons the second admin saw are accepted; a new one raises again.
    assert risk.apply_rules(db, b) is False and b.risk_rating == "medium"
    b.industry = "commerce_automobiles"
    assert risk.apply_rules(db, b) is True and b.risk_rating == "high"


def test_new_evidence_stops_a_pending_lowering(db_session):
    db = db_session
    b = make_business(db, make_user(db), industry="gaming_betting")
    officer = make_officer(db, b)
    risk.apply_rules(db, b)
    db.commit()
    approval = risk.change_rating(
        db,
        actor=_admin(db),
        business_id=b.id,
        rating="medium",
        reason="licensed and reviewed on site",
    )
    officer = db.get(BusinessOfficer, officer.id)
    officer.is_pep = True
    risk.apply_rules(db, db.get(Business, b.id))
    db.commit()
    with pytest.raises(AdminApprovalError) as exc:
        AdminApprovalService.approve(db, approver=_admin(db), approval_id=approval.id)
    assert exc.value.code == "RISK_RATING_NEW_EVIDENCE"


# ── corporate threshold ─────────────────────────────────────────────────────


def test_ctr_business_boundary_at_10_000_000(db_session):
    db = db_session
    b = make_business(db, make_user(db))
    acct = _account(db, b)
    day = datetime(2026, 12, 1, 10, tzinfo=UTC)
    _money_in(db, acct, "9999999.99", at=day)
    _money_in(db, acct, "10000000.00", at=day)
    out = str_export.ctr_rows(
        db, actor=_admin(db), date_from=date(2026, 12, 1), date_to=date(2026, 12, 1)
    )
    assert out["threshold"] == "5000000.00" and out["business_threshold"] == "10000000.00"
    [row] = out["items"]
    assert row["amount"] == "10000000.00" and row["account_type"] == "business"
    assert row["business_id"] == str(b.id) and row["business_name"] == b.legal_name


# ── suspension and the account freeze ───────────────────────────────────────


@pytest.mark.asyncio
async def test_owner_suspension_suspends_business_and_freezes_account(
    db_session, fake, monkeypatch
):
    db = db_session
    queued: list = []
    monkeypatch.setattr(access, "enqueue_business_freeze_sync", queued.append)
    b, acct = await _active(db, fake)
    owner = db.get(User, b.owner_user_id)
    admin = _admin(db)

    access.UserAccessService.suspend(
        db, actor=admin, user_id=owner.id, reason_code="fraud_suspected", note="reported"
    )
    assert queued == [owner.id]
    assert freeze.businesses_of(db, owner.id) == [b.id]
    assert await freeze.converge(db, fake, b.id) == "frozen"
    db.refresh(b)
    db.refresh(acct)
    assert b.status == "suspended" and b.suspended_from == "active"
    assert acct.status == "frozen" and acct.compliance_frozen_at is not None
    assert (await fake.get_account_freeze(acct.anchor_deposit_account_id))[0] is True


@pytest.mark.asyncio
async def test_reactivation_lifts_only_our_freeze(db_session, fake, monkeypatch):
    db = db_session
    monkeypatch.setattr(freeze, "enqueue_business", lambda _id: None)
    b, acct = await _active(db, fake)
    dep = acct.anchor_deposit_account_id
    admin = _admin(db)
    service = BusinessComplianceService(db)

    service.suspend(admin, b.id, reason_code="customer_request", note="owner asked us")
    assert await freeze.converge(db, fake, b.id) == "frozen"
    assert service.reactivate(admin, b.id, note="owner asked us again") is None
    assert await freeze.converge(db, fake, b.id) == "unfrozen"
    db.refresh(b)
    assert b.status == "active" and (await fake.get_account_freeze(dep))[0] is False

    # Anchor froze it first: our suspension must not lift theirs.
    await fake.freeze_account(dep, "placed by the partner bank")
    service.suspend(admin, b.id, reason_code="customer_request", note="owner asked us")
    assert await freeze.converge(db, fake, b.id) == "frozen_elsewhere"
    service.reactivate(admin, b.id, note="owner asked us again")
    assert await freeze.converge(db, fake, b.id) == "frozen_elsewhere"
    assert (await fake.get_account_freeze(dep))[0] is True
    db.refresh(acct)
    assert acct.status == "frozen"


@pytest.mark.asyncio
async def test_reactivating_a_fraud_suspension_needs_a_second_admin(db_session, fake, monkeypatch):
    db = db_session
    monkeypatch.setattr(freeze, "enqueue_business", lambda _id: None)
    b, _ = await _active(db, fake)
    admin = _admin(db)
    service = BusinessComplianceService(db)
    service.suspend(admin, b.id, reason_code="fraud_suspected", note="reports came in")

    approval = service.reactivate(admin, b.id, note="cleared after review")
    assert approval is not None and db.get(Business, b.id).status == "suspended"
    AdminApprovalService.approve(db, approver=_admin(db), approval_id=approval.id)
    db.expire_all()
    assert db.get(Business, b.id).status == "active"


# ── periodic review ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_periodic_review_opened_when_due(db_session, fake):
    db = db_session
    b, _ = await _active(db, fake)
    assert b.next_review_at is not None  # set at verification
    now = datetime.now(UTC)
    b.next_review_at = now - timedelta(days=1)
    db.commit()

    assert reviews.run_daily(db, now=now)["reviews"] == 1
    assert reviews.run_daily(db, now=now)["reviews"] == 0  # once per due date
    [alert] = db.query(AmlAlert).filter(AmlAlert.rule_code == "R20").all()
    assert alert.user_id == b.owner_user_id and alert.context["business_id"] == str(b.id)

    admin = _admin(db)
    BusinessComplianceService(db).complete_review(admin, b.id, note="details still right")
    db.expire_all()
    next_at = risk._aware(db.get(Business, b.id).next_review_at)
    assert next_at > now + timedelta(days=360)
    with pytest.raises(ComplianceError) as exc:
        BusinessComplianceService(db).complete_review(admin, b.id, note="again")
    assert exc.value.code == "BUSINESS_NO_REVIEW_DUE"


# ── monitoring rules ────────────────────────────────────────────────────────


def _run_rules(db, now: datetime) -> dict[str, AmlAlert]:
    _on(db, "aml_engine_mode", "live")
    seed_rules(db)
    Engine.run(db, now=now)
    return {
        a.rule_code: a
        for a in db.query(AmlAlert).filter(AmlAlert.rule_code.in_(("R16", "R17", "R18", "R19")))
    }


def test_business_rules_find_each_pattern(db_session, monkeypatch):
    from app.services.aml import engine as engine_mod

    monkeypatch.setattr(engine_mod, "_ops_alert", lambda kind, detail: None)
    db = db_session
    now = datetime.now(UTC)
    owner = make_user(db)
    b = make_business(
        db,
        owner,
        expected_monthly_volume="under_1m",
        date_of_registration=(now - timedelta(days=30)).date(),
    )
    acct = _account(db, b)
    for _ in range(10):  # new accounts, ₦1,200,000 in all
        _money_in(db, acct, "120000.00", at=now - timedelta(minutes=30), payer=make_user(db))
    for _ in range(3):
        _money_in(db, acct, "100.00", at=now - timedelta(minutes=20), payer=owner)

    found = _run_rules(db, now)
    assert set(found) == {"R16", "R17", "R18", "R19"}
    assert all(a.user_id == owner.id for a in found.values())
    assert all(a.context["business_id"] == str(b.id) for a in found.values())


def test_business_rules_stay_quiet_for_ordinary_trade(db_session, monkeypatch):
    from app.services.aml import engine as engine_mod

    monkeypatch.setattr(engine_mod, "_ops_alert", lambda kind, detail: None)
    db = db_session
    now = datetime.now(UTC)
    b = make_business(db, make_user(db))
    acct = _account(db, b)
    old = make_user(db, created_at=now - timedelta(days=400))
    for _ in range(12):
        _money_in(db, acct, "5000.00", at=now - timedelta(minutes=30), payer=old)
    assert _run_rules(db, now) == {}
