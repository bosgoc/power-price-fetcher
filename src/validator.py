"""Fast deterministic validation and preview rendering for downloaded raw files."""

from __future__ import annotations

import hashlib
import logging
import shutil
from pathlib import Path

import openpyxl
import pymupdf
import xlrd
from PIL import Image

from .models import (
    FetchResult,
    RegionConfig,
    ValidationResult,
    format_priority,
    has_proxy_topic_in_content,
    is_proxy_price_notice,
    matches_target_month,
    normalize_for_match,
    sniff_file_type,
)

LOGGER = logging.getLogger(__name__)

MIN_FILE_BYTES = 5 * 1024  # 5 KB minimum sanity threshold


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _check_region_keywords(norm_text: str, region: RegionConfig) -> tuple[bool, Optional_str, list[str]]:
    matched_kw = None
    for kw in region.expected_keywords:
        if normalize_for_match(kw) in norm_text:
            matched_kw = kw
            break
    forbidden_hits = [fk for fk in region.forbidden_keywords if normalize_for_match(fk) in norm_text]
    return (matched_kw is not None and not forbidden_hits), matched_kw, forbidden_hits


Optional_str = str | None


def _extract_xlsx_text(path: Path) -> str:
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    parts: list[str] = []
    try:
        for name in wb.sheetnames:
            parts.append(f"[Sheet:{name}]")
            ws = wb[name]
            for idx, row in enumerate(ws.iter_rows(values_only=True)):
                if idx >= 45:
                    break
                vals = [str(v).strip() for v in row if v is not None and str(v).strip()]
                if vals:
                    parts.append(" ".join(vals))
    finally:
        wb.close()
    return "\n".join(parts)


def _extract_xls_text(path: Path) -> str:
    wb = xlrd.open_workbook(str(path))
    parts: list[str] = []
    for name in wb.sheet_names():
        parts.append(f"[Sheet:{name}]")
        sh = wb.sheet_by_name(name)
        for r in range(min(sh.nrows, 45)):
            vals = [str(sh.cell_value(r, c)).strip() for c in range(sh.ncols) if str(sh.cell_value(r, c)).strip()]
            if vals:
                parts.append(" ".join(vals))
    return "\n".join(parts)


def _render_pdf_previews(doc: pymupdf.Document, preview_dir: Path, stem: str, max_pages: int = 2) -> list[str]:
    preview_dir.mkdir(parents=True, exist_ok=True)
    out: list[str] = []
    for i in range(min(len(doc), max_pages)):
        page = doc[i]
        # Render at 150 DPI for crisp visual verification of small Chinese tariff headers
        pix = page.get_pixmap(dpi=150)
        p_path = preview_dir / f"{stem}_p{i + 1}.png"
        pix.save(str(p_path))
        out.append(str(p_path))
    return out


