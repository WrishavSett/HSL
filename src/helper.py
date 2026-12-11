#!/usr/bin/python3
"""
helper.py
"""

import json
import math
import os
import re
import statistics
import time

# ---------------------------------------------------------------------------
# Import logger
# ---------------------------------------------------------------------------

from logger import get_logger
log = get_logger(__name__)

# ---------------------------------------------------------------------------
# Import errors
# ---------------------------------------------------------------------------

from error import (
    HSLBaseError,
    ConfigNotFoundError,
    ConfigInvalidJSONError,
    ConfigMissingKeyError,
    ConfigValueError,
    PDF2ImageNotInstalledError,
    PyMuPDFNotInstalledError,
    RapidOCRNotInstalledError,
    OCREngineError,
    PDFNotFoundError,
    PopplerNotInstalledError,
    PDFPageCountError,
    PDFTooManyPagesError,
    PDFConversionError,
)

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TEMP_DIR     = os.path.join(_PROJECT_ROOT, "temp")

# ---------------------------------------------------------------------------
# Regular Expressions
# ---------------------------------------------------------------------------

_SEGMENT      = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\[\d+\])?$")
_PATH_SEGMENT = re.compile(r"^(?P<key>[A-Za-z_][A-Za-z0-9_]*)(?:\[(?P<idx>\d+)\])?$")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_config(config_path: str) -> tuple[str, str, dict, dict[str, str]]:
    if not os.path.exists(config_path):
        log.error(f"Config file not found: {config_path}. Ensure the path is correct and the file exists.")
        raise ConfigNotFoundError(config_path)

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            config = json.load(f)
    except json.JSONDecodeError as exc:
        log.error(f"Config file {config_path} contains invalid JSON. Parser error: {str(exc)}")
        raise ConfigInvalidJSONError(config_path, str(exc)) from exc

    required_keys = ("system_instruction", "prompt", "response_schema", "fields_of_interest")
    missing = [k for k in required_keys if k not in config]
    if missing:
        log.error(f"Config file {config_path} is missing required key(s): {missing}.")
        raise ConfigMissingKeyError(config_path, missing)

    if not isinstance(config["system_instruction"], str):
        message = f'"system_instruction" must be a string, got {type(config["system_instruction"]).__name__}.'
        log.error(f"Config file {config_path} has an invalid value: {message}")
        raise ConfigValueError(config_path, message)

    if not isinstance(config["prompt"], str):
        message = f'"prompt" must be a string, got {type(config["prompt"]).__name__}.'
        log.error(f"Config file {config_path} has an invalid value: {message}")
        raise ConfigValueError(config_path, message)

    if not isinstance(config["response_schema"], dict):
        message = f'"response_schema" must be an object/dict, got {type(config["response_schema"]).__name__}.'
        log.error(f"Config file {config_path} has an invalid value: {message}")
        raise ConfigValueError(config_path, message)

    if not isinstance(config["fields_of_interest"], dict):
        message = f'"fields_of_interest" must be an object/dict, got {type(config["fields_of_interest"]).__name__}.'
        log.error(f"Config file {config_path} has an invalid value: {message}")
        raise ConfigValueError(config_path, message)

    if not config["system_instruction"].strip():
        message = '"system_instruction" is empty. Provide non-empty extraction rules.'
        log.error(f"Config file {config_path} has an invalid value: {message}")
        raise ConfigValueError(config_path, message)

    if not config["prompt"].strip():
        message = '"prompt" is empty. Provide a non-empty extraction prompt.'
        log.error(f"Config file {config_path} has an invalid value: {message}")
        raise ConfigValueError(config_path, message)

    if not config["response_schema"]:
        message = '"response_schema" is an empty object. Provide a valid JSON schema.'
        log.error(f"Config file {config_path} has an invalid value: {message}")
        raise ConfigValueError(config_path, message)

    if not config["fields_of_interest"]:
        message = '"fields_of_interest" is an empty object. Provide at least one alias to dot-path entry.'
        log.error(f"Config file {config_path} has an invalid value: {message}")
        raise ConfigValueError(config_path, message)

    for alias, path in config["fields_of_interest"].items():
        if not isinstance(alias, str) or not alias.strip():
            message = '"fields_of_interest" contains a non-string or empty alias.'
            log.error(f"Config file {config_path} has an invalid value: {message}")
            raise ConfigValueError(config_path, message)

        if not isinstance(path, str) or not path.strip():
            message = f'"fields_of_interest[{alias!r}]" must be a non-empty dot-path string.'
            log.error(f"Config file {config_path} has an invalid value: {message}")
            raise ConfigValueError(config_path, message)

        segments = path.split(".")
        for seg in segments:
            if not _SEGMENT.match(seg):
                message = f'"fields_of_interest[{alias!r}]" contains an invalid path segment {seg!r}.\nSegments must be identifiers, optionally followed by an array index like [0].'
                log.error(f"Config file {config_path} has an invalid value: {message}")
                raise ConfigValueError(config_path, message)

    return (
        config["prompt"],
        config["system_instruction"],
        config["response_schema"],
        config["fields_of_interest"],
    )

