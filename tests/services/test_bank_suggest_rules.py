"""The pure rules of bank suggestions: check digit, phone style, candidate order."""

from app.services.bank_suggest_service import (
    MAX_ENQUIRIES,
    NIP_TO_CBN,
    candidate_codes,
    is_phone_style,
    nuban_check_digit_ok,
)

_ALL = {
    "000013": "GTBANK PLC",
    "000014": "ACCESS BANK",
    "000016": "FIRST BANK OF NIGERIA",
    "000004": "UNITED BANK FOR AFRICA",
    "100004": "OPAY",
    "100033": "PALMPAY",
    "090405": "ROLEZ MICROFINANCE BANK",
    "090267": "KUDA MICROFINANCE BANK",
}


def test_check_digit_matches_the_cbn_circular_example():
    # CBN NUBAN circular: bank 011, serial 000001457, check digit 9.
    assert nuban_check_digit_ok("011", "0000014579")
    assert not any(nuban_check_digit_ok("011", f"000001457{d}") for d in "012345678")


def test_phone_style_numbers():
    for number in ("8012345678", "7031234567", "9011234567", "9161234567"):
        assert is_phone_style(number), number
    for number in ("0123456789", "2012345678", "8212345678", "1234567890"):
        assert not is_phone_style(number), number


def test_a_plain_number_only_gets_banks_whose_check_digit_passes():
    got = candidate_codes("0000014579", _ALL, frequent=[])
    assert "000016" in got  # First Bank is 011
    assert all(nuban_check_digit_ok(NIP_TO_CBN[code], "0000014579") for code in got)
    assert not {"100004", "100033", "090405"} & set(got)


def test_a_phone_number_always_tries_the_wallets_first():
    got = candidate_codes("8012345678", _ALL, frequent=[])
    assert got[:3] == ["100004", "100033", "090405"]
    assert len(got) <= MAX_ENQUIRIES


def test_moniepoint_is_found_by_name_before_the_old_code():
    banks = {**_ALL, "090999": "MONIEPOINT MFB"}
    got = candidate_codes("8012345678", banks, frequent=[])
    assert "090999" in got and "090405" not in got


def test_the_callers_own_banks_come_first_when_they_are_possible():
    got = candidate_codes("0000014579", _ALL, frequent=["000013", "090267", "000016"])
    # GTBank cannot hold this number (check digit), so it is dropped. Kuda has
    # no check digit, so the caller's own history is enough to try it.
    assert got[:2] == ["090267", "000016"]
    assert "000013" not in got


def test_a_bank_missing_from_the_live_list_is_never_tried():
    assert candidate_codes("8012345678", {"000013": "GTBANK PLC"}, frequent=["100004"]) in (
        [],
        ["000013"],
    )


def test_never_more_than_the_cap():
    codes = {f"00000{i}": "X" for i in range(1, 10)} | {f"0000{i}": "Y" for i in range(10, 28)}
    for n in range(200):
        assert len(candidate_codes(f"{n:010d}", codes, frequent=[])) <= MAX_ENQUIRIES
