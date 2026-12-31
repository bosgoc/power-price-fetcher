"""State Grid (95598.cn) single-context Playwright SPA fetcher for 27 provincial regions."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import requests
from playwright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from .models import (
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

SGCC_BASE = "https://95598.cn"
SGCC_HOME_URL = f"{SGCC_BASE}/osgweb/index"

ALL_SGCC_LABELS = {
    "甘肃", "安徽", "北京", "重庆", "贵州", "福建",
    "湖南", "江苏", "河北", "湖北", "江西", "黑龙江", "吉林", "河南", "冀北",
    "内蒙", "陕西", "辽宁", "上海", "四川", "山东", "宁夏", "青海", "山西",
    "浙江", "天津", "新疆", "西藏",
}


def find_system_chrome() -> Optional[str]:
    """Cross-platform lookup for installed Chrome/Chromium/Edge as fallback."""
    for name in ("google-chrome", "chromium", "chromium-browser", "msedge"):
        p = shutil.which(name)
        if p:
            return p
    candidates = [
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def _launch_context(p, profile_dir: Path, headless: bool = True) -> BrowserContext:
    profile_dir.mkdir(parents=True, exist_ok=True)
    kwargs = dict(
        user_data_dir=str(profile_dir),
        headless=headless,
        accept_downloads=True,
        ignore_https_errors=True,
        viewport={"width": 1440, "height": 900},
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        args=["--no-sandbox"],
    )
    try:
        return p.chromium.launch_persistent_context(**kwargs)
    except Exception as exc:
        chrome_path = find_system_chrome()
        if not chrome_path:
            raise
        LOGGER.info("Playwright bundled Chromium unavailable (%s); falling back to %s", exc, chrome_path)
        return p.chromium.launch_persistent_context(executable_path=chrome_path, **kwargs)


class SGCCFetcher:
    def __init__(
        self,
        profile_dir: Path,
        preview_dir: Optional[Path] = None,
        headless: bool = True,
        timeout_ms: int = 30000,
    ):
        self.profile_dir = profile_dir
        self.asset_cache_dir = profile_dir.parent / "sgcc_assets"
        self.preview_dir = preview_dir
        self.headless = headless
        self.timeout_ms = timeout_ms
        self._http = requests.Session()
        self._http.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                "Referer": f"{SGCC_BASE}/osgweb/",
            }
        )

    def _install_route_filter(self, ctx: BrowserContext) -> None:
        self.asset_cache_dir.mkdir(parents=True, exist_ok=True)
        cache_dir = self.asset_cache_dir

        def handle_route(route):
            url = route.request.url
            # Only block broken-cert accessibility script and APM telemetry endpoint;
            # allow pv.sohu.com / qcloud / map.sgcc.com.cn so deviceToken & region init succeed.
            if "govwza.cn" in url or "csc-apm.sgcc.com.cn" in url:
                route.abort()
                return
            path_part = url.split("?")[0]
            if "95598.cn/osgweb/" in url and any(
                path_part.endswith(ext) for ext in (".js", ".css", ".woff", ".woff2", ".ttf")
            ):
                key = hashlib.sha1(url.encode("utf-8")).hexdigest()
                bfile = cache_dir / f"{key}.bin"
                mfile = cache_dir / f"{key}.ct"
                if bfile.exists() and mfile.exists():
                    route.fulfill(status=200, body=bfile.read_bytes(), content_type=mfile.read_text(encoding="utf-8"))
                    return
                try:
                    resp = route.fetch(timeout=90000)
                    body = resp.body()
                    ct = resp.headers.get("content-type", "application/javascript")
                    if resp.status == 200 and len(body) > 100:
                        bfile.write_bytes(body)
                        mfile.write_text(ct, encoding="utf-8")
                    route.fulfill(response=resp, body=body)
                    return
                except Exception as exc:
                    LOGGER.debug("Asset cache fetch error for %s: %s", url[:80], exc)
            route.continue_()

        ctx.route("**/*", handle_route)

    def _wait_loading_done(self, page: Page, max_wait_s: float = 20.0) -> None:
        deadline = time.time() + max_wait_s
        while time.time() < deadline:
            try:
                busy = page.evaluate(
                    """() => {
                        const masks = document.querySelectorAll('.el-loading-mask');
                        for (const m of masks) {
                            const st = window.getComputedStyle(m);
                            if (st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0') {
                                return true;
                            }
                        }
                        return false;
                    }"""
                )
                if not busy:
                    return
            except Exception:
                pass
            time.sleep(0.3)

    def _get_current_region_label(self, page: Page) -> Optional[str]:
        try:
            sw = page.locator("a.current").first
            if sw.count() > 0:
                txt = (sw.inner_text() or "").strip()
                if txt in ALL_SGCC_LABELS:
                    return txt
                for lbl in ALL_SGCC_LABELS:
                    if txt == lbl or txt.startswith(lbl):
                        return lbl
            return page.evaluate(
                """(knownLabels) => {
                    const set = new Set(knownLabels);
                    const els = document.querySelectorAll('a.current, span, a, div, button');
                    for (const el of els) {
                        if (el.children.length > 1) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0 || r.top > 160) continue;
                        const txt = (el.innerText || '').trim();
                        if (set.has(txt)) return txt;
                    }
                    return null;
                }""",
                list(ALL_SGCC_LABELS),
            )
        except Exception:
            return None

    def _boot_to_price_list(self, page: Page) -> None:
        LOGGER.info("SGCC: cold-loading homepage %s ...", SGCC_HOME_URL)
        page.goto(SGCC_HOME_URL, timeout=120000, wait_until="domcontentloaded")
        page.wait_for_selector("text=查电价", timeout=90000)
        page.wait_for_timeout(2000)
        LOGGER.info("SGCC: homepage ready; header region = %s", self._get_current_region_label(page))

        # Click '查看更多>' (with '>', belonging to 查电价 — NOT '查看更多' which opens login!)
        more = page.get_by_text("查看更多>", exact=True).first
        more.click()
        deadline = time.time() + 25
        while time.time() < deadline:
            if "ipElectrovalenceStandard" in page.url or "informationDisclosureDirectory" in page.url:
                break
            time.sleep(0.5)
        self._ensure_price_standard_view(page)

    def _dismiss_alert_modal(self, page: Page) -> bool:
        try:
            box = page.locator(".el-message-box__wrapper").first
            if box.count() > 0 and box.is_visible():
                txt = (box.inner_text() or "").strip().replace("\n", " ")
                LOGGER.info("SGCC: dismissing dialog: %s", txt[:100])
                btn = box.locator(".el-message-box__btns button, .el-message-box__headerbtn").first
                if btn.count() > 0 and btn.is_visible():
                    btn.click(timeout=5000)
                    page.wait_for_timeout(500)
                    return True
        except Exception:
            pass
        return False

    def _ensure_price_standard_view(self, page: Page) -> None:
        """Ensure SPA is showing ipElectrovalenceStandard (clicking sidebar if redirected to directory)."""
        self._dismiss_alert_modal(page)
        if "ipSupportDetailItems" in page.url:
            back = page.get_by_text("返回上一级", exact=False).first
            if back.count() > 0 and back.is_visible():
                back.click()
                page.wait_for_timeout(1500)

        if "/osgweb/index" in page.url and "ipElectrovalenceStandard" not in page.url:
            more = page.get_by_text("查看更多>", exact=True).first
            if more.count() > 0 and more.is_visible():
                more.click()
                deadline = time.time() + 20
                while time.time() < deadline:
                    self._dismiss_alert_modal(page)
                    if "ipElectrovalenceStandard" in page.url or "informationDisclosureDirectory" in page.url:
                        break
                    time.sleep(0.5)

        if "informationDisclosureDirectory" in page.url or "ipElectrovalenceStandard" not in page.url:
            std = page.get_by_text("执行的电价和收费标准", exact=True).first
            deadline = time.time() + 20
            while time.time() < deadline:
                self._dismiss_alert_modal(page)
                if std.count() > 0 and std.is_visible():
                    std.click()
                    break
                time.sleep(0.5)
            # Wait for route switch
            deadline = time.time() + 20
            while time.time() < deadline:
                self._dismiss_alert_modal(page)
                if "ipElectrovalenceStandard" in page.url:
                    break
                time.sleep(0.4)

        self._wait_loading_done(page, max_wait_s=20)
        # Wait briefly for list items to render
        deadline = time.time() + 20
        while time.time() < deadline:
            items = self._extract_list_items(page)
            if items:
                break
            if "暂无数据" in (page.inner_text("body")[:2500] if page else ""):
                break
            time.sleep(0.6)
        page.wait_for_timeout(1000)

    def _switch_region(self, page: Page, target_label: str) -> None:
        cur = self._get_current_region_label(page)
        if cur == target_label:
            LOGGER.info("SGCC region already set to %s", target_label)
            self._ensure_price_standard_view(page)
            return

        before_items = self._extract_list_items(page)
        before_sig = tuple(it["title"] for it in before_items[:5])

        # Open region switcher via a.current
        sw = page.locator("a.current").first
        if sw.count() > 0 and sw.is_visible():
            sw.click()
        else:
            opened = page.evaluate(
                """(knownLabels) => {
                    const set = new Set(knownLabels);
                    for (const el of document.querySelectorAll('a, span, div, button')) {
                        if (el.children.length > 1) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0 || r.top > 160) continue;
                        if (set.has((el.innerText || '').trim())) { el.click(); return true; }
                    }
                    return false;
                }""",
                list(ALL_SGCC_LABELS),
            )
            if not opened:
                raise RuntimeError(f"Could not find top-header region switcher button (target={target_label})")

        page.wait_for_timeout(1000)

        # Click exact visible target_label that is NOT the a.current trigger button
        locs = page.get_by_text(target_label, exact=True)
        cnt = locs.count()
        clicked = False
        for i in range(cnt - 1, -1, -1):
            el = locs.nth(i)
            try:
                if not el.is_visible():
                    continue
                is_header = el.evaluate(
                    "node => !!node.closest('a.current') || (node.getBoundingClientRect().top < 110 && node.getBoundingClientRect().left < 500)"
                )
                if is_header and cnt > 1:
                    continue
                el.click()
                clicked = True
                break
            except Exception:
                continue

        if not clicked:
            # Fallback via JS popup scan
            res_js = page.evaluate(
                """(target) => {
                    const els = document.querySelectorAll('li, a, span, div, dd, button');
                    const cands = [];
                    for (const el of els) {
                        if (el.children.length > 0) continue;
                        if ((el.innerText || '').trim() !== target) continue;
                        if (el.closest('a.current')) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0) continue;
                        const st = window.getComputedStyle(el);
                        if (st.visibility === 'hidden' || st.display === 'none') continue;
                        cands.push({el, top: r.top});
                    }
                    cands.sort((a, b) => b.top - a.top);
                    if (cands.length > 0) { cands[0].el.click(); return true; }
                    return false;
                }""",
                target_label,
            )
            if not res_js:
                raise RuntimeError(f"Could not click region option {target_label!r} in popup")

        # Wait for header region text to change to target_label
        deadline = time.time() + 25
        while time.time() < deadline:
            if self._get_current_region_label(page) == target_label:
                break
            time.sleep(0.4)
        now_lbl = self._get_current_region_label(page)
        if now_lbl != target_label:
            raise RuntimeError(f"Region switch verification failed: expected {target_label}, got {now_lbl}")

        page.wait_for_timeout(1500)
        self._wait_loading_done(page, max_wait_s=20)

        # CRITICAL: switching region on 95598.cn redirects to /osgweb/informationDisclosureDirectory!
        self._ensure_price_standard_view(page)

        # Wait for list content to refresh relative to previous region (anti-cross-province guard)
        refresh_deadline = time.time() + 15
        while time.time() < refresh_deadline:
            self._wait_loading_done(page, max_wait_s=5)
            after_items = self._extract_list_items(page)
            after_sig = tuple(it["title"] for it in after_items[:5])
            if after_items and after_sig != before_sig:
                break
            if not after_items and time.time() + 4 > refresh_deadline:
                break
            time.sleep(0.6)
        page.wait_for_timeout(1000)

    def _extract_list_items(self, page: Page) -> list[dict]:
        """Extract visible announcement rows (title + publish date) from ipElectrovalenceStandard."""
        return page.evaluate(
            """() => {
                const results = [];
                const seen = new Set();
                const dateRe = /(\\d{4}[-/.]\\d{2}[-/.]\\d{2}(?:\\s+\\d{2}:\\d{2}:\\d{2})?)/;
                const nodes = document.querySelectorAll('li, tr, [class*="list"] div, [class*="item"] div, [class*="table"] div, a, p, span');
                for (const el of nodes) {
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0 || r.top < 140 || r.left < 200) continue;
                    if (el.closest('header, footer, nav, [class*="menu"], [class*="sidebar"], [class*="left"], [class*="pagination"]')) continue;
                    const txt = (el.innerText || '').trim().replace(/\\s+/g, ' ');
                    if (txt.length < 6 || txt.length > 130) continue;
                    if (!/(代理购电|代理工商业|代购电)/.test(txt)) continue;
                    if (el.children.length > 6) continue;
                    let isContainer = false;
                    for (const ch of el.children) {
                        const ct = (ch.innerText || '').trim().replace(/\\s+/g, ' ');
                        if (ct.length >= 6 && /(代理购电|代理工商业|代购电)/.test(ct)) {
                            if (!dateRe.test(txt) || dateRe.test(ct)) {
                                isContainer = true;
                                break;
                            }
                        }
                    }
                    if (isContainer) continue;
                    const dm = txt.match(dateRe);
                    let pubTime = dm ? dm[1] : '';
                    let title = dm ? txt.replace(dm[1], '').trim() : txt;
                    if (!pubTime && el.parentElement) {
                        const pt = (el.parentElement.innerText || '').trim().replace(/\\s+/g, ' ');
                        const pdm = pt.match(dateRe);
                        if (pdm) pubTime = pdm[1];
                    }
                    title = title.replace(/^(置顶|最新|热点)\\s*/, '').trim();
                    if (!title || title.length < 6 || seen.has(title)) continue;
                    seen.add(title);
                    results.push({title, publish_time: pubTime, top: r.top});
                }
                results.sort((a, b) => a.top - b.top);
                return results;
            }"""
        )

    def _go_next_page(self, page: Page) -> bool:
        try:
            btn = page.locator("button.btn-next:not([disabled])").first
            if btn.count() > 0 and btn.is_visible():
                btn.click()
                page.wait_for_timeout(1800)
                self._wait_loading_done(page, max_wait_s=15)
                return True
        except Exception:
            pass
        return False

    def _click_list_item(self, page: Page, title: str) -> None:
        ok = page.evaluate(
            """(targetTitle) => {
                const els = document.querySelectorAll('a, span, div, li, p, td');
                let best = null;
                for (const el of els) {
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0 || r.top < 140 || r.left < 200) continue;
                    if (el.closest('header, footer, nav, [class*="menu"], [class*="sidebar"]')) continue;
                    const txt = (el.innerText || '').trim().replace(/\\s+/g, ' ');
                    if (txt === targetTitle || (txt.startsWith(targetTitle) && txt.length <= targetTitle.length + 28)) {
                        if (!best || el.children.length < best.children.length) {
                            best = el;
                        }
                    }
                }
                if (best) { best.click(); return true; }
                return false;
            }""",
            title,
        )
        if not ok:
            page.get_by_text(title, exact=False).first.click(timeout=10000)

        deadline = time.time() + 20
        while time.time() < deadline:
            if "ipSupportDetailItems" in page.url:
                break
            time.sleep(0.4)
        self._wait_loading_done(page, max_wait_s=15)
        # Scroll to top so viewport-relative checks match consistently
        try:
            page.evaluate("() => window.scrollTo(0, 0)")
        except Exception:
            pass
        # Wait for attachment/download button or large content image inside main pane (NOT navbar 'APP下载')
        deadline = time.time() + 25
        while time.time() < deadline:
            ready = page.evaluate(
                """() => {
                    const hasDl = Array.from(document.querySelectorAll('a, button, span, div')).some(el => {
                        if (el.closest('header, nav, footer, [class*="sidebar"], [class*="menu"], [class*="left"]')) return false;
                        const r = el.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0 || r.left < 200) return false;
                        if (el.children.length > 1) return false;
                        const t = (el.innerText || '').trim();
                        return t === '下载' || t === '点击下载' || t === '附件下载';
                    });
                    if (hasDl) return true;
                    const hasBigImg = Array.from(document.querySelectorAll('img')).some(i => {
                        if (i.closest('header, nav, footer, [class*="sidebar"], [class*="menu"]')) return false;
                        const r = i.getBoundingClientRect();
                        return r.width >= 250 && r.height >= 250 && (i.src || '').includes('95598.cn');
                    });
                    return hasBigImg;
                }"""
            )
            if ready:
                break
            time.sleep(0.5)
        page.wait_for_timeout(800)

    def _extract_detail_attachments_and_images(self, page: Page) -> list[dict]:
        return page.evaluate(
            """() => {
                const out = [];
                const dls = Array.from(document.querySelectorAll('a, button, span, div')).filter(el => {
                    if (el.closest('header, nav, footer, [class*="sidebar"], [class*="menu"], [class*="left"]')) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0 || r.left < 200) return false;
                    if (el.children.length > 1) return false;
                    const t = (el.innerText || '').trim();
                    return t === '下载' || t === '点击下载' || t === '附件下载';
                });
                dls.forEach((el, idx) => {
                    let row = el.parentElement;
                    let label = '';
                    for (let i = 0; i < 4 && row; i++) {
                        const rt = (row.innerText || '').trim().replace(/\\s+/g, ' ');
                        if (rt.length > 4 && rt.length < 220 && rt !== '下载' && rt !== '下载 预览' && rt !== '预览 下载') {
                            label = rt.replace(/\\b(下载|预览|点击下载|附件下载)\\b/g, '').replace(/^附件[：:]\\s*/, '').trim();
                            break;
                        }
                        row = row.parentElement;
                    }
                    const href = el.getAttribute('href') || (el.closest('a') ? el.closest('a').getAttribute('href') : '') || '';
                    out.push({kind: 'attachment', idx, label, url: href});
                });

                document.querySelectorAll('a[href*="omg-static"]').forEach(a => {
                    out.push({kind: 'direct_link', idx: -1, label: (a.innerText || '').trim(), url: a.getAttribute('href') || ''});
                });

                document.querySelectorAll('img').forEach(img => {
                    const r = img.getBoundingClientRect();
                    if (r.width < 250 || r.height < 250) return;
                    const src = img.getAttribute('src') || '';
                    if (src && (src.includes('omg-static') || src.includes('95598.cn'))) {
                        out.push({kind: 'inline_image', idx: -1, label: img.alt || 'inline_image', url: src});
                    }
                });
                return out;
            }"""
        )

    def _download_from_detail(
        self, page: Page, ctx: BrowserContext, candidates: list[dict], region: RegionConfig
    ) -> tuple[Optional[bytes], Optional[str], Optional[str], Optional[str], Optional[str]]:
        ranked: list[dict] = []
        for c in candidates:
            ext_hint = infer_ext_from_text(c.get("label") or "") or infer_ext_from_text(c.get("url") or "")
            base_prio = format_priority(ext_hint or (".jpg" if c["kind"] == "inline_image" else ".pdf"))
            if c["kind"] in ("attachment", "direct_link"):
                base_prio += 5
            ranked.append({**c, "ext_hint": ext_hint, "priority": base_prio})
        ranked.sort(key=lambda x: x["priority"], reverse=True)

        last_err = None
        for cand in ranked:
            try:
                url = cand.get("url") or ""
                if url and not url.startswith("javascript:") and not url.startswith("#"):
                    abs_url = urljoin(SGCC_BASE, url)
                    data = self._fetch_bytes(ctx, abs_url)
                    real_ext, reason = sniff_file_type(data)
                    if real_ext in (".xlsx", ".xls", ".pdf", ".png", ".jpg", ".webp"):
                        orig = cand.get("label") or Path(abs_url.split("?")[0]).name
                        return data, real_ext, abs_url, orig, None
                    last_err = f"URL {abs_url} invalid magic ({reason}, {len(data)} bytes)"

                if cand["kind"] == "attachment" and cand["idx"] >= 0:
                    captured_urls: list[str] = []

                    def on_resp(resp):
                        if "omg-static" in resp.url and resp.status == 200:
                            captured_urls.append(resp.url)

                    page.on("response", on_resp)
                    try:
                        dl_url = None
                        dl_bytes = None
                        dl_orig = cand.get("label") or "download"
                        try:
                            with page.expect_download(timeout=20000) as dl_info:
                                self._click_download_button(page, cand["idx"])
                            dl = dl_info.value
                            dl_url = dl.url
                            if dl.suggested_filename and dl.suggested_filename != "download":
                                dl_orig = dl.suggested_filename
                            tmp_path = dl.path()
                            if tmp_path and Path(tmp_path).exists():
                                dl_bytes = Path(tmp_path).read_bytes()
                            elif dl_url:
                                dl_bytes = self._fetch_bytes(ctx, dl_url)
                        except PlaywrightTimeoutError:
                            page.wait_for_timeout(1500)
                            if captured_urls:
                                dl_url = captured_urls[-1]
                                dl_bytes = self._fetch_bytes(ctx, dl_url)
                            elif len(ctx.pages) > 1:
                                pop = ctx.pages[-1]
                                try:
                                    pop.wait_for_load_state("domcontentloaded", timeout=10000)
                                    if "omg-static" in pop.url:
                                        dl_url = pop.url
                                        dl_bytes = self._fetch_bytes(ctx, dl_url)
                                finally:
                                    pop.close()
                        if dl_bytes:
                            real_ext, reason = sniff_file_type(dl_bytes)
                            if real_ext in (".xlsx", ".xls", ".pdf", ".png", ".jpg", ".webp"):
                                return dl_bytes, real_ext, dl_url, dl_orig, None
                            last_err = f"Downloaded bytes invalid ({reason}, {len(dl_bytes)} bytes)"
                        else:
                            last_err = f"Click download idx={cand['idx']} yielded no bytes or omg-static URL"
                    finally:
                        page.remove_listener("response", on_resp)
            except Exception as exc:
                last_err = str(exc)
                LOGGER.warning("SGCC [%02d %s] candidate download err: %s", region.seq, region.name, exc)

        return None, None, None, None, last_err or "No valid SGCC attachment downloaded"

    def _click_download_button(self, page: Page, idx: int) -> None:
        page.evaluate(
            """(targetIdx) => {
                const dls = Array.from(document.querySelectorAll('a, button, span, div')).filter(el => {
                    if (el.closest('header, nav, footer, [class*="sidebar"], [class*="menu"], [class*="left"]')) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0 || r.left < 200) return false;
                    if (el.children.length > 1) return false;
                    const t = (el.innerText || '').trim();
                    return t === '下载' || t === '点击下载' || t === '附件下载';
                });
                if (dls[targetIdx]) {
                    dls[targetIdx].click();
                } else {
                    throw new Error('Download button index not found: ' + targetIdx);
                }
            }""",
            idx,
        )

    def _fetch_bytes(self, ctx: BrowserContext, url: str) -> bytes:
        try:
            resp = ctx.request.get(url, timeout=45000)
            if resp.ok:
                return resp.body()
        except Exception:
            pass
        r = self._http.get(url, timeout=45, verify=False)
        r.raise_for_status()
        return r.content

    def _check_homepage_cards_for_region(
        self, page: Page, ctx: BrowserContext, region: RegionConfig, target_month: str, raw_dir: Path
    ) -> Optional[FetchResult]:
        """Fallback checked at end of run so main list loop is never disturbed."""
        label = region.portal_label or region.name
        try:
            if "/osgweb/index" not in page.url:
                page.goto(SGCC_HOME_URL, timeout=90000, wait_until="domcontentloaded")
                page.wait_for_selector("text=查电价", timeout=60000)
                page.wait_for_timeout(1500)
            cur = self._get_current_region_label(page)
            if cur != label:
                page.locator("a.current").first.click()
                page.wait_for_timeout(800)
                locs = page.get_by_text(label, exact=True)
                for i in range(locs.count() - 1, -1, -1):
                    el = locs.nth(i)
                    if el.is_visible():
                        el.click()
                        break
                deadline = time.time() + 15
                while time.time() < deadline:
                    if self._get_current_region_label(page) == label:
                        break
                    time.sleep(0.4)
                if "/osgweb/index" not in page.url:
                    page.goto(SGCC_HOME_URL, timeout=90000, wait_until="domcontentloaded")
                    page.wait_for_selector("text=查电价", timeout=60000)
                page.wait_for_timeout(2000)

            cards = page.evaluate(
                """() => {
                    const out = [];
                    for (const el of document.querySelectorAll('div, li, a')) {
                        const r = el.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0) continue;
                        const txt = (el.innerText || '').trim().replace(/\\s+/g, ' ');
                        if (txt.length > 6 && txt.length < 110 && /(代理购电|代购电)/.test(txt) && /点击查看|→/.test(txt)) {
                            const href = el.getAttribute('href') || (el.querySelector('a') ? el.querySelector('a').getAttribute('href') : '') || '';
                            out.push({text: txt, href});
                        }
                    }
                    return out;
                }"""
            )
            for card in cards:
                if is_proxy_price_notice(card["text"]) and matches_target_month(card["text"], target_month):
                    href = card.get("href") or ""
                    if href and "omg-static" in href:
                        abs_url = urljoin(SGCC_BASE, href)
                        data = self._fetch_bytes(ctx, abs_url)
                        ext, _ = sniff_file_type(data)
                        if ext in (".xlsx", ".xls", ".pdf", ".png", ".jpg"):
                            saved_name = build_output_filename(region.seq, region.name, target_month, ext)
                            saved_path = raw_dir / saved_name
                            saved_path.write_bytes(data)
                            return FetchResult(
                                seq=region.seq,
                                id=region.id,
                                region_name=region.name,
                                source=region.source,
                                covered_regions=region.covered_regions,
                                target_month=target_month,
                                status="downloaded",
                                entry_path="sgcc_homepage_card",
                                article_title=card["text"],
                                download_url=abs_url,
                                saved_filename=saved_name,
                                saved_path=str(saved_path),
                                file_ext=ext,
                                format_priority_score=format_priority(ext),
                            )
        except Exception as exc:
            LOGGER.warning("Homepage fallback [%s] failed: %s", region.name, exc)
        return None

    def _save_debug_screenshot(self, page: Page, region_id: str) -> None:
        if not self.preview_dir:
            return
        try:
            self.preview_dir.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(self.preview_dir / f"debug_{region_id}.png"), full_page=False)
        except Exception:
            pass

    def _return_to_list(self, page: Page) -> None:
        if "ipSupportDetailItems" in page.url:
            try:
                back = page.get_by_text("返回上一级", exact=False).first
                if back.count() > 0 and back.is_visible():
                    back.click()
                    deadline = time.time() + 12
                    while time.time() < deadline:
                        if "ipElectrovalenceStandard" in page.url:
                            break
                        time.sleep(0.3)
                    self._wait_loading_done(page, max_wait_s=10)
                    page.wait_for_timeout(800)
                    return
            except Exception:
                pass
        if "ipElectrovalenceStandard" not in page.url:
            try:
                self._ensure_price_standard_view(page)
            except Exception as exc:
                LOGGER.warning("Returning to list failed: %s", exc)

    def fetch_all(
        self,
        regions: list[RegionConfig],
        target_month: str,
        raw_dir: Path,
        on_result=None,
    ) -> list[FetchResult]:
        results: list[FetchResult] = []
        if not regions:
            return results

        raw_dir.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as p:
            ctx = _launch_context(p, self.profile_dir, headless=self.headless)
            try:
                self._install_route_filter(ctx)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.set_default_timeout(self.timeout_ms)

                self._boot_to_price_list(page)

                pending_fallback: list[tuple[int, RegionConfig]] = []
                for idx, region in enumerate(regions):
                    res = self._fetch_one(page, ctx, region, target_month, raw_dir)
                    results.append(res)
                    if res.status == "not_published_yet":
                        pending_fallback.append((idx, region))
                    elif on_result:
                        on_result(region, res)
                    self._return_to_list(page)

                # Run homepage card fallback only AFTER all provinces finished main list loop
                for idx, region in pending_fallback:
                    fb = self._check_homepage_cards_for_region(page, ctx, region, target_month, raw_dir)
                    if fb:
                        LOGGER.info("SGCC [%02d %s] recovered via homepage card: %s", region.seq, region.name, fb.saved_filename)
                        results[idx] = fb
                    if on_result:
                        on_result(region, results[idx])
            finally:
                ctx.close()
        return results

    def _fetch_one(
        self, page: Page, ctx: BrowserContext, region: RegionConfig, target_month: str, raw_dir: Path
    ) -> FetchResult:
        res = FetchResult(
            seq=region.seq,
            id=region.id,
            region_name=region.name,
            source=region.source,
            covered_regions=region.covered_regions,
            target_month=target_month,
            status="failed",
            entry_path="sgcc_list",
        )
        label = region.portal_label or region.name
        if not label:
            res.error = "Missing portal_label"
            return res

        try:
            self._ensure_price_standard_view(page)
            self._switch_region(page, label)
            LOGGER.info("SGCC [%02d %s] switched to '%s' (url=%s)", region.seq, region.name, label, page.url)

            all_items: list[dict] = []
            matched: list[dict] = []
            for pg_no in (1, 2):
                items = self._extract_list_items(page)
                all_items.extend(items)
                proxy_items = [it for it in items if is_proxy_price_notice(it["title"])]
                if pg_no == 1 and proxy_items:
                    res.latest_available_title = proxy_items[0]["title"]
                    res.latest_available_time = proxy_items[0]["publish_time"]
                cur_matched = [it for it in proxy_items if matches_target_month(it["title"], target_month)]
                if cur_matched:
                    matched = cur_matched
                    break
                if pg_no == 1 and not self._go_next_page(page):
                    break

            if not matched:
                res.status = "not_published_yet"
                res.notes.append(
                    f"No matching {target_month} proxy price item in list ({len(all_items)} scanned; "
                    f"latest: {res.latest_available_title} [{res.latest_available_time}])"
                )
                return res

            if len(matched) > 1:
                res.notes.append(f"Found {len(matched)} matching items: {[m['title'] for m in matched]}")

            chosen = matched[0]
            res.article_title = chosen["title"]
            res.publish_time = chosen["publish_time"]

            self._click_list_item(page, chosen["title"])
            res.article_url = page.url

            candidates = self._extract_detail_attachments_and_images(page)
            res.candidates_found = candidates
            if not candidates:
                self._save_debug_screenshot(page, region.id)
                res.error = f"Detail page {res.article_url} has no downloadable attachments or images"
                return res

            data, real_ext, dl_url, orig_name, err = self._download_from_detail(page, ctx, candidates, region)
            if not data or not real_ext:
                self._save_debug_screenshot(page, region.id)
                res.error = err or "Failed to download attachment"
                return res

            saved_name = build_output_filename(region.seq, region.name, target_month, real_ext)
            saved_path = raw_dir / saved_name
            saved_path.write_bytes(data)

            res.status = "downloaded"
            res.download_url = dl_url
            res.original_filename = orig_name
            res.saved_filename = saved_name
            res.saved_path = str(saved_path)
            res.file_ext = real_ext
            res.format_priority_score = format_priority(real_ext)
            LOGGER.info("SGCC [%02d %s] saved %s (%d bytes)", region.seq, region.name, saved_name, len(data))
            return res

        except Exception as exc:
            self._save_debug_screenshot(page, region.id)
            res.status = "failed"
            res.error = str(exc)
            LOGGER.warning("SGCC [%02d %s] error: %s", region.seq, region.name, exc)
            return res