# ---------------------------------------------------------------------------
# PDF to text
# ---------------------------------------------------------------------------

_OCR_THREADS = 4     # fixed so OCR results don't vary with the host's core count; keep it constant across all data
_ocr_engine  = None  # RapidOCR instance, created on the first page that needs OCR (loads its ONNX models)


def _get_ocr_engine():
    global _ocr_engine
    if _ocr_engine is None:
        from rapidocr import RapidOCR
        try:
            _ocr_engine = RapidOCR(params={"EngineConfig.onnxruntime.intra_op_num_threads": _OCR_THREADS,
                                           "EngineConfig.onnxruntime.inter_op_num_threads": 1})
        except Exception as exc:
            log.critical(f"RapidOCR could not be initialised: {exc}")
            raise OCREngineError(str(exc)) from exc
        log.info(f"RapidOCR initialised with {_OCR_THREADS} intra-op thread(s).")
    return _ocr_engine


def extract_text(pdf_path: str, max_pages: int = 30) -> str:
    """Layout-preserving text for every page of a PDF, deterministically.

    Text pages are read from the PDF's own text layer (PyMuPDF); scanned pages are rendered at
    300 DPI and OCR'd with RapidOCR. Both go through the same layout step, so the output format
    is the same whatever the source. Same PDF + same package versions -> same string. Raises if
    PyMuPDF and Poppler disagree on the page count, so it never returns empty text silently, and
    raises before any page is processed if the PDF has more than ``max_pages`` pages.
    """
    try:
        import pymupdf
    except ImportError:
        log.critical("pymupdf is required for PDF text extraction. Install it with: pip install pymupdf")
        raise PyMuPDFNotInstalledError()

    try:
        import rapidocr  # noqa: F401  (the engine itself is created on the first page that needs OCR)
    except ImportError:
        log.critical("rapidocr and onnxruntime are required for OCR of scanned pages. "
                     "Install them with: pip install rapidocr onnxruntime")
        raise RapidOCRNotInstalledError()

    try:
        from pdf2image import pdfinfo_from_path
        from pdf2image.exceptions import PDFInfoNotInstalledError
    except ImportError:
        log.critical(
            f"pdf2image is required for the PDF page-count check.\n"
            f"Install it with: pip install pdf2image\n"
            f"You also need Poppler on your system PATH:\n"
            f"  Ubuntu/Debian : sudo apt-get install poppler-utils\n"
            f"  macOS         : brew install poppler\n"
            f"  Windows       : download poppler and add its bin/ to PATH"
        )
        raise PDF2ImageNotInstalledError()

    if not os.path.exists(pdf_path):
        log.error(f"PDF file not found: {pdf_path!r}.")
        raise PDFNotFoundError(pdf_path)

    OCR_DPI = 300           # render resolution for OCR
    MIN_CHARS = 30          # fewer visible characters than this -> treat page as scanned
    MAX_IMAGE_COVER = 0.80  # one image covering this much of the page -> scanned

    def layout(words):
        """words: (x0, top, x1, bottom, text) in PDF points -> page text on a character grid."""
        if not words:
            return ""
        char_w = statistics.median((w[2] - w[0]) / len(w[4]) for w in words)
        height = statistics.median(w[3] - w[1] for w in words)

        def overlap(a_top, a_bottom, w):
            return (min(a_bottom, w[3]) - max(a_top, w[1])) / max(min(a_bottom - a_top, w[3] - w[1]), 1e-6)

        def group(ws):
            # Left to right, a word joins the line it overlaps vertically by at least half the
            # smaller height, measured against the line's last word (follows skew) or its
            # median span (ignores a stray last token); otherwise it starts a new line.
            lines = []
            for w in sorted(ws, key=lambda w: (w[0], w[1], w[4])):
                best, best_overlap = None, 0.5
                for line in lines:
                    last = line[-1]
                    if last[2] > w[0] + char_w:  # line already runs past this word's start
                        continue
                    o = max(overlap(last[1], last[3], w),
                            overlap(statistics.median(x[1] for x in line),
                                    statistics.median(x[3] for x in line), w))
                    if o > best_overlap or (best is None and o == best_overlap):
                        best, best_overlap = line, o
                if best is None:
                    lines.append([w])
                else:
                    best.append(w)
            return lines

        def cy(w):
            return (w[1] + w[3]) / 2

        # Deskew (scans): estimate the text slope from long lines, rotate the word boxes
        # level, and regroup. Text-layer pages have no skew and skip this.
        lines = group(words)
        slopes = [(cy(l[-1]) - cy(l[0])) / (l[-1][0] - l[0][0])
                  for l in lines if l[-1][0] - l[0][0] > 100]
        slope = statistics.median(slopes) if slopes else 0.0
        if abs(slope) > 0.002:
            log.debug(f"deskew: page tilted {math.degrees(math.atan(slope)):+.2f} degrees, straightened")
            def level(w):
                dx, dy = slope * cy(w), -slope * (w[0] + w[2]) / 2
                return (w[0] + dx, w[1] + dy, w[2] + dx, w[3] + dy, w[4])
            words = [level(w) for w in words]
            lines = group(words)
        lines.sort(key=lambda l: (round(statistics.fmean(cy(w) for w in l), 2), l[0][0]))

        # Render. Words in the same phrase get one space; separate fields/columns are placed
        # at their grid column, at least two spaces apart. A large vertical gap becomes one
        # blank line.
        x_min = min(w[0] for w in words)
        rows, prev_bottom = [], None
        for line in lines:
            if prev_bottom is not None and min(w[1] for w in line) - prev_bottom > height:
                rows.append("")
            prev_bottom = max(w[3] for w in line)
            row, prev_x1 = "", None
            for w in line:
                if prev_x1 is not None and w[0] - prev_x1 <= 1.5 * char_w:
                    row += " " + w[4]
                else:
                    col = round((w[0] - x_min) / char_w)
                    row = row.ljust(max(col, len(row) + 2) if row else col) + w[4]
                prev_x1 = w[2]
            rows.append(row.rstrip())
        return "\n".join(rows)

    try:
        doc = pymupdf.open(pdf_path)
    except Exception as exc:
        log.error(f"PDF conversion failed for {pdf_path!r}: {exc}")
        raise PDFConversionError(pdf_path, str(exc)) from exc

    t_start = time.perf_counter()
    pages = []
    with doc:
        n = len(doc)
        try:
            poppler_n = pdfinfo_from_path(pdf_path)["Pages"]
        except PDFInfoNotInstalledError:
            log.error("Poppler's pdfinfo utility was not found.")
            raise PopplerNotInstalledError()
        except Exception as exc:
            log.error(f"Could not read page count from {pdf_path!r}: {exc}")
            raise PDFPageCountError(pdf_path, str(exc)) from exc

        log.debug(f"extract_text: {pdf_path} | pages: PyMuPDF {n}, Poppler {poppler_n}")
        if n == 0 or n != poppler_n:
            detail = f"PyMuPDF read {n} page(s) but Poppler counts {poppler_n}"
            log.error(f"Could not read page count from {pdf_path!r}: {detail}")
            raise PDFPageCountError(pdf_path, detail)

        if n > max_pages:
            log.critical(f"PDF has {n} pages, which exceeds the limit of {max_pages}.")
            raise PDFTooManyPagesError(n, max_pages)

        for page in doc:
            try:
                t_page, page_no = time.perf_counter(), page.number + 1
                # PyMuPDF reports text and image positions on the unrotated page; rotate them to match
                # the page as displayed, which is also how it is rendered for OCR.
                rot = page.rotation_matrix
                words = []
                for w in page.get_text("words"):
                    r = pymupdf.Rect(w[:4]) * rot
                    words.append((r.x0, r.y0, r.x1, r.y1, w[4]))
                area = abs(page.rect)
                cover = max((abs(pymupdf.Rect(i["bbox"]) * rot & page.rect) / area
                             for i in page.get_image_info()), default=0.0)

                n_chars = sum(len(w[4]) for w in words)
                if n_chars >= MIN_CHARS and cover < MAX_IMAGE_COVER:
                    source = "text"
                    log.debug(f"page {page_no}/{n}: TEXT LAYER - {len(words)} words, {n_chars} chars (need >= {MIN_CHARS}); "
                              f"largest image covers {cover:.0%} (need < {MAX_IMAGE_COVER:.0%})")
                else:
                    source = "ocr"
                    log.debug(f"page {page_no}/{n}: OCR - text layer has {len(words)} words, {n_chars} chars (need >= {MIN_CHARS}); "
                              f"largest image covers {cover:.0%} (need < {MAX_IMAGE_COVER:.0%})")
                    t0 = time.perf_counter()
                    png = page.get_pixmap(dpi=OCR_DPI).tobytes("png")
                    t1 = time.perf_counter()
                    result = _get_ocr_engine()(png, return_word_box=True)
                    t2 = time.perf_counter()
                    txts = result.txts or ()
                    boxes = result.boxes if result.boxes is not None else ()
                    per_line = result.word_results or [()] * len(txts)
                    s = 72 / OCR_DPI  # pixels -> PDF points, so both sources share units
                    words = []
                    for txt, box, line_words in zip(txts, boxes, per_line):
                        for text, _score, quad in (line_words or [(txt, None, box)]):
                            xs, ys = [float(p[0]) for p in quad], [float(p[1]) for p in quad]
                            if text.strip():
                                words.append((min(xs) * s, min(ys) * s, max(xs) * s, max(ys) * s, text.strip()))
                    log.debug(f"page {page_no}/{n}: OCR rendered at {OCR_DPI} DPI in {t1 - t0:.1f}s; RapidOCR found {len(txts)} lines, "
                              f"{len(words)} words in {t2 - t1:.1f}s (word boxes: {'yes' if result.word_results else 'no, used line boxes'})")
                    n_before = len(words)
                    if words:  # drop specks (scan noise read as "|", ".", "~"...): boxes < 30% of median height
                        h = statistics.median(w[3] - w[1] for w in words)
                        words = [w for w in words if w[3] - w[1] >= 0.3 * h]
                    log.debug(f"page {page_no}/{n}: specks dropped: {n_before - len(words)}")
                page_text = layout(words)
                log.debug(f"page {page_no}/{n}: layout: {len(words)} words -> {len(page_text.splitlines())} rows, "
                          f"{len(page_text):,} chars | page done in {time.perf_counter() - t_page:.1f}s")
            except HSLBaseError:
                raise
            except Exception as exc:
                log.error(f"PDF conversion failed for {pdf_path!r} on page {page.number + 1}: {exc}")
                raise PDFConversionError(pdf_path, f"page {page.number + 1}: {exc}") from exc
            pages.append(f"--- Page {page.number + 1} of {n} ({source}) ---\n{page_text}")
    text = "\n\n".join(pages)
    log.debug(f"extract_text: done in {time.perf_counter() - t_start:.1f}s, {len(text):,} chars in total")
    return text

