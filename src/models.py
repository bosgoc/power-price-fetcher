"""Data models and shared matching, sniffing, and naming helpers."""

from __future__ import annotations

import io
import json
import re
import zipfile
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Optional


@dataclass
class RegionConfig:
    seq: int
    id: str
    name: str
    source: str  # "sgcc" | "csg" | "mengxi"
    covered_regions: list[str]
    expected_keywords: list[str]
    forbidden_keywords: list[str] = field(default_factory=list)
    portal_label: Optional[str] = None
    area_code: Optional[str] = None
    list_url: Optional[str] = None
    list_urls: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RegionConfig":
        raw_urls = data.get("list_urls") or []
        if not raw_urls and data.get("list_url"):
            raw_urls = [data["list_url"]]
        return cls(
            seq=data["seq"],
            id=data["id"],
            name=data["name"],
            source=data["source"],
            covered_regions=list(data.get("covered_regions", [data["name"]])),
            expected_keywords=list(data.get("expected_keywords", [data["name"]])),
            forbidden_keywords=list(data.get("forbidden_keywords", [])),
            portal_label=data.get("portal_label"),
            area_code=data.get("area_code"),
            list_url=data.get("list_url"),
            list_urls=list(raw_urls),
        )


@dataclass
class CandidateFile:
    label: str
    url: str
    hint_ext: str = ""
    source_kind: str = "attachment"  # "attachment" | "inline_image" | "homepage_card"
    priority: int = 0


@dataclass
class ValidationResult:
    status: str = "not_checked"  # "passed" | "passed_pending_visual" | "failed" | "skipped"
    detected_ext: Optional[str] = None
    pdf_type: Optional[str] = None  # "pdf_text" | "pdf_mixed" | "pdf_scanned"
    page_count: Optional[int] = None
    text_length: Optional[int] = None
    image_dimensions: Optional[str] = None
    sha256: Optional[str] = None
    size_bytes: int = 0
    topic_ok: Optional[bool] = None
    month_ok: Optional[bool] = None
    region_ok: Optional[bool] = None
    forbidden_hits: list[str] = field(default_factory=list)
    matched_region_keyword: Optional[str] = None
    preview_paths: list[str] = field(default_factory=list)
    text_snippet: str = ""
    issues: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FetchResult:
    seq: int
    id: str
    region_name: str
    source: str
    covered_regions: list[str]
    target_month: str
    status: str  # "downloaded" | "not_published_yet" | "failed"
    article_title: Optional[str] = None
    publish_time: Optional[str] = None
    article_url: Optional[str] = None
    download_url: Optional[str] = None
    original_filename: Optional[str] = None
    saved_filename: Optional[str] = None
    saved_path: Optional[str] = None
    file_ext: Optional[str] = None
    format_priority_score: int = 0
    entry_path: Optional[str] = None  # e.g. "csg_api", "sgcc_list", "sgcc_homepage_card", "mengxi_wuhai_fgw"
    latest_available_title: Optional[str] = None
    latest_available_time: Optional[str] = None
    candidates_found: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error: Optional[str] = None
    validation: ValidationResult = field(default_factory=ValidationResult)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d


def load_regions(config_path: Path) -> list[RegionConfig]:
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    return [RegionConfig.from_dict(item) for item in raw]


def parse_target_month(target_month: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{4})-(\d{1,2})", target_month.strip())
    if not m:
        raise ValueError(f"Invalid target month format: {target_month!r}, expected YYYY-MM")
    year, month = int(m.group(1)), int(m.group(2))
    if not (1 <= month <= 12):
        raise ValueError(f"Month out of range: {month}")
    return year, month


def matches_target_month(text: str, target_month: str) -> bool:
    """Return True if text refers to target_month (e.g. 2027-01), avoiding 10/11/12 prefix collisions."""
    if not text:
        return False
    year, month = parse_target_month(target_month)
    # Normalize full-width digits and whitespace
    norm = text.translate(str.maketrans("０１２３４５６７８９／－．　", "0123456789/-. "))
    # Chinese year/month patterns: 2027年1月, 2027年01月, 2027年1月1日, 2027年1月份, 2027 年 1 月
    patterns = [
        rf"(?<!\d){year}\s*年\s*0?{month}\s*月",
        rf"(?<!\d){year}\s*[.\-/]\s*0?{month}(?!\d)",
        rf"(?<!\d){year}{month:02d}(?!\d)",
    ]
    for pat in patterns:
        if re.search(pat, norm):
            return True
    # Also handle phrasing like "二〇二七年一月" / "2027年元月"
    if month == 1 and re.search(rf"(?<!\d){year}\s*年\s*元\s*月", norm):
        return True
    return False


