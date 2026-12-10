"""The PDF receipt attached to a top-up's receipt email (messages.funding_receipt).

One A4 page in the app's colours (the frontend's docs/BRAND.md): the FumiSync mark and wordmark,
the total paid, the receipt's details, who paid and into which wallet, then what the total is made
of. Built by the worker from the same data as the email, so the two always agree.

The text is Inter (fonts/, SIL Open Font License, OFL.txt), cut down to the Latin letters, and
shaped by HarfBuzz (uharfbuzz), so Yoruba names print as typed, tone marks over their letters
(Ọlọ́ṣẹ, Adébáyọ̀). A character the font does not have (an emoji) is left out, not shown as a box.
"""
import unicodedata
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from fpdf import FPDF

FONTS = Path(__file__).with_name("fonts")

# The brand's colours (BRAND.md), as RGB.
INK = (15, 23, 42)          # Slate 900: titles, values
INK_2 = (71, 85, 105)       # Slate 600: body copy
INK_3 = (100, 116, 139)     # Slate 500: labels, small print
LINE = (226, 232, 240)      # Slate 200: dividers
SUBTLE = (244, 246, 250)    # quiet fills
COBALT_INK = (37, 99, 235)  # the accent on a light surface

PAGE_W, MARGIN = 210, 18
WIDTH = PAGE_W - 2 * MARGIN

# The mark from the app (frontend src/components/ui/brand.tsx): the bridge arc on a Cobalt tile.
MARK_SVG = b"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">
<rect width="64" height="64" rx="14" fill="#2563EB"/>
<g transform="translate(9.6 9.6) scale(0.7)">
<path d="M14 38c8-13 28-13 36 0" stroke="#FFFFFF" stroke-width="5.5" stroke-linecap="round" fill="none"/>
<circle cx="14" cy="38" r="5.5" fill="#FFFFFF"/><circle cx="32" cy="27.5" r="5.5" fill="#FFFFFF"/>
<circle cx="50" cy="38" r="5.5" fill="#FFFFFF"/>
</g></svg>"""


@lru_cache(maxsize=1)
def _known_characters() -> frozenset[int]:
    """Every character the receipt's fonts can draw (all three are cut to the same letters)."""
    from fontTools.ttLib import TTFont
    return frozenset(TTFont(FONTS / "Inter-Regular.ttf").getBestCmap())


def printable(text: str | None) -> str:
    """The text as the font can draw it: combined into single letters where Unicode has one,
    without control characters or characters the font lacks."""
    text = unicodedata.normalize("NFC", text or "")
    known = _known_characters()
    return " ".join("".join(c for c in text if ord(c) in known and unicodedata.category(c)[0] != "C").split())


