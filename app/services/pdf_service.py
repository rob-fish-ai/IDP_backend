import logging
import re
import time
import zlib
from concurrent.futures import ThreadPoolExecutor

import fitz  # PyMuPDF
from PIL import Image

from app.core.config import Settings
from app.core.exceptions import ProcessingError
from app.services.image_processing import preprocess_for_ocr, suspected_content_loss
from app.services.ocr_service import composite_of, flag_codes, ocr_single_image
from app.services.text_sanitizer import strip_html
from app.services.pipeline import run_extraction_pipeline

logger = logging.getLogger(__name__)


_IMAGE_REGION_RE = None


def _skipped_region_fraction(ocr_text: str) -> float:
    """Fraction of the page area DeepSeek-OCR skipped as image regions.

    DeepSeek emits `<|ref|>image<|/ref|><|det|>[[x1, y1, x2, y2]]<|/det|>`
    for regions it did not transcribe, with coordinates on a 0-1000 grid.
    """
    global _IMAGE_REGION_RE
    import re as _re
    if _IMAGE_REGION_RE is None:
        _IMAGE_REGION_RE = _re.compile(
            r"<\|ref\|>image<\|/ref\|><\|det\|>\[\[(\d+),\s*(\d+),\s*(\d+),\s*(\d+)\]\]<\|/det\|>"
        )
    area = 0
    for m in _IMAGE_REGION_RE.finditer(ocr_text):
        x1, y1, x2, y2 = (int(g) for g in m.groups())
        area += max(0, x2 - x1) * max(0, y2 - y1)
    return min(1.0, area / 1_000_000)


# A 1-3 character unit repeated four or more times, where the unit carries
# at least one letter or digit. Dotted leaders and rules ("........",
# "------") are excluded on purpose: they are formatting, and a form page
# legitimately has many of them.
_REPEAT_RUN_RE = re.compile(r"((?=[^\s]*\w)[^\s]{1,3})\1{3,}")
# Above this fraction of a page's text, the OCR has transcribed a barcode,
# a security strip or a scanner artefact as characters. The score does not
# notice — the run is "confident" output — and the flags the OCR service
# raises for hallucination do not fire on it either.
_REPETITIVE_FRACTION = 0.20


def _repetitive_fraction(text: str) -> float:
    """Fraction of a page's characters inside repeated short-unit runs.

    Observed: a Social Security benefit letter came back as 7,995 characters
    of which 343 runs of "I1I1I1I1..." were garbage — over a third of the
    page — with the composite at 0.81 and no quality flag. The benefit
    amount did not survive. The extractor then read that page and reported
    the head of household's income as $0.00, which the audit delivered.
    """
    total = len(text or "")
    if not total:
        return 0.0
    run_chars = sum(len(m.group(0)) for m in _REPEAT_RUN_RE.finditer(text))
    return run_chars / total


# Quality flags the OCR service raises on its own output. They used to feed
# only the rotation probe and the replacement rule; a page carrying one but
# scoring above the vision threshold shipped as read. Observed: an EIV
# income report whose five pages were "Mouth Line Thickness: 1/4" and
# "Data of Birth:" repeated hundreds of times, flagged repetitive_content by
# the service, scored 0.79-0.86, never re-read.
_VISION_QUEUE_FLAGS = frozenset({
    "possible_hallucination",
    "repetitive_content",
    "incomplete_extraction",
})

# Degenerate text: a decoder loop compresses to almost nothing, and one
# token dominates. Calibrated on 147 stored pages: the five hallucinated
# pages compress to 0.012-0.031 of their length and every clean page above
# 300 characters to at least 0.30; the bank verification page whose account
# cell became 2,896 nines compresses to 0.13 but is 82% one token, and no
# clean page exceeds 0.19.
_DEGENERATE_ZLIB_RATIO = 0.10
_DOMINANT_TOKEN_FRACTION = 0.50
_DEGENERATE_MIN_CHARS = 300


def _plain_text(text: str) -> str:
    """The text as the extractor will see it: no grounding tags, no HTML."""
    return strip_html(text or "")


def _degenerate_signals(text: str) -> tuple[float, float]:
    """(compression ratio, dominant-token fraction) of the page's plain text.

    Both are whitespace-tolerant, which the short-run regex is not: the
    loops it missed were "I/we, I/we," (six characters with a space) and
    "Data of birth:" (three words).
    """
    plain = _plain_text(text)
    if len(plain) < _DEGENERATE_MIN_CHARS:
        return 1.0, 0.0
    ratio = len(zlib.compress(plain.encode("utf-8"))) / len(plain)
    tokens = plain.split()
    counts: dict[str, int] = {}
    for tok in tokens:
        counts[tok] = counts.get(tok, 0) + 1
    dominant = max(counts.values()) / len(tokens) if tokens else 0.0
    return ratio, dominant


# A phrase of a few words repeated over the page. Two pay stubs came back
# as "Payrolls by Paychex, Inc." two hundred times with the earnings table
# absent, at composite 0.94: the compression ratio was 0.31 and no single
# token reached half the page, so neither signal above fired.
_REPEATED_PHRASE_FRACTION = 0.35
_REPEATED_PHRASE_MIN_TOKENS = 60


def _repeated_phrase_fraction(text: str) -> tuple[float, str]:
    """(fraction of the page's words inside the most repeated three-word
    phrase, that phrase)."""
    tokens = _plain_text(text).split()
    if len(tokens) < _REPEATED_PHRASE_MIN_TOKENS:
        return 0.0, ""
    best, best_phrase = 0.0, ""
    for width in (2, 3):
        counts: dict[tuple[str, ...], int] = {}
        for i in range(len(tokens) - width + 1):
            key = tuple(tokens[i:i + width])
            # A phrase of numbers or marks ("1. 1.", "$ - $ -") is a form's
            # own repetition, not a decoder loop: it must carry a word.
            if not any(len(re.sub(r"[^A-Za-z]", "", t)) >= 3 for t in key):
                continue
            counts[key] = counts.get(key, 0) + 1
        if counts:
            phrase, n = max(counts.items(), key=lambda kv: kv[1])
            frac = min(1.0, n * width / len(tokens))
            if frac > best:
                best, best_phrase = frac, " ".join(phrase)
    return best, best_phrase


