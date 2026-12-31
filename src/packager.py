"""Reporting (manifest.json, report.csv, report.md) and zip packaging."""

from __future__ import annotations

import csv
import json
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .models import FetchResult


def _summary_stats(results: list[FetchResult]) -> dict:
    status_counts = Counter(r.status for r in results)
    val_counts = Counter(r.validation.status for r in results if r.status == "downloaded")
    fmt_counts = Counter(
        (r.validation.pdf_type if r.file_ext == ".pdf" and r.validation.pdf_type else (r.file_ext or "unknown"))
        for r in results
        if r.status == "downloaded"
    )
    covered = []
    for r in results:
        for cr in r.covered_regions:
            covered.append((cr, r.region_name, r.status))
    return {
        "total_sources": len(results),
        "downloaded": status_counts.get("downloaded", 0),
        "not_published_yet": status_counts.get("not_published_yet", 0),
        "failed": status_counts.get("failed", 0),
        "validation_counts": dict(val_counts),
        "format_counts": dict(fmt_counts),
        "total_covered_regions": len(covered),
        "covered_downloaded": sum(1 for _, _, s in covered if s == "downloaded"),
    }


def _to_relative_posix(path_str: str | None, month_dir: Path) -> str | None:
    if not path_str:
        return path_str
    p = Path(path_str)
    if not p.is_absolute():
        return p.as_posix()
    try:
        return p.resolve().relative_to(month_dir.resolve()).as_posix()
    except ValueError:
        return p.name