class _Receipt(FPDF):
    def __init__(self, data: dict):
        super().__init__(orientation="P", unit="mm", format="A4")
        self.data = data
        self.set_margins(MARGIN, MARGIN, MARGIN)
        self.set_auto_page_break(False)
        self.c_margin = 0  # text starts exactly where the lines do, and the wordmark is one word
        # HarfBuzz places each accent over its letter (the tone mark on ọ́), and kerns the text.
        self.set_text_shaping(True)
        self.add_font("Inter", "", FONTS / "Inter-Regular.ttf")
        self.add_font("Inter", "B", FONTS / "Inter-SemiBold.ttf")
        self.add_font("InterDisplay", "B", FONTS / "InterDisplay-Bold.ttf")
        self.set_title(f"FumiSync receipt {data['receipt_number']}")
        self.set_author("FumiSync")
        self.set_creator("FumiSync")
        self.set_lang("en")

    # ---------------------------------------------------------------- helpers

    def _font(self, size: float, *, bold=False, display=False, colour=INK, spacing=0.0):
        self.set_font("InterDisplay" if display else "Inter", "B" if bold or display else "", size)
        self.set_text_color(*colour)
        self.set_char_spacing(spacing)

    def _fit(self, text: str, width: float) -> str:
        """The text, cut short with an ellipsis when it is wider than `width`."""
        text = printable(text)
        if self.get_string_width(text) <= width:
            return text
        while text and self.get_string_width(text + "…") > width:
            text = text[:-1]
        return text.rstrip() + "…"

    def _text(self, x: float, y: float, width: float, height: float, text: str, align: str = "L"):
        """One line of text in a box. multi_cell, not cell: with text shaping on, fpdf2 2.9's cell
        puts a tone mark beside its letter (ọ`), where multi_cell puts it over (ọ̀)."""
        self.set_xy(x, y)
        self.multi_cell(width, height, self._fit(text, width), align=align)

    def _label(self, x: float, y: float, text: str, width: float = 60):
        self._font(6.8, bold=True, colour=INK_3, spacing=0.6)
        self._text(x, y, width, 4, text.upper())
        self.set_char_spacing(0)

    def _value(self, x: float, y: float, text: str, width: float, *, size=9.5, colour=INK, bold=False):
        self._font(size, bold=bold, colour=colour)
        self._text(x, y, width, 5, text)

    def _rule(self, y: float, colour=LINE, weight=0.25):
        self.set_draw_color(*colour)
        self.set_line_width(weight)
        self.line(MARGIN, y, PAGE_W - MARGIN, y)

    def _row(self, y: float, label: str, amount: str, *, note: str | None = None, strong=False) -> float:
        """A line of the summary: what it is on the left, its amount on the right. Returns the
        height used."""
        size = 11 if strong else 9.5
        self._font(size, bold=strong, colour=INK if strong else INK_2)
        self._text(MARGIN, y, WIDTH * 0.68, 6, label)
        self._font(size, bold=strong, colour=INK)
        self._text(MARGIN + WIDTH * 0.7, y, WIDTH * 0.3, 6, amount, align="R")
        if note:
            self._font(7.8, colour=INK_3)
            self._text(MARGIN, y + 5.2, WIDTH * 0.68, 4, note)
            return 11
        return 8.5

    # ---------------------------------------------------------------- the page

    def draw(self) -> None:
        d = self.data
        self.add_page()

        # The mark and the two-tone wordmark; the document's name on the right.
        self.image(BytesIO(MARK_SVG), x=MARGIN, y=MARGIN, w=8, h=8)
        self._font(14, display=True, colour=INK, spacing=-0.2)
        self.set_xy(MARGIN + 10, MARGIN + 0.9)
        self.cell(text="Fumi")
        self.set_text_color(*COBALT_INK)
        self.cell(text="Sync")
        self.set_char_spacing(0)
        self._font(9, bold=True, colour=INK_3, spacing=1.2)
        self._text(PAGE_W - MARGIN - 60, MARGIN + 2, 60, 4, "RECEIPT", align="R")
        self.set_char_spacing(0)

        # The total, as large as the page allows.
        self._font(10.5, colour=INK_2)
        self._text(MARGIN, 40, WIDTH, 5, "Receipt from FumiSync")
        self._font(30, display=True, colour=INK, spacing=-0.4)
        self._text(MARGIN, 46, WIDTH, 13, d["total"])
        self.set_char_spacing(0)
        self._font(10.5, colour=INK_2)
        self._text(MARGIN, 60, WIDTH, 5, f"Paid {d['paid_on']}" if d.get("processing_fee")
                   else f"Paid {d['paid_on']}, plus ToroForge's processing fee")

        # The receipt's details, on a quiet panel.
        top = 72
        self.set_fill_color(*SUBTLE)
        self.rect(MARGIN, top, WIDTH, 19, style="F", round_corners=True, corner_radius=2.5)
        columns = ((MARGIN + 5, 74, "Receipt number", d["receipt_number"]),
                   (MARGIN + 83, 50, "Date paid", d["paid_at"]),
                   (MARGIN + 137, 32, "Payment method", d["method"]))
        for x, width, label, value in columns:
            self._label(x, top + 4.2, label, width)
            self._value(x, top + 9.6, value, width, size=8.8 if label == "Receipt number" else 9.5)

        # Who paid, and into which wallet.
        top = 101
        self._label(MARGIN, top, "Billed to")
        self._value(MARGIN, top + 5.5, d["name"], 82, bold=True)
        self._value(MARGIN, top + 11, d.get("email") or "", 82, colour=INK_2)
        self._label(MARGIN + 92, top, "Paid into")
        self._value(MARGIN + 92, top + 5.5, d["wallet"], 82, bold=True)
        self._value(MARGIN + 92, top + 11, d["wallet_kind"], 82, colour=INK_2)

        # What the total is made of.
        y = 128
        self._label(MARGIN, y, "Summary")
        y += 6
        self._rule(y)
        y += 2.5
        y += self._row(y, "Added to the wallet", d["amount"])
        y += self._row(y, "FumiSync fee", d["fee"])
        if d.get("processing_fee"):
            y += self._row(y, "Processing fee", d["processing_fee"], note="Charged by ToroForge, our payment provider")
        else:
            y += self._row(y, "Processing fee", "Not reported",
                           note="ToroForge, our payment provider, did not report its fee for this payment")
        self._rule(y + 0.5, colour=INK, weight=0.35)
        y += 3.5
        y += self._row(y, "Total paid" if d.get("processing_fee") else "Total, without the processing fee",
                       d["total"], strong=True)
        y += 4
        self._rule(y)
        y += 2.5
        y += self._row(y, "Wallet balance after this top-up", d["balance_after"])
        if d.get("reference"):
            y += self._row(y, "ToroForge reference", d["reference"])

        # The footer.
        self._rule(266)
        self._font(8, colour=INK_3)
        self._text(MARGIN, 270, WIDTH * 0.62, 4.5, f"Questions about this payment? Write to {d['support']}.")
        self._text(MARGIN, 274.5, WIDTH * 0.62, 4.5, d["address"])
        self._text(MARGIN + WIDTH * 0.62, 270, WIDTH * 0.38, 4.5, "Page 1 of 1", align="R")


def build(data: dict) -> bytes:
    """The receipt as PDF bytes. data: what messages.funding_receipt gets, plus support and address."""
    receipt = _Receipt(data)
    receipt.draw()
    return bytes(receipt.output())
