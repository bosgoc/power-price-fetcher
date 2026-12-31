"""Inner Mongolia West (Mengxi) proxy purchase price fetcher across official municipal portals."""

from __future__ import annotations

import io
import logging
import re
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse

import pymupdf
import requests
from bs4 import BeautifulSoup
from PIL import Image

from .models import (
    CandidateFile,
    FetchResult,
    RegionConfig,
    build_output_filename,
    format_priority,
    infer_ext_from_text,
    is_proxy_price_notice,
    matches_target_month,
    sniff_file_type,
)

LOGGER = logging.getLogger(__name__)

DEFAULT_LIST_URLS = [
    "https://fgw.wuhai.gov.cn/fgw/507589/507597/index.html",
    "https://www.zxbq.gov.cn/zxbq/zwgk/zfxxgk/fdzdgknr/tzgg/index.html",
]
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

ASSET_EXCLUDE_SUBSTRS = (
    "uiframework/commonresource",
    "commonresource",
    "imagedir",
    "filedir",
    "favicon",
    "qrcode",
    "wx.jpg",
    "logo",
    "banner",
    "icon",
    "footer",
    "header",
)


def _bundle_images_to_pdf(images: list[tuple[bytes, int, int]]) -> bytes:
    """Losslessly embed one or more image streams into a single multi-page PDF."""
    doc = pymupdf.open()
    try:
        for img_bytes, w, h in images:
            page = doc.new_page(width=w, height=h)
            page.insert_image(page.rect, stream=img_bytes)
        return doc.tobytes(deflate=True)
    finally:
        doc.close()


