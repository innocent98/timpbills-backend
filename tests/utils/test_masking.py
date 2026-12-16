"""PIN masking for admin views and scrubbing of stored VTPass payloads."""

import copy
import json
from pathlib import Path

from app.utils.masking import mask_tx_meta, scrub_vtpass_payload

CAPTURES = Path(__file__).parents[2] / "docs" / "captures" / "vtpass-education"


def _capture(name: str) -> dict:
    return json.loads((CAPTURES / name).read_text())


def test_mask_keeps_last4_of_value():
    meta = {
        "service_id": "jamb",
        "delivered_items": [{"kind": "pin", "value": "3678251321392432", "serial": None}],
    }
    out = mask_tx_meta(meta)
    assert out["delivered_items"][0]["value"] == "****2432"
    assert out["delivered_items"][0]["kind"] == "pin"
    assert out["service_id"] == "jamb"


def test_mask_short_value_reveals_nothing():
    out = mask_tx_meta({"delivered_items": [{"kind": "token", "value": "0100", "serial": None}]})
    assert out["delivered_items"][0]["value"] == "****"


def test_mask_does_not_mutate_stored_dict():
    meta = {"delivered_items": [{"kind": "pin", "value": "3678251321392432", "serial": "S1"}]}
    snapshot = copy.deepcopy(meta)
    out = mask_tx_meta(meta)
    assert meta == snapshot
    assert out is not meta
    assert out["delivered_items"] is not meta["delivered_items"]


def test_mask_leaves_delivery_issue_token_and_serial_visible():
    meta = {
        "delivery_issue": "items_short",
        "token": "1234-5678-9012",
        "delivered_items": [{"kind": "pin", "value": "0987654321", "serial": "WRN123"}],
    }
    out = mask_tx_meta(meta)
    assert out["delivery_issue"] == "items_short"
    assert out["token"] == "1234-5678-9012"
    assert out["delivered_items"][0]["serial"] == "WRN123"


def test_mask_handles_empty_and_missing():
    assert mask_tx_meta(None) == {}
    assert mask_tx_meta({}) == {}
    assert mask_tx_meta({"delivered_items": []}) == {"delivered_items": []}
    assert mask_tx_meta({"delivered_items": None}) == {"delivered_items": None}


def test_scrub_removes_secrets_from_real_captures():
    for name in (
        "waec_quantity_2_pay.json",
        "waec_quantity_2_requery.json",
        "showmax_pay.json",
        "showmax_requery.json",
    ):
        body = _capture(name)
        text = json.dumps(scrub_vtpass_payload(body))
        for needle in (
            "PLACEHOLDER-PIN",
            "PLACEHOLDER-PURCHASED_CODE",
            "PLACEHOLDER-VOUCHER",
            "PLACEHOLDER-EXTRAS",
            "merchant@example.invalid",
            "08000000000",
        ):
            assert needle not in text, (name, needle)


def test_scrub_removes_top_level_and_content_level_keys():
    body = {
        "Pin": "Pin : 1",
        "tokens": ["a"],
        "content": {
            "cards": [{"Pin": "p"}],
            "Voucher": ["v"],
            "purchased_code": "c",
            "transactions": {"status": "delivered", "extras": "x", "transactionId": "T1"},
        },
        "code": "000",
    }
    out = scrub_vtpass_payload(body)
    assert out == {
        "code": "000",
        "content": {"transactions": {"status": "delivered", "transactionId": "T1"}},
    }


def test_scrub_replaces_echoed_email_and_phone():
    body = _capture("showmax_pay.json")
    out = scrub_vtpass_payload(body)
    tx = out["content"]["transactions"]
    assert tx["email"] == "[REDACTED]" and tx["phone"] == "[REDACTED]"
    # Fields the dedupe key and ops need are untouched.
    assert tx["transactionId"] == body["content"]["transactions"]["transactionId"]
    assert out["requestId"] == body["requestId"]