# ---------------------------------------------------------------------------
# Temp file cleanup
# ---------------------------------------------------------------------------

def cleanup_temp_file(path: str) -> None:
    try:
        os.remove(path)
        log.debug(f"Cleaned up temporary file: {path}")
    except FileNotFoundError:
        pass

def cleanup_temp_files(paths: list[str]) -> None:
    for path in paths:
        cleanup_temp_file(path)

# ---------------------------------------------------------------------------
# Subtotal normalisation
# ---------------------------------------------------------------------------

def normalize_subtotal(value: str) -> str:
    first = re.search(r'\d', value)
    if not first:
        return value

    last = re.search(r'\d(?=[^\d]*$)', value)
    span = value[first.start(): last.end()]

    result = re.sub(r'[^\d.]', '', span)
    if result.count('.') > 1:
        log.debug(
            f"normalize_subtotal: multiple decimal points found in {result!r}, "
            f"returning original value {value!r}"
        )
        return value

    return result

# ---------------------------------------------------------------------------
# Dot-path field resolution
# ---------------------------------------------------------------------------

def resolve_paths(
    data: dict,
    fields_of_interest: dict[str, str],
) -> dict[str, object]:
    result: dict[str, object] = {}

    for alias, path in fields_of_interest.items():
        node: object = data

        for segment in path.split("."):
            match = _PATH_SEGMENT.match(segment)
            if not match:
                node = None
                break

            key = match.group("key")
            idx = match.group("idx")

            if not isinstance(node, dict) or key not in node:
                node = None
                break
            node = node[key]

            if idx is not None:
                i = int(idx)
                if not isinstance(node, list) or i >= len(node):
                    node = None
                    break
                node = node[i]

        if alias == "subtotal" and isinstance(node, str):
            node = normalize_subtotal(node)
        result[alias] = node

    return result