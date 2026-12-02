"""AnchorClient customer, KYC, deposit account and account-number calls.

Bodies are structural copies of the sandbox captures (2026-12-01 caps NN, and
2026-12-02-phase2 probes marked P-NN); ids and keys are placeholders.
"""

import json
import logging
from datetime import date

import httpx
import pytest

from app.core.config import settings
from app.integrations.anchor import client as anchor_client
from app.integrations.anchor.client import AnchorClient
from app.integrations.anchor.errors import (
    AnchorBvnInUse,
    AnchorDuplicateReference,
    AnchorEmailInUse,
    AnchorError,
    AnchorKycAlreadySubmitted,
    AnchorKycRequired,
    AnchorMasterUnfunded,
    AnchorUnavailable,
)
from app.integrations.anchor.schemas import CustomerInput

KEY = "anchor-test-key-placeholder-123"
BVN = "22222222200"
CUST = "179616169172629-anc_ind_cst"
ACCT = "17961631162211-anc_acc"


@pytest.fixture
def make_client(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_API_KEY", KEY)
    monkeypatch.setattr(settings, "ANCHOR_BASE_URL", "https://anchor.test")
    sleeps: list[float] = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(anchor_client, "_sleep", fake_sleep)

    def build(handler):
        mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(anchor_client, "_shared_client", mock)
        c = AnchorClient()
        c.sleeps = sleeps  # type: ignore[attr-defined]
        return c

    return build


def _err(status: int, detail: str) -> dict:
    return {"errors": [{"title": "Bad Request", "status": str(status), "detail": detail}]}


def _customer_body(status="unverified", level=None, extra_attrs=None, cid=CUST):
    verification: dict = {"status": status}
    if level:
        verification["level"] = level
    attrs = {
        "createdAt": "2026-12-01T21:48:11",
        "phoneNumber": "07012340004",
        "fullName": {"firstName": "Test", "lastName": "Nokyc", "middleName": None},
        "email": "probe+4@example.com",
        "verification": verification,
        "status": "ACTIVE",
    }
    attrs.update(extra_attrs or {})
    return {"data": {"id": cid, "type": "IndividualCustomer", "attributes": attrs}}


INPUT = CustomerInput(
    first_name="Test",
    last_name="Nokyc",
    middle_name=None,
    email="probe+4@example.com",
    phone_local="07012340004",
    address_line1="1 Test Street",
    city="Ikeja",
    state="Lagos",
    postal_code="100001",
    user_ref="00000000-0000-0000-0000-000000000001",
)


async def test_create_customer_parses_id_cap06(make_client):
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        seen["method"] = request.method
        seen["path"] = request.url.path
        return httpx.Response(200, json=_customer_body())

    cust = await make_client(handler).create_customer(INPUT)
    assert cust.id == CUST
    assert cust.verification_status == "unverified"
    assert seen["method"] == "POST" and seen["path"] == "/api/v1/customers"
    assert seen["body"] == {
        "data": {
            "type": "IndividualCustomer",
            "attributes": {
                "fullName": {"firstName": "Test", "lastName": "Nokyc"},
                "address": {
                    "addressLine_1": "1 Test Street",
                    "city": "Ikeja",
                    "state": "Lagos",
                    "postalCode": "100001",
                    "country": "NG",
                },
                "email": "probe+4@example.com",
                "phoneNumber": "07012340004",
                "metadata": {"timpbills_user_id": "00000000-0000-0000-0000-000000000001"},
            },
        }
    }


async def test_create_customer_is_never_retried(make_client):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503, json=_err(503, "down"))

    with pytest.raises(AnchorUnavailable):
        await make_client(handler).create_customer(INPUT)
    assert len(calls) == 1


async def test_verify_tier2_body_shape_cap47(make_client):
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        seen["path"] = request.url.path
        return httpx.Response(
            200,
            json={"data": {"id": "0", "attributes": {"message": "KYC initiated successfully."}}},
        )

    res = await make_client(handler).verify_customer_tier2(
        CUST, bvn=BVN, date_of_birth=date(1996, 3, 20), gender="Female"
    )
    assert res is None
    assert seen["path"] == f"/api/v1/customers/{CUST}/verification/individual"
    assert seen["body"] == {
        "data": {
            "type": "Verification",
            "attributes": {
                "level": "TIER_2",
                "level2": {"bvn": BVN, "dateOfBirth": "1996-03-20", "gender": "Female"},
            },
        }
    }