def _is_degenerate(text: str) -> tuple[bool, str]:
    ratio, dominant = _degenerate_signals(text)
    if ratio < _DEGENERATE_ZLIB_RATIO:
        return True, f"compresses to {ratio:.3f} of its length"
    if dominant >= _DOMINANT_TOKEN_FRACTION:
        return True, f"one token is {dominant:.0%} of the page"
    repeated, phrase = _repeated_phrase_fraction(text)
    if repeated >= _REPEATED_PHRASE_FRACTION:
        return True, f"the phrase {phrase!r} is {repeated:.0%} of the page"
    return False, ""


# A questionnaire's answers are marks beside printed choices. When the OCR
# returns every Yes/No pair with both marks empty, it did not read the
# marks: the page then reports no disclosure at all, and any figure the
# transcription put in an answer column has nothing to anchor it (one such
# page produced a $14,400 Direct Express balance at 7.2% that the form does
# not carry). Such a page gets a second read from its image.
_CHOICE_PAIR_RE = re.compile(
    r"(?:[○◯oO0]|\[\s?\]|\(\s?\))\s*Yes\s*(?:<br\s*/?>)?\s*(?:[○◯oO0]|\[\s?\]|\(\s?\))\s*No",
    re.IGNORECASE,
)
_FILLED_MARK_RE = re.compile(r"[☑☒■●✓✔xX]\s*(?:Yes|No)|\[\s?[xX✓✔]\s?\]|\((?:x|X)\)", re.IGNORECASE)
# A bare circle in a table cell or at a line start: a choice mark the OCR
# drew but did not read as marked.
_BARE_MARK_RE = re.compile(r"(?:^|>|\s)[○◯](?=\s*(?:<|$))", re.MULTILINE)
_UNREAD_MARKS_MIN = 6


def _selection_marks_unread(text: str) -> bool:
    """A form page whose choice marks all came back unmarked."""
    text = text or ""
    unmarked = len(_CHOICE_PAIR_RE.findall(text)) + len(_BARE_MARK_RE.findall(text))
    if unmarked < _UNREAD_MARKS_MIN:
        return False
    return not _FILLED_MARK_RE.search(text)


_DET_BOX_RE = re.compile(r"<\|det\|>\[\[(\d+),\s*(\d+),\s*(\d+),\s*(\d+)\]\]<\|/det\|>")
# A sideways scan on a portrait canvas puts every recognised line in a
# narrow vertical band where the rotated header lands. On the stored
# hallucinated pages the band is 4-21% of the page wide; the narrowest
# clean page spans 66%.
_VERTICAL_BAND_MAX_WIDTH = 0.30
_VERTICAL_BAND_MIN_HEIGHT = 0.40


def _boxes_in_vertical_band(text: str) -> bool:
    """True when the OCR's own line boxes sit in a tall, narrow band."""
    boxes = [tuple(int(g) for g in m.groups()) for m in _DET_BOX_RE.finditer(text or "")]
    if not boxes:
        return False
    width = (max(b[2] for b in boxes) - min(b[0] for b in boxes)) / 1000
    height = (max(b[3] for b in boxes) - min(b[1] for b in boxes)) / 1000
    return width < _VERTICAL_BAND_MAX_WIDTH and height > _VERTICAL_BAND_MIN_HEIGHT


_TEXT_LAYER_MIN_CHARS = 200
_TEXT_LAYER_DIGIT_RECALL = 0.70


def _digit_tokens(text: str) -> set[str]:
    return set(re.findall(r"\d[\d,./-]*\d|\d", text or ""))


# Words a born-digital text layer does not produce: a letter run broken by
# a digit or punctuation ("R.lphs", "A.resia", "wirrh6E"), or a one- or
# two-letter fragment that is not a word ("rl", "sr", "oo").
_GARBLED_TOKEN_RE = re.compile(
    r"^[A-Za-z]+[.!?_|@#*^~`]+[A-Za-z]+"      # R.lphs, A.resia
    r"|[A-Za-z][0-9][A-Za-z]|[0-9][A-Za-z][0-9]"  # wirrh6E, 3e5
    r"|^[A-Za-z]{2,}[0-9]+[A-Za-z]*$"          # Emprdy6, oO
    r"|^[0-9]+[A-Za-z]{2,}$"                   # 1657tu, 9l5!
)
_ORDINAL_RE = re.compile(r"^\d+(st|nd|rd|th)$|^\d+(am|pm|hr|hrs|mo|yr|k|x)$", re.IGNORECASE)
_FRAGMENT_OK = {"a", "i", "an", "at", "as", "be", "by", "do", "go", "he", "if", "in", "is", "it", "me", "my",
                "no", "of", "on", "or", "so", "to", "up", "us", "we", "id", "mi", "ca", "ny", "tx", "fl",
                "oh", "pa", "va", "wa", "co", "ok", "ma", "md", "nc", "sc", "ga", "il", "nj", "ne", "ky",
                "la", "mo", "wi", "mn", "ia", "ks", "ar", "al", "ms", "tn", "ut", "az", "nm", "nv", "or",
                "ct", "ri", "de", "vt", "nh", "hi", "ak", "wv", "sd", "nd", "mt", "wy", "ss", "ll", "rd",
                "st", "dr", "jr", "sr", "po", "am", "pm", "yr", "hr", "mo", "wk", "ot", "no", "ee", "er"}
# Two more shapes a program never writes: a currency or mark symbol
# inside or ending a word ("Rai€", "Typ€", "M6di€re" — the scanner's
# read of a lowercase e), and a run of lowercase letters between digits
# ("0atml2026" for 08/09/2026). Uppercase between digits is left alone:
# contract numbers ("CA16M000401") are real.
_SYMBOL_IN_WORD_RE = re.compile(r"[A-Za-z][€£¥§¢°©®™]|[€£¥§¢][A-Za-z]")
_LETTERS_IN_DIGITS_RE = re.compile(r"[0-9][a-z]{2,3}[0-9]")
_GARBLED_FRACTION = 0.12
_GARBLED_MIN_TOKENS = 40

# A scanner writes one text layer for the whole file. When a quarter of
# the layered pages read as its OCR, the rest of them are too: the pages
# under the per-page line are the same layer on cleaner pages, and one of
# them carried "44t2412026" for a pay date and "Pay Rai€" for the rate
# into an extraction, doubling two stubs and losing the hours. A
# born-digital file has no page over the line.
_SCANNER_FILE_FRACTION = 0.25
_SCANNER_FILE_MIN_PAGES = 2


