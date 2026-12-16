"""A tiny text-only PDF writer for account statements (no third-party library).

One built-in monospaced font (Courier, so nothing is embedded and columns line up), A4 portrait, fixed line
height, automatic page breaks. Text is drawn with ``Tj`` so it stays readable
by PDF text extraction. Only what a statement needs: ``line()`` and ``render()``.
Anything the font cannot draw (outside Latin-1) becomes ``?``; control
characters become spaces so no input can break the stream.
"""

PAGE_W, PAGE_H = 595, 842
MARGIN_X, MARGIN_TOP, MARGIN_BOTTOM = 36, 46, 46
FONT_SIZE = 7
LINE_H = 9.5


def _pdf_text(text: str) -> bytes:
    cleaned = "".join(" " if (ord(c) < 32 or ord(c) == 127) else c for c in text)
    raw = cleaned.encode("latin-1", errors="replace")
    return raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


class SimplePdf:
    def __init__(self, lines_per_page: int | None = None, header: list[str] | None = None) -> None:
        """``header`` lines are repeated at the top of every page and count
        toward ``lines_per_page``."""
        self._per_page = lines_per_page or int((PAGE_H - MARGIN_TOP - MARGIN_BOTTOM) // LINE_H)
        self._header = list(header or [])
        self._pages: list[list[str]] = [list(self._header)]

    def line(self, text: str = "") -> None:
        if len(self._pages[-1]) >= self._per_page:
            self._pages.append(list(self._header))
        self._pages[-1].append(text)

    def _content(self, lines: list[str]) -> bytes:
        out = [b"BT", f"/F1 {FONT_SIZE} Tf".encode(), f"{LINE_H} TL".encode()]
        out.append(f"{MARGIN_X} {PAGE_H - MARGIN_TOP} Td".encode())
        for text in lines:
            out.append(b"(" + _pdf_text(text) + b") Tj T*")
        out.append(b"ET")
        return b"\n".join(out)

    def render(self) -> bytes:
        n = len(self._pages)
        # Object numbers: 1 catalog, 2 pages, 3 font, then (page, content) pairs.
        page_ids = [4 + 2 * i for i in range(n)]
        objects: list[bytes] = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids ["
            + b" ".join(f"{pid} 0 R".encode() for pid in page_ids)
            + f"] /Count {n} >>".encode(),
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>",
        ]
        for i, lines in enumerate(self._pages):
            content = self._content(lines)
            objects.append(
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_W} {PAGE_H}] "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {page_ids[i] + 1} 0 R >>".encode()
            )
            objects.append(
                f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream"
            )
        buf = bytearray(b"%PDF-1.4\n")
        offsets = []
        for num, body in enumerate(objects, start=1):
            offsets.append(len(buf))
            buf += f"{num} 0 obj\n".encode() + body + b"\nendobj\n"
        xref_at = len(buf)
        buf += f"xref\n0 {len(objects) + 1}\n".encode()
        buf += b"0000000000 65535 f \n"
        for off in offsets:
            buf += f"{off:010d} 00000 n \n".encode()
        buf += (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n"
        ).encode()
        return bytes(buf)