async def test_verify_unfunded_master_raises_cap07(make_client):
    def handler(request):
        return httpx.Response(400, json=_err(400, "Insufficient balance"))

    with pytest.raises(AnchorMasterUnfunded):
        await make_client(handler).verify_customer_tier2(
            CUST, bvn=BVN, date_of_birth=date(1996, 3, 20), gender="Female"
        )


async def test_get_customer_approved_cap58(make_client):
    body = _customer_body(
        "approved",
        "TIER_1",
        {
            "identificationLevel2": {
                "dateOfBirth": "1996-03-20",
                "gender": "Female",
                "bvn": BVN,
                "selfieImage": None,
            }
        },
    )
    cust = await make_client(lambda r: httpx.Response(200, json=body)).get_customer(CUST)
    assert cust.verification_status == "approved"
    assert cust.verification_level == "TIER_1"
    assert BVN not in repr(cust)


async def test_get_customer_rejected_carries_detail(make_client):
    body = _customer_body("rejected")
    body["data"]["attributes"]["verification"]["details"] = [
        {"status": "rejected", "type": "BVN", "message": "Phone number mismatch"}
    ]
    cust = await make_client(lambda r: httpx.Response(200, json=body)).get_customer(CUST)
    assert cust.verification_status == "rejected"
    assert cust.detail == "Phone number mismatch"


async def test_get_customer_unreadable_raises(make_client):
    with pytest.raises(AnchorUnavailable):
        await make_client(lambda r: httpx.Response(200, json={"data": {}})).get_customer(CUST)


async def test_update_phone_body_and_path_probe_p02(make_client):
    seen = {}

    def handler(request):
        seen.update(method=request.method, path=request.url.path, body=json.loads(request.content))
        return httpx.Response(200, json=_customer_body())

    await make_client(handler).update_customer_phone(CUST, "08039577694")
    assert seen["method"] == "PUT"
    assert seen["path"] == f"/api/v1/customers/update/{CUST}"
    assert seen["body"] == {
        "data": {"type": "IndividualCustomer", "attributes": {"phoneNumber": "08039577694"}}
    }


async def test_update_phone_after_verify_raises_probe_p07(make_client):
    def handler(request):
        return httpx.Response(400, json=_err(400, "Kyc information already submitted"))

    with pytest.raises(AnchorKycAlreadySubmitted):
        await make_client(handler).update_customer_phone(CUST, "08059577667")


async def test_put_is_never_retried(make_client):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(502, json=_err(502, "bad gateway"))

    with pytest.raises(AnchorUnavailable):
        await make_client(handler).update_customer_phone(CUST, "08059577667")
    assert len(calls) == 1


async def test_create_account_202_cap60(make_client):
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            202,
            json={
                "data": {
                    "id": ACCT,
                    "type": "DepositAccount",
                    "attributes": {
                        "accountName": "Probe Test",
                        "frozen": False,
                        "accountNumber": "******9098",
                        "type": "SAVINGS",
                        "status": "ACTIVE",
                    },
                }
            },
        )

    acct = await make_client(handler).create_deposit_account("179616168940328-anc_ind_cst")
    assert (acct.id, acct.account_name, acct.status) == (ACCT, "Probe Test", "ACTIVE")
    assert seen["body"] == {
        "data": {
            "type": "DepositAccount",
            "attributes": {"productName": "SAVINGS"},
            "relationships": {
                "customer": {
                    "data": {"id": "179616168940328-anc_ind_cst", "type": "IndividualCustomer"}
                }
            },
        }
    }


async def test_list_customer_accounts_cap25(make_client):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": ACCT,
                        "type": "DepositAccount",
                        "attributes": {
                            "accountName": "Two1 Phase",
                            "accountNumber": "******4122",
                            "frozen": True,
                            "status": "ACTIVE",
                        },
                        "relationships": {
                            "customer": {"data": {"id": CUST, "type": "IndividualCustomer"}}
                        },
                    }
                ],
                "meta": {"pagination": {"total": 1}},
            },
        )

    rows = await make_client(handler).list_customer_deposit_accounts(CUST)
    assert seen["url"] == f"https://anchor.test/api/v1/accounts?customerId={CUST}"
    assert [(r.id, r.account_name, r.status) for r in rows] == [(ACCT, "Two1 Phase", "ACTIVE")]