def _garble_fraction(layer: str) -> float | None:
    """Share of a text layer's words that a program would not have written.

    None when the layer is too short to judge."""
    tokens = (layer or "").split()
    if len(tokens) < _GARBLED_MIN_TOKENS:
        return None
    garbled = 0
    for tok in tokens:
        core = tok.strip(",.;:()[]{}$%\"'")
        if not core:
            continue
        if _GARBLED_TOKEN_RE.search(core) and not _ORDINAL_RE.match(core):
            garbled += 1
        elif len(core) <= 2 and core.isalpha() and core.lower() not in _FRAGMENT_OK:
            garbled += 1
        elif _SYMBOL_IN_WORD_RE.search(core) or _LETTERS_IN_DIGITS_RE.search(core):
            garbled += 1
    return garbled / len(tokens)


def _text_layer_is_garbled(layer: str) -> tuple[bool, str]:
    """Whether a PDF text layer reads like a scanner's own OCR rather than
    the text a program wrote."""
    frac = _garble_fraction(layer)
    if frac is not None and frac >= _GARBLED_FRACTION:
        return True, f"{frac:.0%} of its words are broken"
    return False, ""


def _scanner_layer_file(text_layer_map: dict[int, str]) -> tuple[bool, str]:
    """Whether a file's text layer, taken as a whole, is a scanner's OCR.

    Judged over the pages long enough to judge. True when at least
    _SCANNER_FILE_MIN_PAGES of them are garbled and they are at least
    _SCANNER_FILE_FRACTION of those pages. A merged packet with one
    born-digital document among scanned ones loses that document's layer
    too; it is still read by OCR, and that costs less than a scanner's
    layer replacing a good read."""
    fractions = {pn: f for pn, f in ((pn, _garble_fraction(layer)) for pn, layer in text_layer_map.items())
                 if f is not None}
    if not fractions:
        return False, ""
    garbled = sorted(pn for pn, f in fractions.items() if f >= _GARBLED_FRACTION)
    if len(garbled) >= _SCANNER_FILE_MIN_PAGES and len(garbled) / len(fractions) >= _SCANNER_FILE_FRACTION:
        return True, f"{len(garbled)} of {len(fractions)} judged page(s) are broken (e.g. page {garbled[0]})"
    return False, ""


def _text_layer_disagrees(layer: str, ocr_text: str) -> bool:
    """True when the PDF's own text layer holds numbers the OCR lost.

    A born-digital page carries its text exactly; OCR re-samples it and,
    run to run, drops value cells while the labels survive. The layer is
    the second read that detects it for free.
    """
    want = _digit_tokens(layer)
    if len(want) < 5:
        return False
    have = _digit_tokens(_plain_text(ocr_text))
    return len(want & have) / len(want) < _TEXT_LAYER_DIGIT_RECALL


# Numbers OCR broke: a digit run split by a slash or pipe that is not a
# date ("12/708" for 12,708), or a letter O / l inside a digit run ("1O59").
# The shape of the text, not the document type, is the trigger: an amount
# page that prints these has lost figures the extractor will otherwise
# read wrong, and the OCR score does not see it.
_BROKEN_NUMBER_RE = re.compile(
    r"(?<![\d/])(?<!ection )(?<!ec\. )(?<!ec )\d{1,3}[/|]\d{3}(?:\.\d{2})?(?![\d/])"      # 12/708, 3|359.04 — not a date (d/d/d) nor "Section 202/162"
    r"|(?<![A-Za-z\d])\d+[Ol]\d+(?![A-Za-z\d])"                # 1O59, 2l0
)
_AMOUNT_CONTEXT_RE = re.compile(r"\$|\b(?:amount|income|balance|rent|gross|net|wage|benefit|total)\b", re.I)


def _broken_number_tokens(text: str) -> list[str]:
    """Number-like tokens OCR appears to have broken, on a page that talks
    about amounts. Empty when the page has no amount context."""
    plain = _plain_text(text or "")
    if not _AMOUNT_CONTEXT_RE.search(plain):
        return []
    return [m.group(0) for m in _BROKEN_NUMBER_RE.finditer(plain)]


# The headings a financial statement prints over its figures. A page that
# carries several of them and almost no money figures has lost its amount
# column: the labels survived the read, the numbers beside them did not.
# J-ALP2-12937's six Chase statements came back with "Beginning Balance /
# Deposits and Additions / Ending Balance" and nothing beside them, and a
# routing id sitting in the AMOUNT column; the page-wide ink check did not
# fire because every label was there, and no statement month was captured.
_STATEMENT_HEADING_RE = re.compile(
    r"\b(?:beginning|ending|opening|closing|previous|new|current|available|statement|average(?: daily)?)"
    r"\s+balance\b"
    r"|\bbalance\s+(?:forward|brought forward)\b"
    r"|\bdeposits\s+(?:and|&)\s+(?:additions|credits)\b"
    r"|\b(?:electronic|atm(?: &| and)? debit card|other|total)\s+withdrawals\b"
    r"|\btotal\s+(?:deposits|credits|debits|fees|checks)\b"
    r"|\bchecks\s+paid\b"
    r"|\binterest\s+(?:paid|earned)\b",
    re.I,
)
# A money figure as a statement prints one: cents, optional thousands
# separators, optional sign or dollar sign. Dates, account numbers and
# routing ids have no cents and are not counted.
_MONEY_FIGURE_RE = re.compile(r"(?<![\d.])[-(]?\$?\s?\d{1,3}(?:,\d{3})*\.\d{2}(?![\d])|(?<![\d.,])\d{4,}\.\d{2}(?![\d])")
_AMOUNT_LOSS_MIN_HEADINGS = 3
# The blank worksheet on the back of a statement ("How to balance your
# account", "Reconciliation of your account") prints the same headings over
# boxes the customer fills in. It has no figures to lose; 53 of the 68 pages
# the check first found in the stored corpus were these.
_RECONCILIATION_WORKSHEET_RE = re.compile(
    r"\b(?:balance your (?:account|checkbook)|account register|reconcil(?:e|iation)|"
    r"outstanding (?:checks|deposits|withdrawals|items)|checks outstanding|deposits not credited|checkbook)\b",
    re.I,
)


