"""Bank logo registry: files named by NIP bank code, versioned URLs, nothing else served."""

import hashlib

from app.services.bank_logos import BankLogoRegistry

PNG = b"\x89PNG\r\n\x1a\nplaceholder-bytes"  # not a real image; only the bytes matter here
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"/>'


def _dir(tmp_path, files):
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    return BankLogoRegistry(tmp_path)


def test_url_is_absolute_and_versioned_by_content(tmp_path):
    reg = _dir(tmp_path, {"120001.png": PNG})
    v = hashlib.sha256(PNG).hexdigest()[:10]
    assert reg.url("120001", "https://api.example.test/") == (
        f"https://api.example.test/static/bank-logos/120001.png?v={v}"
    )
    assert reg.url("120001", "https://api.example.test") == reg.url(
        "120001", "https://api.example.test/"
    )


def test_unknown_or_missing_code_is_none(tmp_path):
    reg = _dir(tmp_path, {"120001.png": PNG})
    assert reg.url("000023", "https://a.test/") is None
    assert reg.url(None, "https://a.test/") is None
    assert reg.url("", "https://a.test/") is None


def test_svg_allowed_png_preferred(tmp_path):
    reg = _dir(tmp_path, {"000023.svg": SVG, "120001.svg": SVG, "120001.png": PNG})
    assert reg.url("000023", "https://a.test/").startswith(
        "https://a.test/static/bank-logos/000023.svg?v="
    )
    assert "/120001.png?v=" in reg.url("120001", "https://a.test/")


def test_only_code_named_png_or_svg_files_count(tmp_path):
    reg = _dir(
        tmp_path,
        {
            "README.md": b"x",
            "120001.gif": PNG,
            "bank.png": PNG,
            "12-01.png": PNG,
            "120001.PNG": PNG,
        },
    )
    assert reg.codes() == set()
    assert reg.file_for("README.md") is None
    assert reg.file_for("../secrets.png") is None


def test_file_for_serves_only_registered_names(tmp_path):
    reg = _dir(tmp_path, {"120001.png": PNG})
    path, media = reg.file_for("120001.png")
    assert path.read_bytes() == PNG and media == "image/png"
    assert reg.file_for("120002.png") is None


def test_missing_directory_is_an_empty_registry(tmp_path):
    reg = BankLogoRegistry(tmp_path / "nope")
    assert reg.codes() == set() and reg.url("120001", "https://a.test/") is None


def test_shipped_directory_loads():
    from app.services.bank_logos import default_registry

    reg = default_registry()
    assert all(c.isdigit() for c in reg.codes())