async def test_list_customer_accounts_empty_cap26(make_client):
    def handler(request):
        return httpx.Response(200, json={"data": [], "meta": {"pagination": {"total": 0}}})

    assert await make_client(handler).list_customer_deposit_accounts(CUST) == []


async def test_list_customer_accounts_is_retried_and_unreadable_raises(make_client):
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503, json={})
        return httpx.Response(200, json={"data": "nope"})

    with pytest.raises(AnchorUnavailable):
        await make_client(handler).list_customer_deposit_accounts(CUST)
    assert len(calls) >= 2


def _numbers_body(rows):
    return {"data": rows, "meta": {"pagination": {"totalPages": 1, "number": 0, "size": 20}}}


async def test_account_numbers_parse_cap64(make_client):
    seen = {}
    row = {
        "id": "17961631163231-anc_acc_num",
        "type": "AccountNumber",
        "attributes": {
            "bank": {"provider": "providus", "name": "PROVIDUS BANK", "code": "000023"},
            "name": "Probe Test",
            "currency": "NGN",
            "accountNumber": "2614785318",
            "status": "ACTIVE",
        },
    }

    def handler(request):
        seen["url"] = str(request.url)
        return httpx.Response(200, json=_numbers_body([row]))

    nums = await make_client(handler).get_account_numbers(ACCT)
    assert seen["url"] == f"https://anchor.test/api/v1/account-numbers?AccountId={ACCT}"
    assert len(nums) == 1
    n = nums[0]
    assert (n.account_number, n.bank_name, n.bank_code) == ("2614785318", "PROVIDUS BANK", "000023")
    assert (n.account_name, n.status) == ("Probe Test", "ACTIVE")


async def test_account_numbers_empty_list(make_client):
    nums = await make_client(
        lambda r: httpx.Response(200, json=_numbers_body([]))
    ).get_account_numbers(ACCT)
    assert nums == []


async def test_freeze_account_body_probe_p13(make_client):
    seen = {}

    def handler(request):
        seen.update(path=request.url.path, body=json.loads(request.content))
        return httpx.Response(200, json={"data": {"id": ACCT, "attributes": {"frozen": True}}})

    assert await make_client(handler).freeze_account(ACCT, "account_closed") is None
    assert seen["path"] == f"/api/v1/accounts/{ACCT}/freeze"
    assert seen["body"] == {
        "data": {
            "type": "DepositAccount",
            "attributes": {"freezeReason": "OTHER", "freezeDescription": "account_closed"},
        }
    }


async def test_bvn_in_use_raises_cap04(make_client):
    def handler(request):
        return httpx.Response(
            400, json=_err(400, "Customer with BVN already exist in this Organization.")
        )

    with pytest.raises(AnchorBvnInUse):
        await make_client(handler).verify_customer_tier2(
            CUST, bvn=BVN, date_of_birth=date(1996, 3, 20), gender="Female"
        )


async def test_email_in_use_raises_probe_p04(make_client):
    def handler(request):
        return httpx.Response(
            400, json=_err(400, "Customer with Email already exist in this Organization.")
        )

    with pytest.raises(AnchorEmailInUse):
        await make_client(handler).create_customer(INPUT)


async def test_kyc_required_400_raises_cap14(make_client):
    detail = (
        "This customer does not meet the KYC requirements for this product. "
        "Required tiers: T1, T2, T3."
    )
    with pytest.raises(AnchorKycRequired):
        await make_client(
            lambda r: httpx.Response(400, json=_err(400, detail))
        ).create_deposit_account(CUST)


async def test_kyc_required_412_raises(make_client):
    # No capture of the 412 body: detail text comes from the task brief.
    detail = "Customer has not completed the required kyc level"
    with pytest.raises(AnchorKycRequired):
        await make_client(
            lambda r: httpx.Response(412, json=_err(412, detail))
        ).create_deposit_account(CUST)


async def test_duplicate_reference_mapping_unchanged(make_client):
    detail = "Transfer with reference abc already exists"
    with pytest.raises(AnchorDuplicateReference):
        await make_client(
            lambda r: httpx.Response(400, json=_err(400, detail))
        ).create_book_transfer(
            source_account_id="a",
            destination_account_id="b",
            amount_kobo=1,
            reference="abc",
            reason="t",
        )


async def test_insufficient_balance_outside_verify_stays_generic(make_client):
    with pytest.raises(AnchorError) as ei:
        await make_client(
            lambda r: httpx.Response(400, json=_err(400, "Insufficient balance"))
        ).create_deposit_account(CUST)
    assert not isinstance(ei.value, AnchorMasterUnfunded)