def _amount_columns_lost(text: str) -> tuple[int, int] | None:
    """(distinct statement headings, money figures) when a page prints the
    headings of a financial statement but fewer figures than half of them;
    None when the page does not look like a statement that lost its figures.

    The shape of the text is the trigger, not the document type: the check
    runs before classification. Three distinct headings keep boilerplate that
    mentions "your ending balance" from qualifying, a complete statement
    page prints at least one figure per heading, so the half threshold leaves
    room for a heading printed twice or a figure split across a line, and the
    customer's blank reconciliation worksheet is set aside by its wording."""
    plain = _plain_text(text or "")
    if _RECONCILIATION_WORKSHEET_RE.search(plain):
        return None
    headings = {m.group(0).lower().split()[0] + " " + m.group(0).lower().split()[-1]
                for m in _STATEMENT_HEADING_RE.finditer(plain)}
    if len(headings) < _AMOUNT_LOSS_MIN_HEADINGS:
        return None
    figures = len(_MONEY_FIGURE_RE.findall(plain))
    if figures > len(headings) // 2:
        return None
    return len(headings), figures


def _add_flag(result: dict, code: str) -> None:
    flags = result.setdefault("flag_details", [])
    if isinstance(flags, list) and code not in flag_codes(flags):
        flags.append(code)


_ROTATION_PROBE_FLAGS = frozenset({
    "possible_hallucination",
    "repetitive_content",
    "incomplete_extraction",
    "no_content",
    "ocr_failed",
    "low_quality_scan",
})
_ROTATION_PROBE_MAX_COMPOSITE = 0.7
_ROTATION_WIN_MARGIN = 0.1
# Content wider than tall by this factor = a landscape scan.
_LANDSCAPE_ASPECT = 1.15


def _content_is_landscape(image_path) -> bool:
    """True when the non-white content of a processed page is landscape.

    The preprocessor pads every page into a portrait canvas, so the frame
    dimensions say nothing — only the content bounding box does."""
    try:
        img = Image.open(image_path).convert("L")
    except OSError:
        return False
    bbox = img.point(lambda p: 255 if p < 245 else 0).getbbox()
    if not bbox:
        return False
    w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    return w > h * _LANDSCAPE_ASPECT


def _rotation_probe(
    pdf_bytes: bytes,
    settings: Settings,
    processed_dir,
    processed_map: dict,
    ocr_results: dict[int, dict],
    beat=lambda: None,
) -> None:
    """Re-OCR suspect landscape pages at 90°/270°; keep decisive winners.

    Mutates ocr_results and the processed page images in place.
    """
    from app.services.ocr_service import composite_of, flag_codes

    suspects = []
    for page_num, result in ocr_results.items():
        unreliable = (
            result.get("needs_external_ocr")
            or composite_of(result) < _ROTATION_PROBE_MAX_COMPOSITE
            or bool(_ROTATION_PROBE_FLAGS & flag_codes(result.get("flag_details")))
        )
        if not unreliable:
            continue
        if _content_is_landscape(processed_map[page_num]):
            suspects.append(page_num)
        elif _boxes_in_vertical_band(result.get("text") or ""):
            logger.info(
                "Rotation probe: page %d has its OCR lines in a narrow vertical "
                "band — treating as a sideways scan", page_num,
            )
            suspects.append(page_num)
    if not suspects:
        return

    logger.info(
        "Phase B1.5: rotation probe for %d suspect landscape page(s): %s",
        len(suspects), suspects,
    )

    # Render candidates sequentially (PyMuPDF is not thread-safe), then OCR
    # them in parallel.
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception:
        logger.exception("Rotation probe: could not reopen PDF — skipping")
        return
    candidates: list[tuple[int, int, object]] = []  # (page_num, angle, path)
    try:
        zoom = settings.render_dpi / 72
        for page_num in suspects:
            page = doc[page_num - 1]
            base_rotation = page.rotation
            for angle in (90, 270):
                page.set_rotation((base_rotation + angle) % 360)
                pixmap = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
                pil_image = Image.frombytes(
                    "RGB", (pixmap.width, pixmap.height), pixmap.samples,
                )
                processed = preprocess_for_ocr(
                    pil_image,
                    max_width=settings.image_max_width,
                    max_height=settings.image_max_height,
                )
                path = processed_dir / f"page_{page_num}_rot{angle}.png"
                processed.save(str(path), "PNG")
                candidates.append((page_num, angle, path))
            page.set_rotation(base_rotation)
    finally:
        doc.close()

    def _probe_one(item: tuple[int, int, object]) -> tuple[int, int, dict | None]:
        page_num, angle, path = item
        try:
            return page_num, angle, ocr_single_image(path, settings, allow_fallback=False)
        except ProcessingError:
            return page_num, angle, None

    best: dict[int, tuple[int, dict, float]] = {}  # page -> (angle, result, composite)
    with ThreadPoolExecutor(max_workers=settings.ocr_concurrency) as pool:
        for page_num, angle, result in pool.map(_probe_one, candidates):
            beat()
            if result is None:
                continue
            composite = composite_of(result)
            logger.info(
                "Rotation probe page=%d angle=%d°: composite %.2f (as-scanned %.2f)",
                page_num, angle, composite, composite_of(ocr_results[page_num]),
            )
            if page_num not in best or composite > best[page_num][2]:
                best[page_num] = (angle, result, composite)

    for page_num, (angle, result, composite) in best.items():
        base_result = ocr_results[page_num]
        base_composite = composite_of(base_result)
        # A rotation wins by decisively out-scoring the original — or by
        # matching it flag-clean when the original is flagged unreliable.
        # DeepSeek scores its own hallucinations high (observed: 0.84 for
        # invented content on a sideways page vs 0.85 for the true rotated
        # read), so score alone cannot break that tie; the reliability
        # flags can.
        base_bad = (
            base_result.get("needs_external_ocr")
            or bool(_ROTATION_PROBE_FLAGS & flag_codes(base_result.get("flag_details")))
        )
        cand_clean = not (_ROTATION_PROBE_FLAGS & flag_codes(result.get("flag_details")))
        decisive = composite >= base_composite + _ROTATION_WIN_MARGIN
        flag_win = base_bad and cand_clean and composite >= base_composite - 0.05
        if not (decisive or flag_win):
            continue
        winner_path = processed_dir / f"page_{page_num}_rot{angle}.png"
        try:
            winner_path.replace(processed_map[page_num])
        except OSError:
            logger.exception(
                "Rotation probe: could not replace processed image page=%d", page_num,
            )
            continue
        details = result.setdefault("flag_details", [])
        if isinstance(details, list) and "auto_rotated" not in details:
            details.append("auto_rotated")
        ocr_results[page_num] = result
        logger.info(
            "Rotation probe: page %d was scanned sideways — corrected at %d° "
            "(composite %.2f vs %.2f)",
            page_num, angle, composite, base_composite,
        )


_HEARTBEAT_MIN_INTERVAL = 30.0