def validate_result(res: FetchResult, region: RegionConfig, preview_dir: Path) -> ValidationResult:
    vr = ValidationResult()
    if res.status != "downloaded" or not res.saved_path:
        vr.status = "skipped"
        return vr

    fpath = Path(res.saved_path)
    if not fpath.exists():
        vr.status = "failed"
        vr.issues.append(f"Saved file missing on disk: {fpath}")
        return vr

    data = fpath.read_bytes()
    vr.size_bytes = len(data)
    vr.sha256 = _sha256_bytes(data)

    if vr.size_bytes < MIN_FILE_BYTES:
        vr.issues.append(f"File too small ({vr.size_bytes} bytes < {MIN_FILE_BYTES})")

    detected_ext, sniff_reason = sniff_file_type(data)
    vr.detected_ext = detected_ext
    if not detected_ext:
        vr.status = "failed"
        vr.issues.append(f"Invalid file magic: {sniff_reason}")
        return vr

    actual_ext = fpath.suffix.lower()
    if actual_ext == ".jpeg":
        actual_ext = ".jpg"
    if detected_ext != actual_ext:
        vr.issues.append(f"Extension mismatch: filename={actual_ext}, magic={detected_ext} ({sniff_reason})")

    # Check title metadata as baseline
    meta_title = res.article_title or ""
    meta_topic_ok = is_proxy_price_notice(meta_title)
    meta_month_ok = matches_target_month(meta_title, res.target_month)
    meta_region_ok, meta_region_kw, meta_forbidden = _check_region_keywords(normalize_for_match(meta_title), region)
    # Note: Guangxi/Shaanxi titles sometimes omit province name ("2027年1月代理购电相关价格表"),
    # so content check is authoritative for text files; meta_region_ok is only supplementary.

    if detected_ext == ".xlsx":
        try:
            text = _extract_xlsx_text(fpath)
            norm = normalize_for_match(text)
            vr.text_length = len(norm)
            vr.text_snippet = text[:400].replace("\n", " | ")
            vr.topic_ok = has_proxy_topic_in_content(text)
            vr.month_ok = matches_target_month(text, res.target_month)
            vr.region_ok, vr.matched_region_keyword, vr.forbidden_hits = _check_region_keywords(norm, region)
            res.format_priority_score = format_priority(".xlsx")
            if not vr.topic_ok:
                vr.issues.append("Excel content missing proxy purchase keywords")
            if not vr.month_ok:
                vr.issues.append(f"Excel content missing target month {res.target_month}")
            if not vr.region_ok:
                vr.issues.append(
                    f"Excel region check failed (matched={vr.matched_region_keyword}, forbidden={vr.forbidden_hits})"
                )
        except Exception as exc:
            vr.issues.append(f"Failed to parse .xlsx: {exc}")

        vr.status = "passed" if not vr.issues else "failed"
        return vr

    if detected_ext == ".xls":
        try:
            text = _extract_xls_text(fpath)
            norm = normalize_for_match(text)
            vr.text_length = len(norm)
            vr.text_snippet = text[:400].replace("\n", " | ")
            vr.topic_ok = has_proxy_topic_in_content(text)
            vr.month_ok = matches_target_month(text, res.target_month)
            vr.region_ok, vr.matched_region_keyword, vr.forbidden_hits = _check_region_keywords(norm, region)
            res.format_priority_score = format_priority(".xls")
            if not vr.topic_ok:
                vr.issues.append("XLS content missing proxy purchase keywords")
            if not vr.month_ok:
                vr.issues.append(f"XLS content missing target month {res.target_month}")
            if not vr.region_ok:
                vr.issues.append(
                    f"XLS region check failed (matched={vr.matched_region_keyword}, forbidden={vr.forbidden_hits})"
                )
        except Exception as exc:
            vr.issues.append(f"Failed to parse .xls: {exc}")

        vr.status = "passed" if not vr.issues else "failed"
        return vr

    if detected_ext == ".pdf":
        try:
            doc = pymupdf.open(str(fpath))
            try:
                vr.page_count = len(doc)
                if vr.page_count == 0:
                    vr.issues.append("PDF has 0 pages")
                    vr.status = "failed"
                    return vr

                full_text_parts: list[str] = []
                image_pages = 0
                for page in doc:
                    t = page.get_text("text") or ""
                    full_text_parts.append(t)
                    if page.get_images(full=True):
                        image_pages += 1

                full_text = "\n".join(full_text_parts)
                norm = normalize_for_match(full_text)
                vr.text_length = len(norm)
                vr.text_snippet = full_text[:400].replace("\n", " | ")

                if vr.text_length >= 80 and image_pages == 0:
                    vr.pdf_type = "pdf_text"
                elif vr.text_length >= 40 and image_pages > 0:
                    # Check if a PDF has very sparse text on page 1 (e.g. only watermark/seal) vs real text
                    if vr.text_length < 150:
                        vr.pdf_type = "pdf_scanned"
                    else:
                        vr.pdf_type = "pdf_mixed"
                else:
                    vr.pdf_type = "pdf_scanned"

                res.format_priority_score = format_priority(".pdf", vr.pdf_type)

                if vr.pdf_type in ("pdf_text", "pdf_mixed"):
                    vr.topic_ok = has_proxy_topic_in_content(full_text)
                    vr.month_ok = matches_target_month(full_text, res.target_month)
                    # Check forbidden only against non-empty hits; also allow metadata fallback if single-city label omitted
                    vr.region_ok, vr.matched_region_keyword, vr.forbidden_hits = _check_region_keywords(norm, region)
                    if not vr.topic_ok:
                        vr.issues.append("PDF text missing proxy purchase keywords")
                    if not vr.month_ok:
                        vr.issues.append(f"PDF text missing target month {res.target_month}")
                    if vr.forbidden_hits:
                        vr.issues.append(f"PDF text contains forbidden cross-province keywords: {vr.forbidden_hits}")
                    elif not vr.region_ok:
                        vr.issues.append(f"PDF text missing expected region keywords: {region.expected_keywords}")
                    if vr.pdf_type == "pdf_mixed" and (not vr.topic_ok or not vr.month_ok or not vr.region_ok):
                        # Render preview for visual inspection when mixed PDF text layer is partial
                        vr.preview_paths = _render_pdf_previews(doc, preview_dir, fpath.stem, max_pages=2)
                    vr.status = "passed" if not vr.issues else "failed"
                else:
                    # Scanned PDF: render previews for visual audit, validate metadata baseline
                    vr.preview_paths = _render_pdf_previews(doc, preview_dir, fpath.stem, max_pages=2)
                    vr.topic_ok = meta_topic_ok
                    vr.month_ok = meta_month_ok
                    vr.region_ok = True if not meta_forbidden else False
                    vr.matched_region_keyword = meta_region_kw
                    vr.forbidden_hits = meta_forbidden
                    if not meta_topic_ok:
                        vr.issues.append(f"Scanned PDF metadata title failed topic check: {meta_title!r}")
                    if not meta_month_ok:
                        vr.issues.append(f"Scanned PDF metadata title failed month check: {meta_title!r}")
                    if meta_forbidden:
                        vr.issues.append(f"Scanned PDF metadata contains forbidden keywords: {meta_forbidden}")
                    vr.status = "passed_pending_visual" if not vr.issues else "failed"
            finally:
                doc.close()
        except Exception as exc:
            vr.issues.append(f"Failed to parse PDF: {exc}")
            vr.status = "failed"
        return vr

    if detected_ext in (".png", ".jpg", ".webp"):
        try:
            with Image.open(fpath) as im:
                im.load()
                w, h = im.size
                vr.image_dimensions = f"{w}x{h}"
                if w < 300 or h < 300:
                    vr.issues.append(f"Image resolution too small: {w}x{h}")
            preview_dir.mkdir(parents=True, exist_ok=True)
            dst = preview_dir / f"{fpath.stem}{actual_ext}"
            shutil.copy2(fpath, dst)
            vr.preview_paths = [str(dst)]
            vr.topic_ok = meta_topic_ok
            vr.month_ok = meta_month_ok
            vr.region_ok = True if not meta_forbidden else False
            vr.matched_region_keyword = meta_region_kw
            vr.forbidden_hits = meta_forbidden
            if not meta_topic_ok:
                vr.issues.append(f"Image metadata title failed topic check: {meta_title!r}")
            if not meta_month_ok:
                vr.issues.append(f"Image metadata title failed month check: {meta_title!r}")
            if meta_forbidden:
                vr.issues.append(f"Image metadata contains forbidden keywords: {meta_forbidden}")
            vr.status = "passed_pending_visual" if not vr.issues else "failed"
        except Exception as exc:
            vr.issues.append(f"Failed to open image: {exc}")
            vr.status = "failed"
        return vr

    vr.status = "failed"
    vr.issues.append(f"Unsupported file format: {detected_ext}")
    return vr