_PROXY_INCLUDE_RE = re.compile(r"(代理购电|代理工商业|代购电)")
_PROXY_EXCLUDE_TERMS = (
    "居民生活",
    "一户多人口",
    "政策解读",
    "常见问题",
    "问答",
    "操作指南",
    "办理流程",
    "科普",
    "收费标准汇编",
)


def is_proxy_price_notice(title: str) -> bool:
    """Check whether an announcement title is a monthly proxy purchase price notice."""
    if not title:
        return False
    cleaned = re.sub(r"\s+", "", title)
    if not _PROXY_INCLUDE_RE.search(cleaned):
        return False
    if any(term in cleaned for term in _PROXY_EXCLUDE_TERMS):
        return False
    # Exclude pure policy notices that don't mention price/tariff/table/announcement
    if "通知" in cleaned and not any(k in cleaned for k in ("价格", "电价", "价表", "公示", "公告")):
        return False
    return True


def has_proxy_topic_in_content(text: str) -> bool:
    """Check whether document content relates to proxy purchase electricity pricing."""
    if not text:
        return False
    cleaned = re.sub(r"\s+", "", text)
    return bool(_PROXY_INCLUDE_RE.search(cleaned))


def format_priority(ext: str, pdf_type: Optional[str] = None) -> int:
    """Higher score means higher priority: Excel > Text PDF > Mixed PDF > Scanned PDF > Images."""
    ext_norm = (ext or "").lower().strip()
    if ext_norm and not ext_norm.startswith("."):
        ext_norm = "." + ext_norm
    if ext_norm == ".xlsx":
        return 100
    if ext_norm == ".xls":
        return 95
    if ext_norm == ".pdf":
        if pdf_type == "pdf_text":
            return 80
        if pdf_type == "pdf_mixed":
            return 75
        if pdf_type == "pdf_scanned":
            return 65
        return 70
    if ext_norm == ".png":
        return 40
    if ext_norm in (".jpg", ".jpeg"):
        return 35
    if ext_norm == ".webp":
        return 30
    return 0


def infer_ext_from_text(text: str) -> str:
    """Infer file extension from a filename or URL label."""
    if not text:
        return ""
    base = text.split("?")[0].split("#")[0].lower()
    for ext in (".xlsx", ".xls", ".pdf", ".png", ".jpeg", ".jpg", ".webp"):
        if base.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    # Check query param documentType=pdf
    m = re.search(r"documenttype=([a-z0-9]+)", text.lower())
    if m:
        dt = m.group(1)
        if dt in ("xlsx", "xls", "pdf", "png", "jpg", "jpeg", "webp"):
            return ".jpg" if dt == "jpeg" else f".{dt}"
    return ""


def sniff_file_type(data: bytes) -> tuple[Optional[str], str]:
    """Inspect magic bytes to determine authentic file format and detect HTML/JSON error pages."""
    if not data:
        return None, "empty_bytes"
    head = data[:2048]
    if head.startswith(b"%PDF-"):
        return ".pdf", "pdf_magic"
    if b"%PDF-" in head[:1024]:
        return ".pdf", "pdf_magic_offset"
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return ".xls", "ole2_xls_magic"
    if head.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = zf.namelist()
                if any(n.startswith("xl/") for n in names):
                    return ".xlsx", "ooxml_xlsx_magic"
                if any(n.startswith("word/") for n in names):
                    return ".docx", "ooxml_docx_magic"
                if "[Content_Types].xml" in names:
                    return ".zip_office", "ooxml_unknown"
                return ".zip", "zip_magic"
        except zipfile.BadZipFile:
            return None, "corrupt_zip_or_xlsx"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "png_magic"
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg", "jpeg_magic"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp", "webp_magic"
    if head[:4] == b"GIF8":
        return ".gif", "gif_magic"

    # Check if server returned HTML or JSON error payload
    stripped = head.lstrip()
    low = stripped[:300].lower()
    if low.startswith(b"<!doctype") or low.startswith(b"<html") or b"<html" in low[:200]:
        return None, "html_response"
    if stripped.startswith(b"{") or stripped.startswith(b"["):
        return None, "json_response"
    return None, f"unknown_magic:{head[:12].hex()}"


_WIN_INVALID_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def sanitize_filename(name: str) -> str:
    cleaned = _WIN_INVALID_RE.sub("_", name.strip())
    return cleaned.strip(" .")


def build_output_filename(seq: int, region_name: str, target_month: str, ext: str) -> str:
    year, month = parse_target_month(target_month)
    yyyymm = f"{year}{month:02d}"
    ext_norm = ext.lower()
    if ext_norm == ".jpeg":
        ext_norm = ".jpg"
    if ext_norm and not ext_norm.startswith("."):
        ext_norm = "." + ext_norm
    raw_name = f"{seq:02d}_{region_name}_{yyyymm}_代理购电价格{ext_norm}"
    return sanitize_filename(raw_name)


def normalize_for_match(text: str) -> str:
    return re.sub(r"\s+", "", text or "")