def _throttled(heartbeat):
    """Wrap a progress callback so it fires at most twice a minute.

    Called once per page across four OCR phases, which on a large packet is
    several hundred calls. The consumer is a row update whose only purpose
    is to prove liveness, and nothing downstream reads it more finely than
    the watchdog's half-hour window.

    Failures are swallowed. A heartbeat exists to report that work is
    happening; letting it abort the work it reports on would invert that.
    """
    if heartbeat is None:
        return lambda: None

    state = {"last": 0.0}

    def beat() -> None:
        now = time.perf_counter()
        if now - state["last"] < _HEARTBEAT_MIN_INTERVAL:
            return
        state["last"] = now
        try:
            heartbeat()
        except Exception:
            logger.warning("Progress heartbeat failed", exc_info=True)

    return beat


def process_pdf(
    pdf_bytes: bytes, settings: Settings, work_dir=None, heartbeat=None,
) -> dict:
    """Split PDF into pages, pre-process images, run OCR, and save text per page.

    Output structure (under work_dir, default settings.output_dir):
        <work_dir>/processed/page_1.png, page_2.png, ...
        <work_dir>/texts/page_1.txt, page_2.txt, ...

    Concurrent jobs MUST pass distinct work_dirs — page files are named
    by page number only and would collide in a shared directory.
    """
    beat = _throttled(heartbeat)
    work_dir = work_dir or settings.output_dir
    processed_dir = work_dir / "processed"
    texts_dir = work_dir / "texts"
    processed_dir.mkdir(parents=True, exist_ok=True)
    texts_dir.mkdir(parents=True, exist_ok=True)

    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:
        raise ProcessingError(f"Failed to open PDF: {exc}") from exc

    total_pages = len(doc)
    logger.info("Processing PDF total_pages=%d", total_pages)
    start = time.perf_counter()

    # Phase A: pipelined render + parallel preprocess.
    #
    # Rendering stays sequential on the main thread because PyMuPDF page
    # access is not thread-safe. Preprocessing (OpenCV / NumPy) releases
    # the Python GIL, so it runs in a ThreadPoolExecutor with true
    # parallelism up to the worker count. This overlaps render(n+1) with
    # preprocess(n) and gives ~4× speedup on multi-core hardware.
    from pathlib import Path

    def _preprocess_and_save(
        page_num: int, pil_image: Image.Image,
    ) -> tuple[int, Path]:
        processed = preprocess_for_ocr(
            pil_image,
            max_width=settings.image_max_width,
            max_height=settings.image_max_height,
        )
        path = processed_dir / f"page_{page_num}.png"
        processed.save(str(path), "PNG")
        logger.info("Preprocessed page=%d", page_num)
        return page_num, path

    processed_map: dict[int, Path] = {}
    # The colour render, kept for the vision reads: the OCR preprocessor's
    # grayscale/CLAHE/sharpen canvas is tuned for the OCR engine and
    # flattens handwriting, strike-throughs and ink colour that a
    # transcription needs to see.
    original_map: dict[int, Path] = {}
    # The PDF's own text layer, when it has one. Born-digital pages carry
    # their text exactly; it is the cheapest second read there is.
    text_layer_map: dict[int, str] = {}
    with ThreadPoolExecutor(max_workers=settings.preprocess_concurrency) as pool:
        futures = []
        for page_num in range(1, total_pages + 1):
            page = doc[page_num - 1]
            zoom = settings.render_dpi / 72
            matrix = fitz.Matrix(zoom, zoom)
            pixmap = page.get_pixmap(matrix=matrix, alpha=False)
            pil_image = Image.frombytes(
                "RGB", (pixmap.width, pixmap.height), pixmap.samples,
            )
            try:
                orig = pil_image.copy()
                orig.thumbnail((settings.image_max_width, settings.image_max_height))
                orig_path = processed_dir / f"page_{page_num}.orig.jpg"
                orig.save(str(orig_path), "JPEG", quality=85)
                original_map[page_num] = orig_path
            except Exception:
                logger.exception("Could not keep the colour render for page %d", page_num)
            try:
                layer = page.get_text("text") or ""
                if len(layer.strip()) >= _TEXT_LAYER_MIN_CHARS:
                    text_layer_map[page_num] = layer
            except Exception:
                logger.exception("Could not read the text layer of page %d", page_num)
            # Submit preprocessing to worker; main thread moves on to render
            # the next page while the worker does CLAHE/denoise/deskew.
            futures.append(pool.submit(_preprocess_and_save, page_num, pil_image))

        # Wait for all preprocess tasks to finish. Results are collected by
        # page number regardless of completion order.
        for fut in futures:
            page_num, path = fut.result()
            processed_map[page_num] = path

    doc.close()
    if text_layer_map:
        scanner, why = _scanner_layer_file(text_layer_map)
        if scanner:
            logger.warning(
                "The PDF text layer is a scanner's own OCR on %s — ignored on "
                "all %d page(s); every page is read by OCR", why, len(text_layer_map),
            )
            text_layer_map = {}
    processed_paths: list[tuple[int, Path]] = [
        (pn, processed_map[pn]) for pn in sorted(processed_map)
    ]
    logger.info(
        "Rendered + preprocessed %d pages in %.2fs "
        "(preprocess_concurrency=%d, text layer on %d page(s)) — starting "
        "parallel OCR (concurrency=%d)",
        total_pages, time.perf_counter() - start,
        settings.preprocess_concurrency, len(text_layer_map),
        settings.ocr_concurrency,
    )

    # Phase B: OCR in parallel. The OCR service handles ocr_concurrency
    # requests concurrently; ThreadPoolExecutor is safe here because
    # ocr_single_image only does I/O (HTTP POST).
    def _ocr_one(
        item: tuple[int, Path], *, allow_fallback: bool = True,
    ) -> tuple[int, dict]:
        page_num, path = item
        try:
            result = ocr_single_image(path, settings, allow_fallback=allow_fallback)
        except ProcessingError:
            logger.warning(
                "OCR failed page=%d — will attempt vision fallback", page_num,
            )
            result = {
                "text": "",
                "flag": "red",
                "flag_message": "OCR service failed (timeout or error)",
                "flag_details": ["ocr_failed"],
                "score": {"composite": 0.0},
                "needs_external_ocr": True,
            }
        score = result.get("score", {})
        composite = score.get("composite") if isinstance(score, dict) else score
        logger.info(
            "OCR done page=%d flag=%s score=%s chars=%d needs_external=%s",
            page_num,
            result.get("flag", "?"),
            f"{composite:.2f}" if composite is not None else "?",
            len(result.get("text", "")),
            result.get("needs_external_ocr", False),
        )
        return page_num, result

    # The first pass uses the primary tier only. A page scanned sideways
    # fails DeepSeek, falls through to the GLM tier over the network, reads
    # badly there too because it is still sideways, and only then reaches
    # the rotation probe that would have fixed it. Rotation is decided
    # first, so the expensive tier is spent only on pages whose problem
    # survives being turned the right way up.
    #
    # Measured on a 119-page packet where 75% of pages were scanned
    # sideways: 21 minutes for the first pass with the fallback enabled,
    # against 3 minutes for 202 probe reads without it.
    ocr_results: dict[int, dict] = {}
    with ThreadPoolExecutor(max_workers=settings.ocr_concurrency) as pool:
        for page_num, result in pool.map(
            lambda item: _ocr_one(item, allow_fallback=False), processed_paths,
        ):
            ocr_results[page_num] = result
            beat()

    # Phase B1.5: rotation probe for sideways scans.
    # Portrait forms scanned into landscape pages (rotation flag 0) reach
    # OCR rotated 90°. DeepSeek-OCR cannot read sideways text — it
    # hallucinates plausible-looking tables instead of failing, and some
    # hallucinated pages even score above the vision thresholds (observed:
    # a sideways HUD 50059 rendered as 35KB of invented content at 0.62).
    # Suspect pages whose CONTENT is landscape get re-rendered from the PDF
    # at 90°/270° at full DPI — rotating the processed canvas instead loses
    # too much resolution to recover dense forms — and the orientation that
    # scores decisively best wins. The corrected image replaces the
    # processed page so classification, extraction, and vision fallback all
    # see the upright page. (180° upside-down scans are out of scope: their
    # content stays portrait, and DeepSeek copes with them far better.)
    _rotation_probe(
        pdf_bytes, settings, processed_dir, processed_map, ocr_results, beat,
    )

    # Phase B1.6: the secondary OCR tier, now that orientation is settled.
    # Only pages the primary tier could not read upright reach it, which on
    # a sideways-scanned packet is a small fraction of what would otherwise
    # have gone through. Pages the probe corrected are re-read here from the
    # replaced image if they are still unreliable.
    if settings.ocr_fallback_url:
        from app.services.ocr_service import composite_of

        needs_second_tier = [
            (page_num, processed_map[page_num])
            for page_num, result in ocr_results.items()
            if result.get("needs_external_ocr")
        ]
        if needs_second_tier:
            logger.info(
                "Phase B1.6: secondary OCR tier for %d page(s) still "
                "unreadable after rotation: %s",
                len(needs_second_tier), [p for p, _ in needs_second_tier],
            )
            with ThreadPoolExecutor(max_workers=settings.ocr_concurrency) as pool:
                for page_num, result in pool.map(_ocr_one, needs_second_tier):
                    beat()
                    # Keep the better read rather than assuming the second
                    # tier improves on the first — it is a different engine,
                    # not a strictly better one.
                    if composite_of(result) >= composite_of(ocr_results[page_num]):
                        ocr_results[page_num] = result

    # Phase B2: Vision fallback for low-quality OCR pages.
    # Pages whose OCR composite score falls below the threshold get their
    # text re-extracted via Claude Vision (reads directly from the page
    # image, bypassing OCR entirely). The replacement text flows into
    # classification and extraction so every downstream step benefits.
    #
    # Besides the OCR service's own quality flag, a page is also queued
    # when its ink density implies far more text than OCR returned —
    # OCR can silently drop half a dense form page while the text it
    # DID return looks clean, keeping the quality score above the
    # threshold (observed: a TIC rent/signature page reduced to its
    # boilerplate paragraphs, losing every rent field).
    path_by_page = {pn: str(p) for pn, p in processed_paths}
    low_quality_pages = []
    for page_num, ocr_result in ocr_results.items():
        if ocr_result.get("needs_external_ocr"):
            low_quality_pages.append(page_num)
            continue
        # Composite score below the vision threshold: the OCR service itself
        # judged its output unreliable (hallucination, sparse content, bad
        # scan) even if it didn't ask for external OCR outright.
        score = ocr_result.get("score")
        composite = score.get("composite") if isinstance(score, dict) else score
        try:
            composite = float(composite) if composite is not None else None
        except (TypeError, ValueError):
            composite = None
        if composite is not None and composite < settings.ocr_vision_threshold:
            logger.warning(
                "Page %d: OCR composite %.2f below vision threshold %.2f — "
                "queueing vision fallback",
                page_num, composite, settings.ocr_vision_threshold,
            )
            low_quality_pages.append(page_num)
            continue
        service_flags = _VISION_QUEUE_FLAGS & flag_codes(ocr_result.get("flag_details"))
        if service_flags:
            logger.warning(
                "Page %d: OCR service flagged its own output (%s) at composite "
                "%s — queueing vision fallback",
                page_num, ", ".join(sorted(service_flags)),
                f"{composite:.2f}" if composite is not None else "?",
            )
            low_quality_pages.append(page_num)
            continue
        degenerate, why = _is_degenerate(ocr_result.get("text") or "")
        if degenerate:
            logger.warning(
                "Page %d: OCR text is a decoder loop (%s) — queueing vision "
                "fallback", page_num, why,
            )
            _add_flag(ocr_result, "degenerate_text")
            low_quality_pages.append(page_num)
            continue
        repetitive = _repetitive_fraction(ocr_result.get("text") or "")
        if repetitive >= _REPETITIVE_FRACTION:
            logger.warning(
                "Page %d: ~%.0f%% of OCR text is a repeated short pattern — "
                "barcode or scan artefact read as characters; queueing "
                "vision fallback", page_num, repetitive * 100,
            )
            _add_flag(ocr_result, "repetitive_content")
            low_quality_pages.append(page_num)
            continue
        # Ink density against the text the extractor will actually see, not
        # the raw string: grounding markup is 13-66% of the raw length on
        # sparse pages and hid real content loss behind it.
        text_len = len(_plain_text(ocr_result.get("text") or ""))
        img_path = path_by_page.get(page_num)
        if img_path and suspected_content_loss(img_path, text_len):
            logger.warning(
                "Page %d: OCR returned %d chars but the page's ink density "
                "implies far more — suspected content loss, queueing vision "
                "fallback", page_num, text_len,
            )
            _add_flag(ocr_result, "suspected_content_loss")
            low_quality_pages.append(page_num)
            continue
        layer = text_layer_map.get(page_num)
        if layer and _text_layer_disagrees(layer, ocr_result.get("text") or ""):
            logger.warning(
                "Page %d: the PDF text layer holds numbers the OCR read "
                "lost — queueing a second read", page_num,
            )
            _add_flag(ocr_result, "text_layer_disagrees")
            low_quality_pages.append(page_num)
            continue
        # DeepSeek-OCR marks regions it could not read as
        # <|ref|>image<|/ref|> with a bounding box. A large skipped
        # region on a form page is unread content (typically the
        # handwritten fill-in block on a self-cert) even when the
        # printed boilerplate keeps char counts and quality scores
        # high. Coordinates are on a 0-1000 grid: area is normalized
        # by 1000x1000.
        skipped = _skipped_region_fraction(ocr_result.get("text") or "")
        if skipped >= 0.12:
            logger.warning(
                "Page %d: OCR skipped ~%.0f%% of the page as unread "
                "image region(s) — queueing vision fallback",
                page_num, skipped * 100,
            )
            _add_flag(ocr_result, "unread_region")
            low_quality_pages.append(page_num)
            continue
        if _selection_marks_unread(ocr_result.get("text") or ""):
            logger.warning(
                "Page %d: every Yes/No pair on the page came back unmarked — "
                "the answers were not read; queueing vision fallback", page_num,
            )
            _add_flag(ocr_result, "unread_marks")
            low_quality_pages.append(page_num)
            continue
        lost = _amount_columns_lost(ocr_result.get("text") or "")
        if lost:
            logger.warning(
                "Page %d: %d statement heading(s) but only %d money figure(s) — the amount "
                "column was lost in the read; queueing vision fallback", page_num, *lost,
            )
            _add_flag(ocr_result, "amount_column_lost")
            low_quality_pages.append(page_num)
            continue
        broken = _broken_number_tokens(ocr_result.get("text") or "")
        if broken:
            logger.warning(
                "Page %d: OCR broke %d number(s) on an amount page (%s) — "
                "queueing vision fallback", page_num, len(broken), ", ".join(broken[:4]),
            )
            _add_flag(ocr_result, "broken_numbers")
            low_quality_pages.append(page_num)

    # Phase B1.9: pages queued for a second read that carry a PDF text
    # layer take it verbatim — exact, deterministic, free — and leave the
    # vision queue. Scanned packets have no layer and fall through. A
    # layer a scanner wrote from its own OCR ("R.lphs Grocery Comp.ny",
    # "PeBon Number") is not that: it is garbled, it replaced the read on
    # eight pay stubs at once, and every gross was lost. Such a layer is
    # ignored and the page keeps its place in the vision queue.
    if low_quality_pages:
        for page_num in [pn for pn in low_quality_pages if pn in text_layer_map]:
            garbled, why = _text_layer_is_garbled(text_layer_map[page_num])
            if garbled:
                logger.warning("Page %d: PDF text layer is a scanner's own OCR (%s) — ignored", page_num, why)
                del text_layer_map[page_num]
        layered = [pn for pn in low_quality_pages if pn in text_layer_map]
        for page_num in layered:
            layer = text_layer_map[page_num]
            logger.info(
                "Page %d: replaced %d chars of OCR text with the PDF text layer "
                "(%d chars)", page_num, len(ocr_results[page_num].get("text") or ""),
                len(layer),
            )
            ocr_results[page_num]["text"] = layer
            ocr_results[page_num]["flag"] = "green"
            ocr_results[page_num]["flag_message"] = "Text taken from the PDF text layer"
            ocr_results[page_num]["needs_external_ocr"] = False
            _add_flag(ocr_results[page_num], "text_layer")
        low_quality_pages = [pn for pn in low_quality_pages if pn not in text_layer_map]

    if low_quality_pages:
        from app.services.llm_service import call_llm_vision
        low_quality_pages.sort()
        logger.info(
            "Phase B2: Vision fallback for %d low-quality OCR page(s): %s",
            len(low_quality_pages), low_quality_pages,
        )

        _VISION_PROMPT = (
            "Transcribe ALL text on this document page so that a text-only reader "
            "can recover every field on it. Preserve the structure:\n"
            "- Reproduce tables using HTML <table> tags, one row per row, keeping "
            "every column and its header\n"
            "- Keep each field label together with the value in its cell, on one "
            "line: 'Tenant Rent: $953.00'\n"
            "- When a value cell is EMPTY, write the label followed by [blank]\n"
            "- Checkboxes: '[X] Label' or '[ ] Label'\n"
            "- Transcribe handwriting exactly as written; wrap text that has been "
            "struck through in ~~double tildes~~ and keep any initials beside it\n"
            "- Include all dollar amounts, dates, names, account numbers and form "
            "field numbers (e.g. '12. Effective Date', '86. Total Annual Income') "
            "exactly as shown; never derive a value from another field\n"
            "- Note a signature as [signature present] or [signature line blank]\n"
            "Return ONLY the transcription, no commentary."
        )

        def _vision_one(page_num: int) -> tuple[int, str | None]:
            img_path = original_map.get(page_num) or path_by_page.get(page_num)
            if not img_path:
                return page_num, None
            try:
                return page_num, call_llm_vision(
                    _VISION_PROMPT,
                    f"Transcribe page {page_num} of this document.",
                    [str(img_path)],
                    settings,
                    thinking={"type": "disabled"},
                    reject_truncated=True,
                )
            except Exception:
                logger.exception(
                    "Vision fallback page=%d failed — keeping original OCR text",
                    page_num,
                )
                return page_num, None

        # Flags that mean the OCR text is fabricated or broken, not merely
        # incomplete. Vision output must replace such text even when it is
        # SHORTER: hallucinated tables run to tens of thousands of chars, so
        # a longer-is-better rule would keep the garbage every time
        # (observed: a rotated HUD 50059 whose 35KB hallucination beat the
        # real ~4KB of vision-read content).
        _UNRELIABLE_OCR_FLAGS = {
            "possible_hallucination", "no_content", "ocr_failed",
            "low_quality_scan", "max_tokens_hit", "repetitive_content",
            "degenerate_text", "incomplete_extraction",
        }
        # Queued because part of the page was unread, not because the read
        # text is wrong: a shorter vision read is still worth keeping, as an
        # addition rather than a replacement.
        _PARTIAL_READ_FLAGS = {"unread_region", "suspected_content_loss", "text_layer_disagrees", "unread_marks"}
        _MIN_VISION_CHARS = 200

        with ThreadPoolExecutor(max_workers=settings.ocr_concurrency) as pool:
            for page_num, vision_text in pool.map(_vision_one, low_quality_pages):
                beat()
                # Compare what the extractor will see: grounding markup is
                # 13-66% of the raw OCR length on sparse pages, and a
                # longer-raw-string rule kept the unread text every time.
                ocr_plain_len = len(_plain_text(ocr_results[page_num].get("text", "")))
                vision_plain_len = len(_plain_text(vision_text or ""))
                page_flags = flag_codes(ocr_results[page_num].get("flag_details"))
                ocr_unreliable = bool(_UNRELIABLE_OCR_FLAGS & page_flags)
                # A page whose text was complete but whose answer marks were
                # not read keeps both reads: the extractor then confirms a
                # figure the first read produced against the second before it
                # becomes a record. A page with content lost is different —
                # its first read is known to be short, and the fuller read
                # replaces it below. A statement page whose amount column
                # was lost is in between: its first read is long (every
                # label survived) and the vision read may well be shorter,
                # so when it is not the longer one it is appended rather
                # than discarded, and the extractor reads the figures from it.
                keep_both = "unread_marks" in page_flags or (
                    "amount_column_lost" in page_flags and vision_plain_len <= ocr_plain_len
                )
                if vision_text and keep_both and not ocr_unreliable and vision_plain_len >= 40:
                    logger.info(
                        "Vision fallback page=%d: appended a %d-char confirming vision read to "
                        "the %d-char OCR text (%s)",
                        page_num, vision_plain_len, ocr_plain_len,
                        "answer marks were unread" if "unread_marks" in page_flags else "amount column was lost",
                    )
                    ocr_results[page_num]["text"] = (
                        (ocr_results[page_num].get("text") or "").rstrip()
                        + "\n\n[Vision read of this page — confirming read]\n" + vision_text.strip()
                    )
                    _add_flag(ocr_results[page_num], "vision_appended")
                elif vision_text and (
                    vision_plain_len > ocr_plain_len
                    or (ocr_unreliable and vision_plain_len >= _MIN_VISION_CHARS)
                ):
                    logger.info(
                        "Vision fallback page=%d: replaced %d chars with %d chars",
                        page_num, ocr_plain_len, vision_plain_len,
                    )
                    ocr_results[page_num]["text"] = vision_text
                    # Provenance, not a quality verdict: the text in use is
                    # a transcription of the page. Scoring "not found" as
                    # "poor OCR" on the best-read pages was backwards.
                    ocr_results[page_num]["flag"] = "green"
                    ocr_results[page_num]["flag_message"] = "Text re-extracted via Vision fallback"
                    ocr_results[page_num]["needs_external_ocr"] = False
                    _add_flag(ocr_results[page_num], "vision_fallback")
                elif vision_text is not None:
                    logger.info(
                        "Vision fallback page=%d: vision produced less text than OCR, keeping original",
                        page_num,
                    )

    # Phase C: write text files + build pages list in order.
    pages = []
    for page_num, processed_path in processed_paths:
        ocr_result = ocr_results[page_num]
        text = ocr_result.get("text", "")
        text_path = texts_dir / f"page_{page_num}.txt"
        text_path.write_text(text, encoding="utf-8")

        pages.append({
            "page": page_num,
            "processed_image": str(processed_path),
            "original_image": str(original_map[page_num]) if page_num in original_map else None,
            "text_file": str(text_path),
            "text": text,
            "flag": ocr_result.get("flag"),
            "flag_message": ocr_result.get("flag_message"),
            "flag_details": ocr_result.get("flag_details", []),
            "score": ocr_result.get("score"),
        })

    elapsed = time.perf_counter() - start
    logger.info("Completed PDF processing pages=%d elapsed=%.2fs", total_pages, elapsed)

    # Build summary
    summary = {"green": 0, "yellow": 0, "red": 0}
    flagged_pages = []
    for p in pages:
        color = p.get("flag") or "yellow"
        summary[color] = summary.get(color, 0) + 1
        if color in ("yellow", "red"):
            flagged_pages.append({
                "page": p["page"],
                "flag": color,
                "flag_message": p.get("flag_message"),
                "score": (
                    p["score"]["composite"] if isinstance(p.get("score"), dict)
                    else float(p["score"]) if isinstance(p.get("score"), (int, float))
                    else None
                ),
            })

    return {
        "total_pages": total_pages,
        "pages": pages,
        "summary": summary,
        "flagged_pages": flagged_pages,
    }


