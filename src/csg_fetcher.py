"""China Southern Power Grid (95598.csg.cn) direct HTTP JSON API fetcher."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse, parse_qs

import requests
from bs4 import BeautifulSoup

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

CSG_BASE = "https://95598.csg.cn"
API_COLUMN_LIST = f"{CSG_BASE}/ucs/ma/wt/searchService/queryColumnList"
API_INFO_LIST = f"{CSG_BASE}/ucs/ma/wt/searchService/queryInformationList"
API_POWER_LIST = f"{CSG_BASE}/ucs/ma/wt/searchService/queryPowerList"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": f"{CSG_BASE}/",
}


class CSGFetcher:
    def __init__(self, timeout: int = 30, retries: int = 3):
        self.timeout = timeout
        self.retries = retries
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)

    def _post_json(self, url: str, payload: dict) -> dict:
        last_err: Optional[Exception] = None
        for attempt in range(1, self.retries + 1):
            try:
                resp = self.session.post(url, json=payload, timeout=self.timeout)
                resp.raise_for_status()
                return resp.json()
            except Exception as exc:
                last_err = exc
                LOGGER.warning("CSG POST retry %d/%d %s failed: %s", attempt, self.retries, url, exc)
                time.sleep(1.5 * attempt)
        raise RuntimeError(f"CSG POST failed after {self.retries} retries: {url} -> {last_err}")

    def _get(self, url: str) -> requests.Response:
        last_err: Optional[Exception] = None
        for attempt in range(1, self.retries + 1):
            try:
                resp = self.session.get(url, timeout=self.timeout)
                resp.raise_for_status()
                return resp
            except Exception as exc:
                last_err = exc
                LOGGER.warning("CSG GET retry %d/%d %s failed: %s", attempt, self.retries, url, exc)
                time.sleep(1.5 * attempt)
        raise RuntimeError(f"CSG GET failed after {self.retries} retries: {url} -> {last_err}")

    def _find_price_class_id(self, area_code: str) -> str:
        full_code = area_code.ljust(6, "0")
        top = self._post_json(
            API_COLUMN_LIST,
            {"areaCode": full_code, "module": "1", "parentId": "1", "version": "cn"},
        )
        top_items = top.get("data") or []
        info_col = next((c for c in top_items if "信息公开" in (c.get("className") or "")), None)
        if not info_col:
            raise RuntimeError(f"CSG {area_code}: '信息公开' column not found in {[c.get('className') for c in top_items]}")
        sub = self._post_json(
            API_COLUMN_LIST,
            {
                "areaCode": full_code,
                "module": "1",
                "parentId": info_col["classId"],
                "version": "cn",
                "keyword": "",
            },
        )
        sub_items = sub.get("data") or []
        price_col = next((c for c in sub_items if "电价及收费标准" in (c.get("className") or "")), None)
        if not price_col:
            price_col = next((c for c in sub_items if "电价" in (c.get("className") or "")), None)
        if not price_col:
            raise RuntimeError(f"CSG {area_code}: price column not found in {[c.get('className') for c in sub_items]}")
        return price_col["classId"]

    def _query_info_list(self, area_code: str, level: str, class_id: str, page_size: int = 25) -> list[dict]:
        resp = self._post_json(
            API_INFO_LIST,
            {
                "areaCode": area_code,
                "level": level,
                "classId": class_id,
                "pageNo": 1,
                "pageSize": page_size,
                "version": "cn",
            },
        )
        return (resp.get("data") or {}).get("infoList") or []

    def _extract_candidates_from_item(self, item: dict) -> tuple[list[CandidateFile], list[str]]:
        candidates: list[CandidateFile] = []
        notes: list[str] = []
        info_type = str(item.get("infoType") or "")
        link = (item.get("link") or "").strip()
        title = (item.get("infoTitle") or "").strip()
        if not link:
            return candidates, ["missing link in infoList item"]
        abs_link = urljoin(CSG_BASE, link)
        lower = abs_link.lower()
        is_direct_file = (
            info_type == "2"
            or "downloadfiles" in lower
            or any(lower.split("?")[0].endswith(ext) for ext in (".xlsx", ".xls", ".pdf", ".png", ".jpg", ".jpeg"))
        )
        if is_direct_file:
            hint_ext = infer_ext_from_text(abs_link) or infer_ext_from_text(title)
            candidates.append(
                CandidateFile(
                    label=title,
                    url=abs_link,
                    hint_ext=hint_ext,
                    source_kind="attachment",
                    priority=format_priority(hint_ext or ".pdf"),
                )
            )
            return candidates, notes

        # Fetch HTML detail page and extract attachment links + inline images
        resp = self._get(abs_link)
        resp.encoding = resp.apparent_encoding or "utf-8"
        soup = BeautifulSoup(resp.text, "html.parser")
        seen_urls: set[str] = set()

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href or href.startswith("javascript:") or href.startswith("#"):
                continue
            full_url = urljoin(abs_link, href)
            if full_url in seen_urls:
                continue
            label = a.get_text(" ", strip=True) or title
            low_u = full_url.lower()
            ext = infer_ext_from_text(full_url) or infer_ext_from_text(label)
            if "downloadfiles" in low_u or ext in (".xlsx", ".xls", ".pdf", ".png", ".jpg", ".webp"):
                seen_urls.add(full_url)
                candidates.append(
                    CandidateFile(
                        label=label,
                        url=full_url,
                        hint_ext=ext,
                        source_kind="attachment",
                        priority=format_priority(ext or ".pdf") + 5,  # prefer explicit attachment over inline img
                    )
                )

        for img in soup.find_all("img", src=True):
            src = img["src"].strip()
            if not src or src.startswith("data:"):
                continue
            full_url = urljoin(abs_link, src)
            if full_url in seen_urls:
                continue
            ext = infer_ext_from_text(full_url) or ".jpg"
            seen_urls.add(full_url)
            candidates.append(
                CandidateFile(
                    label=img.get("alt") or title,
                    url=full_url,
                    hint_ext=ext,
                    source_kind="inline_image",
                    priority=format_priority(ext),
                )
            )

        return candidates, notes

    def fetch_region(self, region: RegionConfig, target_month: str, raw_dir: Path) -> FetchResult:
        res = FetchResult(
            seq=region.seq,
            id=region.id,
            region_name=region.name,
            source=region.source,
            covered_regions=region.covered_regions,
            target_month=target_month,
            status="failed",
            entry_path="csg_api",
        )
        if not region.area_code:
            res.error = "Missing area_code for CSG region"
            return res

        try:
            class_id = self._find_price_class_id(region.area_code)
            items = self._query_info_list(region.area_code, "1", class_id, page_size=25)
            proxy_items = [it for it in items if is_proxy_price_notice(it.get("infoTitle") or "")]
            if proxy_items:
                # Sort by publishTime desc so latest is deterministic
                proxy_items.sort(key=lambda x: x.get("publishTime") or "", reverse=True)
                res.latest_available_title = proxy_items[0].get("infoTitle")
                res.latest_available_time = proxy_items[0].get("publishTime")

            matched = [it for it in proxy_items if matches_target_month(it.get("infoTitle") or "", target_month)]

            # Fallback: check level=2 bureau list if level=1 has no match for target month
            if not matched:
                try:
                    powers = self._post_json(API_POWER_LIST, {"areaCode": region.area_code})
                    for p_item in powers.get("data") or []:
                        if str(p_item.get("level")) == "2":
                            sub_items = self._query_info_list(p_item["areaCode"], "2", class_id, page_size=20)
                            sub_proxy = [it for it in sub_items if is_proxy_price_notice(it.get("infoTitle") or "")]
                            sub_matched = [it for it in sub_proxy if matches_target_month(it.get("infoTitle") or "", target_month)]
                            if sub_matched:
                                matched = sub_matched
                                res.notes.append(f"Matched via level=2 bureau {p_item.get('areaName')} ({p_item.get('areaCode')})")
                                break
                except Exception as exc:
                    res.notes.append(f"level=2 fallback skipped: {exc}")

            if not matched:
                res.status = "not_published_yet"
                res.notes.append(
                    f"No matching {target_month} proxy price item on CSG API (checked {len(items)} items; "
                    f"latest proxy item: {res.latest_available_title} [{res.latest_available_time}])"
                )
                return res

            # Sort matched by publishTime desc
            matched.sort(key=lambda x: x.get("publishTime") or "", reverse=True)
            chosen_item = matched[0]
            res.article_title = chosen_item.get("infoTitle")
            res.publish_time = chosen_item.get("publishTime")
            res.article_url = urljoin(CSG_BASE, chosen_item.get("link") or "")

            candidates, extract_notes = self._extract_candidates_from_item(chosen_item)
            res.notes.extend(extract_notes)
            if not candidates:
                res.status = "failed"
                res.error = f"Matched article {res.article_title} but found no downloadable files or images"
                return res

            # Rank by format priority (Excel > PDF > PNG > JPG)
            candidates.sort(key=lambda c: c.priority, reverse=True)
            res.candidates_found = [
                {"label": c.label, "url": c.url, "hint_ext": c.hint_ext, "source_kind": c.source_kind, "priority": c.priority}
                for c in candidates
            ]

            raw_dir.mkdir(parents=True, exist_ok=True)
            last_dl_err: Optional[str] = None
            for cand in candidates:
                try:
                    dl_resp = self._get(cand.url)
                    data = dl_resp.content
                    real_ext, sniff_reason = sniff_file_type(data)
                    if not real_ext or real_ext not in (".xlsx", ".xls", ".pdf", ".png", ".jpg", ".webp"):
                        last_dl_err = f"Candidate {cand.url} invalid file type ({sniff_reason}, {len(data)} bytes)"
                        LOGGER.warning(last_dl_err)
                        continue
                    # Extract original filename hint from Content-Disposition or query string
                    orig_name = self._extract_original_name(dl_resp, cand, real_ext)
                    saved_name = build_output_filename(region.seq, region.name, target_month, real_ext)
                    saved_path = raw_dir / saved_name
                    saved_path.write_bytes(data)

                    res.status = "downloaded"
                    res.download_url = cand.url
                    res.original_filename = orig_name
                    res.saved_filename = saved_name
                    res.saved_path = str(saved_path)
                    res.file_ext = real_ext
                    res.format_priority_score = format_priority(real_ext)
                    LOGGER.info("CSG [%02d %s] saved %s (%d bytes, %s)", region.seq, region.name, saved_name, len(data), sniff_reason)
                    return res
                except Exception as exc:
                    last_dl_err = f"Candidate download failed {cand.url}: {exc}"
                    LOGGER.warning(last_dl_err)

            res.status = "failed"
            res.error = last_dl_err or "All candidates failed"
            return res

        except Exception as exc:
            res.status = "failed"
            res.error = str(exc)
            LOGGER.exception("CSG [%02d %s] failed: %s", region.seq, region.name, exc)
            return res

    @staticmethod
    def _extract_original_name(resp: requests.Response, cand: CandidateFile, real_ext: str) -> str:
        cd = resp.headers.get("Content-Disposition") or ""
        if "filename=" in cd:
            part = cd.split("filename=", 1)[1].strip().strip('"').strip("'")
            if part:
                return part
        qs = parse_qs(urlparse(cand.url).query)
        if "documentName" in qs and qs["documentName"]:
            dn = qs["documentName"][0]
            if not dn.lower().endswith(real_ext):
                return f"{dn}{real_ext}"
            return dn
        path_name = Path(urlparse(cand.url).path).name
        if path_name:
            return path_name
        return f"{cand.label}{real_ext}"