def write_reports(month_dir: Path, target_month: str, results: list[FetchResult]) -> tuple[Path, Path, Path]:
    month_dir.mkdir(parents=True, exist_ok=True)
    results_sorted = sorted(results, key=lambda r: r.seq)
    stats = _summary_stats(results_sorted)

    # 1. manifest.json (use portable relative paths so host usernames/dirs are never leaked)
    sanitized_results: list[dict] = []
    for r in results_sorted:
        d = r.to_dict()
        d["saved_path"] = _to_relative_posix(d.get("saved_path"), month_dir)
        val = d.get("validation")
        if isinstance(val, dict) and val.get("preview_paths"):
            val["preview_paths"] = [_to_relative_posix(p, month_dir) for p in val["preview_paths"]]
        sanitized_results.append(d)

    manifest = {
        "target_month": target_month,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "summary": stats,
        "results": sanitized_results,
    }
    manifest_path = month_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # 2. report.csv (utf-8-sig for Windows Excel compatibility)
    csv_path = month_dir / "report.csv"
    fieldnames = [
        "seq",
        "id",
        "region_name",
        "source",
        "covered_regions",
        "status",
        "validation_status",
        "file_ext",
        "pdf_type",
        "page_count",
        "size_bytes",
        "saved_filename",
        "article_title",
        "publish_time",
        "entry_path",
        "topic_ok",
        "month_ok",
        "region_ok",
        "matched_region_keyword",
        "sha256",
        "download_url",
        "article_url",
        "latest_available_title",
        "latest_available_time",
        "issues",
        "notes",
        "error",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in results_sorted:
            writer.writerow(
                {
                    "seq": f"{r.seq:02d}",
                    "id": r.id,
                    "region_name": r.region_name,
                    "source": r.source,
                    "covered_regions": " / ".join(r.covered_regions),
                    "status": r.status,
                    "validation_status": r.validation.status,
                    "file_ext": r.file_ext or "",
                    "pdf_type": r.validation.pdf_type or "",
                    "page_count": r.validation.page_count if r.validation.page_count is not None else "",
                    "size_bytes": r.validation.size_bytes or "",
                    "saved_filename": r.saved_filename or "",
                    "article_title": r.article_title or "",
                    "publish_time": r.publish_time or "",
                    "entry_path": r.entry_path or "",
                    "topic_ok": r.validation.topic_ok if r.validation.topic_ok is not None else "",
                    "month_ok": r.validation.month_ok if r.validation.month_ok is not None else "",
                    "region_ok": r.validation.region_ok if r.validation.region_ok is not None else "",
                    "matched_region_keyword": r.validation.matched_region_keyword or "",
                    "sha256": r.validation.sha256 or "",
                    "download_url": r.download_url or "",
                    "article_url": r.article_url or "",
                    "latest_available_title": r.latest_available_title or "",
                    "latest_available_time": r.latest_available_time or "",
                    "issues": "; ".join(r.validation.issues),
                    "notes": "; ".join(r.notes),
                    "error": r.error or "",
                }
            )

    # 3. report.md
    md_lines = [
        f"# 代理购电价格原始文件获取报告（{target_month}）",
        "",
        f"- **生成时间 (UTC)**：{manifest['generated_at']}",
        f"- **独立发布源总数**：{stats['total_sources']}（国网 27 + 南网 6 + 蒙西 1）",
        f"- **覆盖参考地区数**：{stats['total_covered_regions']}（已获取覆盖：{stats['covered_downloaded']}）",
        f"- **已下载**：{stats['downloaded']} | **暂未发布**：{stats['not_published_yet']} | **失败**：{stats['failed']}",
        f"- **校验分布**：{json.dumps(stats['validation_counts'], ensure_ascii=False)}",
        f"- **格式分布**：{json.dumps(stats['format_counts'], ensure_ascii=False)}",
        "",
        "## 全量明细",
        "",
        "| 序号 | 发布源地区 | 渠道 | 覆盖参考地区 | 状态 | 校验 | 格式 | 文件名 | 发布日期 | 公告标题 / 备注 |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for r in results_sorted:
        fmt = r.validation.pdf_type if (r.file_ext == ".pdf" and r.validation.pdf_type) else (r.file_ext or "-")
        title_note = r.article_title or ""
        if r.status == "not_published_yet":
            title_note = f"未发布（最新：{r.latest_available_title or '无'} [{r.latest_available_time or '-'}]）"
        elif r.status == "failed":
            title_note = f"失败：{r.error or ''}"
        if r.validation.issues:
            title_note += f" ⚠️ {'; '.join(r.validation.issues)}"
        md_lines.append(
            f"| {r.seq:02d} | {r.region_name} | {r.source} | {'、'.join(r.covered_regions)} | "
            f"{r.status} | {r.validation.status} | {fmt} | {r.saved_filename or '-'} | "
            f"{r.publish_time or '-'} | {title_note.replace('|', '/')} |"
        )

    md_lines.append("")
    md_path = month_dir / "report.md"
    md_path.write_text("\n".join(md_lines), encoding="utf-8")
    return manifest_path, csv_path, md_path


def create_zip_bundle(month_dir: Path, target_month: str) -> Path:
    zip_path = month_dir / f"代理购电价格_{target_month}.zip"
    raw_dir = month_dir / "raw"
    include_files: list[tuple[Path, str]] = []
    if raw_dir.exists():
        for p in sorted(raw_dir.iterdir()):
            if p.is_file():
                include_files.append((p, f"raw/{p.name}"))
    for fname in ("manifest.json", "report.csv", "report.md"):
        p = month_dir / fname
        if p.exists():
            include_files.append((p, fname))

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for src, arcname in include_files:
            zf.write(src, arcname=arcname)
    return zip_path


def load_existing_results(manifest_path: Path) -> dict[str, FetchResult]:
    """Reload previous FetchResult objects keyed by region id for --retry-missing / --validate-only."""
    if not manifest_path.exists():
        return {}
    from .models import ValidationResult

    month_dir = manifest_path.resolve().parent
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    out: dict[str, FetchResult] = {}
    for item in data.get("results") or []:
        saved_path = item.get("saved_path")
        if saved_path and not Path(saved_path).is_absolute():
            item["saved_path"] = str((month_dir / Path(saved_path)).resolve())
        val_dict = item.pop("validation", None) or {}
        if val_dict.get("preview_paths"):
            val_dict["preview_paths"] = [
                str((month_dir / Path(p)).resolve()) if p and not Path(p).is_absolute() else p
                for p in val_dict["preview_paths"]
            ]
        vr = ValidationResult(**val_dict)
        fr = FetchResult(**item, validation=vr)
        out[fr.id] = fr
    return out