class MengxiFetcher:
    def __init__(self, timeout: int = 30, retries: int = 3):
        self.timeout = timeout
        self.retries = retries
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)

    def _get(self, url: str) -> requests.Response:
        last_err: Optional[Exception] = None
        for attempt in range(1, self.retries + 1):
            try:
                resp = self.session.get(url, timeout=self.timeout)
                resp.raise_for_status()
                return resp
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code == 404:
                    raise
                last_err = exc
                LOGGER.warning("Mengxi GET retry %d/%d %s failed: %s", attempt, self.retries, url, exc)
                time.sleep(1.5 * attempt)
            except Exception as exc:
                last_err = exc
                LOGGER.warning("Mengxi GET retry %d/%d %s failed: %s", attempt, self.retries, url, exc)
                time.sleep(1.5 * attempt)
        raise RuntimeError(f"Mengxi GET failed after {self.retries} retries: {url} -> {last_err}")

    def _parse_list_page(self, list_url: str) -> list[dict]:
        resp = self._get(list_url)
        resp.encoding = resp.apparent_encoding or "utf-8"
        soup = BeautifulSoup(resp.text, "html.parser")
        results: list[dict] = []
        seen: set[str] = set()
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            title = (a.get("title") or a.get_text(" ", strip=True) or "").strip()
            if not title or not href or href.startswith("javascript:"):
                continue
            if "内蒙古电力" not in title and "代理购电" not in title:
                continue
            abs_url = urljoin(list_url, href)
            if abs_url in seen:
                continue
            seen.add(abs_url)
            parent_text = a.parent.get_text(" ", strip=True) if a.parent else ""
            dm = re.search(r"(\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2})", parent_text)
            pub_date = dm.group(1) if dm else ""
            results.append({"title": title, "url": abs_url, "publish_time": pub_date})
        return results

    def _fetch_detail_soup(self, article_url: str) -> tuple[BeautifulSoup, str, str]:
        resp = self._get(article_url)
        resp.encoding = resp.apparent_encoding or "utf-8"
        soup = BeautifulSoup(resp.text, "html.parser")
        page_title = soup.title.get_text(" ", strip=True) if soup.title else ""
        # Check common heading tags for cleaner full title
        heading = ""
        for tag in ("h1", "h2"):
            el = soup.find(tag)
            if el:
                ht = el.get_text(" ", strip=True)
                if "代理购电" in ht or "内蒙古电力" in ht:
                    heading = ht
                    break
        full_title = heading or page_title.split("_")[0].strip() or page_title
        pub_date = ""
        text_all = soup.get_text(" ", strip=True)
        pm = re.search(r"发布(?:时间|日期)[：:\s]*(\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2})", text_all)
        if pm:
            pub_date = pm.group(1)
        return soup, full_title, pub_date

    def _extract_assets_from_soup(
        self, soup: BeautifulSoup, article_url: str, title: str
    ) -> tuple[list[CandidateFile], list[CandidateFile]]:
        """Return (doc_attachments, ordered_article_images)."""
        attachments: list[CandidateFile] = []
        images: list[CandidateFile] = []
        seen: set[str] = set()

        parsed = urlparse(article_url)
        article_dir = str(Path(parsed.path).parent).replace("\\", "/")

        def is_excluded(url: str) -> bool:
            low = url.lower()
            return any(s in low for s in ASSET_EXCLUDE_SUBSTRS)

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href or href.startswith("javascript:") or href.startswith("#"):
                continue
            full_url = urljoin(article_url, href)
            if full_url in seen or is_excluded(full_url):
                continue
            ext = infer_ext_from_text(full_url) or infer_ext_from_text(a.get_text(" ", strip=True))
            if ext in (".xlsx", ".xls", ".pdf"):
                seen.add(full_url)
                attachments.append(
                    CandidateFile(
                        label=a.get_text(" ", strip=True) or title,
                        url=full_url,
                        hint_ext=ext,
                        source_kind="attachment",
                        priority=format_priority(ext) + 5,
                    )
                )

        attachments.sort(key=lambda c: c.priority, reverse=True)

        # Preserve exact DOM order for sequential multi-page notice images
        for img in soup.find_all("img", src=True):
            src = img["src"].strip()
            if not src or src.startswith("data:"):
                continue
            full_url = urljoin(article_url, src)
            if full_url in seen or is_excluded(full_url):
                continue
            ext = infer_ext_from_text(full_url)
            if ext not in (".png", ".jpg", ".webp"):
                continue
            img_path = urlparse(full_url).path
            in_article_dir = bool(article_dir and article_dir != "/" and article_dir in img_path)
            if not in_article_dir:
                continue
            seen.add(full_url)
            images.append(
                CandidateFile(
                    label=img.get("alt") or title,
                    url=full_url,
                    hint_ext=ext,
                    source_kind="inline_image",
                    priority=format_priority(ext) + 2,
                )
            )

        return attachments, images

    def _try_portal(
        self, list_url: str, region: RegionConfig, target_month: str, raw_dir: Path
    ) -> tuple[Optional[FetchResult], Optional[str], Optional[str], Optional[str]]:
        """Try one official portal list_url. Returns (result_if_downloaded_or_err, latest_title, latest_time, err)."""
        items = self._parse_list_page(list_url)
        proxy_items = [it for it in items if is_proxy_price_notice(it["title"])]
        if not proxy_items:
            p2_url = list_url.replace("index.html", "index_1.html")
            try:
                items.extend(self._parse_list_page(p2_url))
                proxy_items = [it for it in items if is_proxy_price_notice(it["title"])]
            except Exception:
                pass

        latest_title = proxy_items[0]["title"] if proxy_items else None
        latest_time = proxy_items[0]["publish_time"] if proxy_items else None

        # Direct title matches first
        matched = [it for it in proxy_items if matches_target_month(it["title"], target_month)]

        # Also check truncated titles (e.g. "...（执行时间：2027...") by inspecting top 3 detail pages
        truncated_cands = [
            it
            for it in proxy_items[:5]
            if it not in matched and ("..." in it["title"] or "…" in it["title"])
        ]
        resolved_details: dict[str, tuple[BeautifulSoup, str, str]] = {}
        for it in truncated_cands[:3]:
            try:
                soup, full_title, det_date = self._fetch_detail_soup(it["url"])
                resolved_details[it["url"]] = (soup, full_title, det_date)
                if is_proxy_price_notice(full_title) and matches_target_month(full_title, target_month):
                    matched.append(
                        {
                            "title": full_title,
                            "url": it["url"],
                            "publish_time": it["publish_time"] or det_date,
                        }
                    )
            except Exception as exc:
                LOGGER.warning("Mengxi detail peek failed %s: %s", it["url"], exc)

        if not matched:
            p2_url = list_url.replace("index.html", "index_1.html")
            try:
                p2_items = self._parse_list_page(p2_url)
                matched = [
                    it
                    for it in p2_items
                    if is_proxy_price_notice(it["title"]) and matches_target_month(it["title"], target_month)
                ]
            except Exception:
                pass

        if not matched:
            return None, latest_title, latest_time, None

        chosen = matched[0]
        if chosen["url"] in resolved_details:
            soup, full_title, det_date = resolved_details[chosen["url"]]
        else:
            soup, full_title, det_date = self._fetch_detail_soup(chosen["url"])

        article_title = full_title if (is_proxy_price_notice(full_title) and matches_target_month(full_title, target_month)) else chosen["title"]
        pub_time = chosen["publish_time"] or det_date

        attachments, images = self._extract_assets_from_soup(soup, chosen["url"], article_title)
        all_cands = attachments + images
        if not all_cands:
            return None, latest_title, latest_time, f"Matched {article_title} ({chosen['url']}) but found no attachments or article images"

        host = urlparse(list_url).netloc
        res = FetchResult(
            seq=region.seq,
            id=region.id,
            region_name=region.name,
            source=region.source,
            covered_regions=region.covered_regions,
            target_month=target_month,
            status="failed",
            entry_path=f"mengxi_{host}",
            article_title=article_title,
            publish_time=pub_time,
            article_url=chosen["url"],
            latest_available_title=latest_title or article_title,
            latest_available_time=latest_time or pub_time,
            candidates_found=[
                {"label": c.label, "url": c.url, "hint_ext": c.hint_ext, "source_kind": c.source_kind, "priority": c.priority}
                for c in all_cands
            ],
        )

        raw_dir.mkdir(parents=True, exist_ok=True)
        last_err: Optional[str] = None

        # 1. Prefer document attachments (Excel / PDF)
        for cand in attachments:
            try:
                dl = self._get(cand.url)
                data = dl.content
                real_ext, sniff_reason = sniff_file_type(data)
                if real_ext not in (".xlsx", ".xls", ".pdf"):
                    last_err = f"Invalid attachment {cand.url}: {sniff_reason} ({len(data)} bytes)"
                    continue
                saved_name = build_output_filename(region.seq, region.name, target_month, real_ext)
                saved_path = raw_dir / saved_name
                saved_path.write_bytes(data)

                res.status = "downloaded"
                res.download_url = cand.url
                res.original_filename = Path(urlparse(cand.url).path).name or f"mengxi{real_ext}"
                res.saved_filename = saved_name
                res.saved_path = str(saved_path)
                res.file_ext = real_ext
                res.format_priority_score = format_priority(real_ext)
                res.notes.append(f"Official municipal portal ({host}) republication of Inner Mongolia Power Group (Mengxi) unified tariff")
                return res, latest_title, latest_time, None
            except Exception as exc:
                last_err = f"Attachment download error {cand.url}: {exc}"

        # 2. Fall back to article images: single image stays raw; multiple images bundle losslessly into 1 PDF
        valid_imgs: list[tuple[CandidateFile, bytes, str, int, int]] = []
        for cand in images:
            try:
                dl = self._get(cand.url)
                data = dl.content
                real_ext, sniff_reason = sniff_file_type(data)
                if real_ext not in (".png", ".jpg", ".webp"):
                    LOGGER.warning("Skipping non-image asset %s (%s)", cand.url, sniff_reason)
                    continue
                with Image.open(io.BytesIO(data)) as im:
                    im.load()
                    w, h = im.size
                if w < 300 or h < 300:
                    LOGGER.warning("Skipping small decorative image %s (%dx%d)", cand.url, w, h)
                    continue
                valid_imgs.append((cand, data, real_ext, w, h))
            except Exception as exc:
                last_err = f"Image download error {cand.url}: {exc}"

        if len(valid_imgs) == 1:
            cand, data, real_ext, w, h = valid_imgs[0]
            saved_name = build_output_filename(region.seq, region.name, target_month, real_ext)
            saved_path = raw_dir / saved_name
            saved_path.write_bytes(data)
            res.status = "downloaded"
            res.download_url = cand.url
            res.original_filename = Path(urlparse(cand.url).path).name or f"mengxi{real_ext}"
            res.saved_filename = saved_name
            res.saved_path = str(saved_path)
            res.file_ext = real_ext
            res.format_priority_score = format_priority(real_ext)
            res.notes.append(f"Official municipal portal ({host}) single notice image ({w}x{h}) for Mengxi unified tariff")
            return res, latest_title, latest_time, None

        if len(valid_imgs) > 1:
            pdf_bytes = _bundle_images_to_pdf([(d, w, h) for _, d, _, w, h in valid_imgs])
            saved_name = build_output_filename(region.seq, region.name, target_month, ".pdf")
            saved_path = raw_dir / saved_name
            saved_path.write_bytes(pdf_bytes)
            res.status = "downloaded"
            res.download_url = "; ".join(c.url for c, _, _, _, _ in valid_imgs)
            res.original_filename = f"{len(valid_imgs)}_images_bundled.pdf"
            res.saved_filename = saved_name
            res.saved_path = str(saved_path)
            res.file_ext = ".pdf"
            res.format_priority_score = format_priority(".pdf", "pdf_scanned")
            res.notes.append(
                f"Official municipal portal ({host}) republication of Mengxi unified tariff; "
                f"losslessly bundled {len(valid_imgs)} sequential original images into 1 multi-page PDF"
            )
            return res, latest_title, latest_time, None

        return None, latest_title, latest_time, last_err or "All Mengxi candidates failed"

    def fetch_region(self, region: RegionConfig, target_month: str, raw_dir: Path) -> FetchResult:
        urls = list(region.list_urls or ([region.list_url] if region.list_url else DEFAULT_LIST_URLS))
        res = FetchResult(
            seq=region.seq,
            id=region.id,
            region_name=region.name,
            source=region.source,
            covered_regions=region.covered_regions,
            target_month=target_month,
            status="failed",
            entry_path="mengxi_multi_portal",
        )
        portal_notes: list[str] = []
        last_err: Optional[str] = None
        latest_title: Optional[str] = None
        latest_time: Optional[str] = None

        for list_url in urls:
            host = urlparse(list_url).netloc
            try:
                hit_res, lt, ltm, err = self._try_portal(list_url, region, target_month, raw_dir)
                if lt and not latest_title:
                    latest_title, latest_time = lt, ltm
                if hit_res and hit_res.status == "downloaded":
                    if portal_notes:
                        hit_res.notes.extend(portal_notes)
                    LOGGER.info(
                        "Mengxi [%02d %s] saved %s from %s (%d bytes)",
                        region.seq,
                        region.name,
                        hit_res.saved_filename,
                        host,
                        Path(hit_res.saved_path).stat().st_size,
                    )
                    return hit_res
                if err:
                    last_err = f"{host}: {err}"
                    portal_notes.append(last_err)
                else:
                    portal_notes.append(f"{host}: not published yet (latest: {lt} [{ltm}])")
            except Exception as exc:
                last_err = f"{host}: {exc}"
                portal_notes.append(last_err)
                LOGGER.warning("Mengxi portal %s error: %s", host, exc)

        res.latest_available_title = latest_title
        res.latest_available_time = latest_time
        res.notes.extend(portal_notes)
        if last_err and all("not published yet" not in n for n in portal_notes):
            res.status = "failed"
            res.error = last_err
        else:
            res.status = "not_published_yet"
        return res
