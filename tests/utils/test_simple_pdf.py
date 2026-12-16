"""The dependency-free statement PDF writer."""

import re

from app.utils.simple_pdf import SimplePdf


def _build(lines_per_page=3, n=7) -> bytes:
    pdf = SimplePdf(lines_per_page=lines_per_page)
    for i in range(n):
        pdf.line(f"row {i}")
    return pdf.render()


def test_structure_header_trailer_and_xref_offsets():
    data = _build()
    assert data.startswith(b"%PDF-1.4\n")
    assert data.rstrip().endswith(b"%%EOF")
    startxref = int(re.search(rb"startxref\n(\d+)\n%%EOF", data).group(1))
    assert data[startxref : startxref + 4] == b"xref"
    # every xref entry points at "N 0 obj"
    table = data[startxref:].split(b"\n")
    count = int(table[1].split()[1])
    for n in range(1, count):
        offset = int(table[2 + n].split()[0])
        assert data[offset:].startswith(f"{n} 0 obj".encode())


def test_paginates_and_keeps_every_line():
    data = _build(lines_per_page=3, n=7)
    assert len(re.findall(rb"/Type /Page\b", data)) == 3
    for i in range(7):
        assert f"(row {i})".encode() in data


def test_escapes_pdf_specials_and_survives_non_latin_text():
    pdf = SimplePdf()
    pdf.line(r"a (paren) and \ backslash")
    pdf.line("Zoë Ñandú 日本")
    data = pdf.render()
    assert rb"a \(paren\) and \\ backslash" in data
    # latin-1 letters are kept, anything the font cannot draw becomes "?"
    assert b"Zo\xeb \xd1andu" in data or b"Zo\xeb \xd1and\xfa" in data
    assert b"??" in data


def test_empty_document_still_has_one_page():
    data = SimplePdf().render()
    assert len(re.findall(rb"/Type /Page\b", data)) == 1
    assert data.rstrip().endswith(b"%%EOF")


def test_control_characters_become_spaces_and_length_matches_the_stream():
    pdf = SimplePdf()
    pdf.line("evil\r\nline\x00break")
    data = pdf.render()
    assert b"(evil  line break)" in data
    m = re.search(rb"/Length (\d+) >>\nstream\n", data)
    start = m.end()
    assert data[start + int(m.group(1)) :].startswith(b"\nendstream")


def test_header_repeats_on_every_page():
    pdf = SimplePdf(lines_per_page=3, header=["HEAD"])
    for i in range(5):
        pdf.line(f"r{i}")
    data = pdf.render()
    assert data.count(b"(HEAD)") == len(re.findall(rb"/Type /Page\b", data)) == 3
