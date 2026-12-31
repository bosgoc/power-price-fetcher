#!/usr/bin/env python3
"""CLI entrypoint for fetching, validating, and packaging proxy purchase electricity price files."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from pathlib import Path

from src.csg_fetcher import CSGFetcher
from src.mengxi_fetcher import MengxiFetcher
from src.models import FetchResult, RegionConfig, load_regions, parse_target_month
from src.packager import create_zip_bundle, load_existing_results, write_reports
from src.sgcc_fetcher import SGCCFetcher
from src.validator import validate_result

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config" / "regions.json"
OUTPUT_ROOT = BASE_DIR / "output"
PROFILE_DIR = BASE_DIR / ".cache" / "sgcc_profile"


def default_target_month() -> str:
    now = datetime.now()
    if now.month == 12:
        return f"{now.year + 1}-01"
    return f"{now.year}-{now.month + 1:02d}"


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def filter_regions(
    all_regions: list[RegionConfig],
    sources_arg: str,
    regions_arg: str | None,
) -> list[RegionConfig]:
    if sources_arg == "all":
        selected = list(all_regions)
    else:
        allowed = {s.strip().lower() for s in sources_arg.split(",") if s.strip()}
        selected = [r for r in all_regions if r.source in allowed]

    if regions_arg:
        tokens = {t.strip() for t in regions_arg.split(",") if t.strip()}
        selected = [
            r
            for r in selected
            if r.name in tokens
            or r.id in tokens
            or (r.portal_label and r.portal_label in tokens)
            or any(t in r.name for t in tokens)
        ]
    return selected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch, validate, and package China provincial proxy purchase electricity price raw files."
    )
    parser.add_argument(
        "--month",
        default=default_target_month(),
        help="Target effective month in YYYY-MM format (default: next month).",
    )
    parser.add_argument(
        "--sources",
        default="all",
        help="Comma-separated sources to fetch: all | sgcc | csg | mengxi (default: all).",
    )
    parser.add_argument(
        "--regions",
        default=None,
        help="Optional comma-separated region names/ids/labels to run (e.g. 北京市,上海市,guangdong).",
    )
    parser.add_argument(
        "--retry-missing",
        action="store_true",
        help="Reload previous manifest.json and only re-fetch regions not downloaded+passed.",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Skip fetching; re-validate files listed in manifest.json and regenerate reports.",
    )
    parser.add_argument(
        "--zip",
        action="store_true",
        help="Create 代理购电价格_<month>.zip bundle containing raw/ and reports (excludes _previews/).",
    )
    parser.add_argument(
        "--headful",
        action="store_true",
        help="Run Playwright browser with visible window for debugging SGCC.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    args = parser.parse_args(argv)
    setup_logging(args.verbose)

    # Validate month format
    parse_target_month(args.month)
    target_month = args.month.strip()

    all_regions = load_regions(CONFIG_PATH)
    region_by_id = {r.id: r for r in all_regions}

    month_dir = OUTPUT_ROOT / target_month
    raw_dir = month_dir / "raw"
    preview_dir = month_dir / "_previews"
    manifest_path = month_dir / "manifest.json"

    existing = load_existing_results(manifest_path)

    if args.validate_only:
        if not existing:
            logging.error("No existing manifest.json found at %s", manifest_path)
            return 1
        results_map = existing
        target_ids = list(results_map.keys())
        logging.info("Re-validating %d entries from %s", len(target_ids), manifest_path)
        for rid in target_ids:
            res = results_map[rid]
            region = region_by_id.get(rid)
            if region:
                res.validation = validate_result(res, region, preview_dir)
    else:
        selected = filter_regions(all_regions, args.sources, args.regions)
        if not selected:
            logging.error("No regions matched --sources=%s --regions=%s", args.sources, args.regions)
            return 1

        results_map: dict[str, FetchResult] = dict(existing)

        if args.retry_missing:
            todo = []
            for r in selected:
                prev = results_map.get(r.id)
                if prev and prev.status == "downloaded" and prev.validation.status in ("passed", "passed_pending_visual"):
                    logging.info("Skipping already verified [%02d %s]", r.seq, r.name)
                    continue
                todo.append(r)
            selected = todo
            logging.info("--retry-missing: %d regions queued for fetch", len(selected))

        csg_regions = [r for r in selected if r.source == "csg"]
        mengxi_regions = [r for r in selected if r.source == "mengxi"]
        sgcc_regions = [r for r in selected if r.source == "sgcc"]

        if csg_regions:
            logging.info("=== Fetching %d CSG regions via HTTP API ===", len(csg_regions))
            csg_fetcher = CSGFetcher()
            for r in csg_regions:
                res = csg_fetcher.fetch_region(r, target_month, raw_dir)
                res.validation = validate_result(res, r, preview_dir)
                results_map[r.id] = res

        if mengxi_regions:
            logging.info("=== Fetching %d Mengxi regions via Wuhai DRC portal ===", len(mengxi_regions))
            mx_fetcher = MengxiFetcher()
            for r in mengxi_regions:
                res = mx_fetcher.fetch_region(r, target_month, raw_dir)
                res.validation = validate_result(res, r, preview_dir)
                results_map[r.id] = res

        if sgcc_regions:
            logging.info("=== Fetching %d SGCC regions via Playwright SPA ===", len(sgcc_regions))
            sgcc_fetcher = SGCCFetcher(
                profile_dir=PROFILE_DIR,
                preview_dir=preview_dir,
                headless=not args.headful,
            )

            def _on_sgcc_result(region: RegionConfig, res: FetchResult) -> None:
                res.validation = validate_result(res, region, preview_dir)
                results_map[region.id] = res
                write_reports(month_dir, target_month, list(results_map.values()))

            sgcc_results = sgcc_fetcher.fetch_all(sgcc_regions, target_month, raw_dir, on_result=_on_sgcc_result)
            for r, res in zip(sgcc_regions, sgcc_results):
                if r.id not in results_map:
                    res.validation = validate_result(res, r, preview_dir)
                    results_map[r.id] = res

    final_results = list(results_map.values())
    m_path, c_path, md_path = write_reports(month_dir, target_month, final_results)
    logging.info("Reports written:\n  - %s\n  - %s\n  - %s", m_path, c_path, md_path)

    if args.zip:
        zip_path = create_zip_bundle(month_dir, target_month)
        logging.info("Zip bundle created: %s (%d bytes)", zip_path, zip_path.stat().st_size)

    # Print concise summary to stdout
    dl_ok = sum(1 for r in final_results if r.status == "downloaded")
    val_pass = sum(1 for r in final_results if r.validation.status == "passed")
    val_vis = sum(1 for r in final_results if r.validation.status == "passed_pending_visual")
    val_fail = sum(1 for r in final_results if r.validation.status == "failed")
    not_pub = sum(1 for r in final_results if r.status == "not_published_yet")
    fetch_fail = sum(1 for r in final_results if r.status == "failed")
    print(
        f"\nSUMMARY ({target_month}): total={len(final_results)} downloaded={dl_ok} "
        f"[passed={val_pass}, pending_visual={val_vis}, val_failed={val_fail}] "
        f"not_published_yet={not_pub} fetch_failed={fetch_fail}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