def process_pdf_full(
    pdf_bytes: bytes,
    settings: Settings,
    *,
    funding_program: str | None = None,
    certification_type: str | None = None,
    source_files: list[dict] | None = None,
    work_dir=None,
    heartbeat=None,
) -> dict:
    """Full pipeline: OCR all pages, then classify, extract, and validate.

    Returns both the OCR results and the structured MuleSoft extraction.
    """
    # Stage 1: OCR
    ocr_result = process_pdf(
        pdf_bytes, settings, work_dir=work_dir, heartbeat=heartbeat,
    )

    # Stage 2: Extraction pipeline — include OCR quality scores + image paths
    page_texts = []
    for p in ocr_result["pages"]:
        raw_score = p.get("score")
        # OCR may return score as float (skipped pages) or dict (processed pages)
        if isinstance(raw_score, (int, float)):
            ocr_score = float(raw_score)
        elif isinstance(raw_score, dict):
            ocr_score = raw_score.get("composite")
        else:
            ocr_score = None

        page_texts.append({
            "page": p["page"],
            "text": p["text"],
            "ocr_flag": p.get("flag"),
            "ocr_score": ocr_score,
            "ocr_flag_details": p.get("flag_details", []),
            "image_path": p.get("original_image") or p.get("processed_image"),
        })

    extraction = run_extraction_pipeline(
        page_texts,
        settings,
        funding_program=funding_program,
        certification_type=certification_type,
        source_files=source_files,
    )

    # Save extraction result for local testing / debugging
    import json
    result_path = (work_dir or settings.output_dir) / "extraction_result.json"
    with open(result_path, "w", encoding="utf-8") as f:
        json.dump(extraction.model_dump(), f, indent=2, default=str)
    logger.info("Saved extraction result to %s", result_path)

    return {
        "ocr": ocr_result,
        "extraction": extraction,
    }