def _list_row(cid, email, user_ref, with_bvn=False):
    attrs: dict = {"phoneNumber": "07000000000", "verification": {"status": "unverified"}}
    if email is not None:
        attrs["email"] = email
    attrs["metadata"] = {"timpbills_user_id": user_ref} if user_ref else None
    if with_bvn:
        attrs["identificationLevel2"] = {"bvn": "22222222200", "gender": "Female"}
    return {"id": cid, "type": "IndividualCustomer", "attributes": attrs}


async def test_find_customer_matches_email_and_user_ref_probe_p24(make_client, caplog):
    rows = [
        _list_row("c1-anc_ind_cst", None, None),
        _list_row("c2-anc_ind_cst", "probe@example.com", "someone-else", with_bvn=True),
        _list_row("c3-anc_ind_cst", "PROBE@Example.com", "user-1", with_bvn=True),
    ]
    urls = []

    def handler(request):
        urls.append(str(request.url))
        return httpx.Response(200, json={"data": rows})

    with caplog.at_level(logging.DEBUG):
        found = await make_client(handler).find_customer("probe@example.com", "user-1")
    assert found is not None and found.id == "c3-anc_ind_cst"
    assert "22222222200" not in repr(found)
    assert "22222222200" not in caplog.text
    assert urls == ["https://anchor.test/api/v1/customers?size=100&page=0"]


async def test_find_customer_pages_then_gives_up(make_client):
    urls = []

    def handler(request):
        urls.append(request.url.params["page"])
        return httpx.Response(
            200, json={"data": [_list_row("x-anc_ind_cst", "a@example.com", "u")] * 2}
        )

    res = await make_client(handler).find_customer(
        "nobody@example.com", "user-1", max_pages=3, size=2
    )
    assert res is None
    assert urls == ["0", "1", "2"]


async def test_find_customer_stops_on_short_page(make_client):
    urls = []

    def handler(request):
        urls.append(request.url.params["page"])
        return httpx.Response(200, json={"data": []})

    assert await make_client(handler).find_customer("a@example.com", "u") is None
    assert urls == ["0"]


@pytest.mark.parametrize("ok", [True, False])
async def test_bvn_never_in_logs(make_client, caplog, ok):
    def handler(request):
        if ok:
            return httpx.Response(200, json={"data": {"id": "0", "attributes": {}}})
        return httpx.Response(
            400, json=_err(400, "Customer with BVN already exist in this Organization.")
        )

    with caplog.at_level(logging.DEBUG):
        try:
            await make_client(handler).verify_customer_tier2(
                CUST, bvn=BVN, date_of_birth=date(1996, 3, 20), gender="Female"
            )
        except AnchorError as exc:
            assert BVN not in str(exc)
    assert BVN not in caplog.text


async def test_verify_error_detail_echoing_bvn_is_scrubbed(make_client, caplog):
    detail = f"Invalid BVN {BVN} for this customer"
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(AnchorError) as ei:
            await make_client(
                lambda r: httpx.Response(400, json=_err(400, detail))
            ).verify_customer_tier2(CUST, bvn=BVN, date_of_birth=date(1996, 3, 20), gender="Female")
    assert BVN not in str(ei.value) and BVN not in ei.value.detail
    assert "***" in ei.value.detail
    assert ei.value.__cause__ is None and ei.value.__suppress_context__
    assert BVN not in caplog.text


async def test_verify_unavailable_detail_scrubbed_and_type_kept(make_client):
    with pytest.raises(AnchorUnavailable) as ei:
        await make_client(
            lambda r: httpx.Response(503, json=_err(503, f"down {BVN}"))
        ).verify_customer_tier2(CUST, bvn=BVN, date_of_birth=date(1996, 3, 20), gender="Female")
    assert BVN not in str(ei.value)


async def test_get_customer_rejection_detail_redacts_long_digit_runs(make_client):
    body = _customer_body("rejected")
    body["data"]["attributes"]["verification"]["details"] = [
        {
            "status": "rejected",
            "type": "BVN",
            "message": "BVN 22222222211 phone 08031234567 mismatch, ref 12345",
        }
    ]
    cust = await make_client(lambda r: httpx.Response(200, json=body)).get_customer(CUST)
    assert cust.detail == "BVN [redacted] phone [redacted] mismatch, ref 12345"
    assert "22222222211" not in repr(cust) and "08031234567" not in repr(cust)
