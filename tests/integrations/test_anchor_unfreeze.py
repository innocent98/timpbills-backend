"""AnchorClient freeze, unfreeze and frozen-state read (AML Task 5b).

Bodies and error strings are structural copies of the sandbox captures in
docs/research/anchor-sandbox-captures/2026-12-09-aml-5b/ (see
docs/research/anchor-sandbox-freeze-unfreeze.md); ids are placeholders.
"""

import json

import httpx
import pytest

from app.core.config import settings
from app.integrations.anchor import client as anchor_client
from app.integrations.anchor.client import AnchorClient
from app.integrations.anchor.errors import AnchorError, AnchorUnavailable
from app.integrations.anchor.fake import FakeAnchorClient

ACCT = "17961631169632-anc_acc"


def _key() -> str:
    return "-".join(["anchor", "unit", "placeholder"])


@pytest.fixture
def make_client(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_API_KEY", _key())
    monkeypatch.setattr(settings, "ANCHOR_BASE_URL", "https://anchor.test")

    async def fake_sleep(s):
        return None

    monkeypatch.setattr(anchor_client, "_sleep", fake_sleep)

    def build(handler):
        mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(anchor_client, "_shared_client", mock)
        return AnchorClient()

    return build


def _err(detail: str) -> dict:
    return {"errors": [{"title": "Bad Request", "status": "400", "detail": detail}]}


def _account(frozen: bool) -> dict:
    attrs = {
        "frozen": frozen,
        "frozenBy": "CUSTOMER",
        "status": "ACTIVE",
        "accountName": "REDACTED",
        "accountNumber": "******7311",
    }
    if frozen:
        attrs["freezeReason"] = "FRAUD"
    return {"data": {"id": ACCT, "type": "DepositAccount", "attributes": attrs}}


# ----- freeze ----------------------------------------------------------------------


async def test_freeze_sends_the_chosen_reason(make_client):
    seen = {}

    def handler(request):
        seen.update(path=request.url.path, body=json.loads(request.content))
        return httpx.Response(200, json=_account(True))

    froze = await make_client(handler).freeze_account(
        ACCT, "aml_fraud_suspected", freeze_reason="FRAUD"
    )
    assert froze is True  # this call froze it
    assert seen["path"] == f"/api/v1/accounts/{ACCT}/freeze"
    assert seen["body"] == {
        "data": {
            "type": "DepositAccount",
            "attributes": {"freezeReason": "FRAUD", "freezeDescription": "aml_fraud_suspected"},
        }
    }


async def test_freeze_defaults_to_other(make_client):
    seen = {}

    def handler(request):
        seen.update(body=json.loads(request.content))
        return httpx.Response(200, json=_account(True))

    await make_client(handler).freeze_account(ACCT, "account_closed")
    assert seen["body"]["data"]["attributes"]["freezeReason"] == "OTHER"


async def test_freeze_an_already_frozen_account_is_success(make_client):
    """Capture 03: 400 "Account is already frozen" means the goal is met, but the
    freeze is someone else's (or an earlier one): False, so the caller never claims it."""
    client = make_client(lambda r: httpx.Response(400, json=_err("Account is already frozen")))
    assert await client.freeze_account(ACCT, "aml_other") is False


async def test_freeze_rejects_a_reason_outside_the_enum_before_calling():
    with pytest.raises(ValueError):
        await AnchorClient.__new__(AnchorClient).freeze_account(
            ACCT, "x", freeze_reason="SUSPICIOUS_ACTIVITY"
        )


async def test_freeze_unknown_account_raises(make_client):
    client = make_client(lambda r: httpx.Response(400, json=_err("Invalid Account Id.")))
    with pytest.raises(AnchorError) as ei:
        await client.freeze_account(ACCT, "aml_other")
    assert ei.value.status == 400


# ----- unfreeze --------------------------------------------------------------------


async def test_unfreeze_puts_the_id_in_the_body(make_client):
    seen = {}

    def handler(request):
        seen.update(method=request.method, path=request.url.path, body=json.loads(request.content))
        return httpx.Response(200, json=_account(False))

    assert await make_client(handler).unfreeze_account(ACCT) is None
    assert seen == {
        "method": "POST",
        "path": "/api/v1/accounts/unfreeze",
        "body": {"data": {"id": ACCT, "type": "DepositAccount", "attributes": {}}},
    }


async def test_unfreeze_an_account_that_is_not_frozen_is_success(make_client):
    """Capture 06: 400 "Account not frozen"."""
    client = make_client(lambda r: httpx.Response(400, json=_err("Account not frozen")))
    assert await client.unfreeze_account(ACCT) is None


async def test_unfreeze_unavailable_raises(make_client):
    client = make_client(lambda r: httpx.Response(503, text="down"))
    with pytest.raises(AnchorUnavailable):
        await client.unfreeze_account(ACCT)


# ----- read state ------------------------------------------------------------------


@pytest.mark.parametrize("frozen", [True, False])
async def test_get_account_frozen_reads_the_flag(make_client, frozen):
    seen = {}

    def handler(request):
        seen.update(method=request.method, path=request.url.path)
        return httpx.Response(200, json=_account(frozen))

    assert await make_client(handler).get_account_frozen(ACCT) is frozen
    assert seen == {"method": "GET", "path": f"/api/v1/accounts/{ACCT}"}


async def test_get_account_freeze_returns_flag_and_description(make_client):
    body = _account(True)
    body["data"]["attributes"]["freezeDescription"] = "aml_mule_activity"
    client = make_client(lambda r: httpx.Response(200, json=body))
    assert await client.get_account_freeze(ACCT) == (True, "aml_mule_activity")


async def test_get_account_frozen_unreadable_raises(make_client):
    client = make_client(lambda r: httpx.Response(200, json={"data": {"id": ACCT}}))
    with pytest.raises(AnchorError):
        await client.get_account_frozen(ACCT)


# ----- fake matches the sandbox ----------------------------------------------------


async def test_fake_freeze_and_unfreeze_are_idempotent_and_block_both_ways():
    fake = FakeAnchorClient()
    acct = fake.add_deposit_account("fake-aml-1-anc_acc")
    assert await fake.get_account_frozen(acct) is False
    assert await fake.freeze_account(acct, "aml_other") is True
    assert await fake.freeze_account(acct, "other_desc") is False  # already frozen: no error
    assert await fake.get_account_freeze(acct) == (True, "aml_other")  # first one kept
    assert acct in fake.frozen and acct in fake.frozen_destination  # out and in blocked
    await fake.unfreeze_account(acct)
    await fake.unfreeze_account(acct)  # not frozen: no error
    assert await fake.get_account_frozen(acct) is False
    assert acct not in fake.frozen and acct not in fake.frozen_destination


async def test_fake_unknown_account_matches_the_sandbox_error():
    fake = FakeAnchorClient()
    for call in (fake.freeze_account("nope-anc_acc", "x"), fake.unfreeze_account("nope-anc_acc")):
        with pytest.raises(AnchorError) as ei:
            await call
        assert ei.value.status == 400 and ei.value.detail == "Invalid Account Id."
