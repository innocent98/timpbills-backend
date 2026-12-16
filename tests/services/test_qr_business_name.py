"""Business name block list: brands, banks, telcos and regulators are refused
however they are spaced, dotted or spelled with lookalike digits; ordinary
names that merely contain those letters pass."""

import pytest

from app.services.qr_business_name import is_blocked, validate
from app.services.qr_errors import BusinessNameBlocked, BusinessNameInvalid


@pytest.mark.parametrize(
    "name",
    [
        "Timpbills Support",
        "TIMP BILLS",
        "T1mpbills Store",
        "TlMPBILLS",
        "Z3nith Traders",
        "0pay Agent",
        "Air7el Shop",
        "U B A Foods",
        "U.B.A Ventures",
        "G.T.B Stores",
        "M-T-N Data",
        "M T N",
        "C B N Office",
        "Glo Recharge",
        "Anchor Payments",
        "9mobile Data",
        "Providus Agent",
    ],
)
def test_blocked(name):
    assert is_blocked(name), name
    with pytest.raises(BusinessNameBlocked):
        validate(name)


@pytest.mark.parametrize(
    "name",
    [
        "Gloria Foods",
        "Cuba Ventures",
        "Bankole Stores",
        "Mama Tee's Kitchen",
        "Palate & Co",
        "Ade Hair Salon",
        "Tim P Stores",
        "Olumide B. Stores",
        "Kudirat Fabrics",
        "Mutanu Foods",
        "A and B Stores",
        "J.K. Rowland Books",
    ],
)
def test_ordinary(name):
    assert not is_blocked(name), name
    assert validate(name) == " ".join(name.split())


def test_invalid():
    for bad in ("ab", "x" * 41, "12345", "Shop <b>"):
        with pytest.raises(BusinessNameInvalid):
            validate(bad)