def test_scrub_does_not_mutate_input():
    body = _capture("waec_quantity_2_pay.json")
    snapshot = copy.deepcopy(body)
    scrub_vtpass_payload(body)
    assert body == snapshot


def test_mask_fails_closed_on_odd_shapes():
    out = mask_tx_meta({"delivered_items": [{"kind": "pin", "value": 12345678}, {"kind": "pin"}]})
    assert [i["value"] for i in out["delivered_items"]] == ["****", "****"]
    assert mask_tx_meta({"delivered_items": "RAWPIN123456"})["delivered_items"] == "****"
    assert mask_tx_meta({"delivered_items": {"value": "RAWPIN123456"}})["delivered_items"] == "****"


def test_mask_five_char_value_keeps_last4():
    out = mask_tx_meta({"delivered_items": [{"kind": "pin", "value": "12345"}]})
    assert out["delivered_items"][0]["value"] == "****2345"


def test_without_delivered_items_removes_only_that_key():
    from app.utils.masking import without_delivered_items

    meta = {"delivered_items": [{"value": "x"}], "delivery_issue": "items_short", "a": 1}
    assert without_delivered_items(meta) == {"delivery_issue": "items_short", "a": 1}
    assert "delivered_items" in meta
    assert without_delivered_items(None) == {}


def test_scrub_removes_unique_element_token_and_main_token():
    body = {
        "content": {"transactions": {"unique_element": "0801", "transactionId": "T"}},
        "token": "t",
        "mainToken": "m",
        "Token": "u",
    }
    assert scrub_vtpass_payload(body) == {"content": {"transactions": {"transactionId": "T"}}}


def test_mask_non_dict_items_are_hidden():
    out = mask_tx_meta({"delivered_items": ["RAWPIN123456", ["NESTEDPIN9999"], {"value": "ABCDEFGH"}]})
    assert out["delivered_items"] == ["****", "****", {"value": "****EFGH"}]


def test_mask_gift_card_item_value_pin_url():
    meta = {
        "delivered_items": [
            {"kind": "gift_card", "value": "ABCD-EFGH-1234", "serial": None, "pin": "9911",
             "url": "https://claim.example/x", "expires_at": None}
        ]
    }
    item = mask_tx_meta(meta)["delivered_items"][0]
    assert item["value"] == "****"
    assert item["pin"] == "****"
    assert item["url"] == "****"
    assert item["expires_at"] is None


def test_scrub_removes_gift_card_codes():
    from app.utils.masking import scrub_sogo_payload

    out = scrub_sogo_payload(
        {"data": {"reference": "R1", "gift_card_codes": [{"code": "ABC"}]}}
    )
    assert out == {"data": {"reference": "R1"}}


def test_gift_card_item_masks_everything_but_kind_and_expiry():
    item = {
        "kind": "gift_card", "value": "ABCD-EFGH-9999", "serial": "SER123456",
        "pin": "123456", "url": "https://x/claim", "expires_at": "2027-01-01",
    }
    out = mask_tx_meta({"delivered_items": [item]})["delivered_items"][0]
    assert out == {
        "kind": "gift_card", "value": "****", "serial": "****",
        "pin": "****", "url": "****", "expires_at": "2027-01-01",
    }


def test_mask_tx_meta_masks_bank_account_number_to_last_four():
    from app.utils.masking import mask_tx_meta

    out = mask_tx_meta({"account_number": "0123456789", "bank_name": "ACCESS BANK"})
    assert out["account_number"] == "****6789"
    assert out["bank_name"] == "ACCESS BANK"


def test_without_internal_meta_removes_only_ops_keys():
    from app.utils.masking import INTERNAL_META_KEYS, without_internal_meta

    meta = {"phone": "08012345678", "delivered_items": [{"value": "x"}]}
    meta.update({k: 1 for k in INTERNAL_META_KEYS})
    assert without_internal_meta(meta) == {
        "phone": "08012345678", "delivered_items": [{"value": "x"}],
    }
    assert "ops_alerts" in meta  # input untouched
    assert without_internal_meta(None) == {}
