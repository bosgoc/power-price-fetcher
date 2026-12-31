# China Proxy Purchase Electricity Price Fetcher

Automatically fetches official monthly proxy purchase electricity price (`代理购电价格`) announcements across China's provinces and municipalities, runs basic accuracy checks, and packages all raw files into a `.zip` archive—eliminating manual portal-by-portal collection.

[简体中文](README.md) | **English**

## What It Collects

Covers **34 independent grid publishing sources** (mapping to **39 provinces, municipalities, and pricing zones**), keeping one official raw announcement file (PDF, Excel, or official image) per source:

- **State Grid / SGCC (27)**: Beijing, Tianjin, Hebei, Jibei (Northern Hebei), Shanxi, Shandong, Shanghai, Jiangsu, Zhejiang, Anhui, Fujian, Hubei, Hunan, Henan, Jiangxi, Sichuan, Chongqing, Liaoning, Jilin, Heilongjiang, Inner Mongolia (East), Shaanxi, Gansu, Qinghai, Ningxia, Xinjiang, Tibet (Xizang)
- **China Southern Power Grid / CSG (6)**: Guangdong, Guangxi, Yunnan, Guizhou, Hainan, Shenzhen
- **Inner Mongolia Power / Mengxi (1)**: Inner Mongolia (West)

Each run saves outputs under `output/YYYY-MM/`:

- `raw/`: uniformly named official raw files by region
- `report.csv` / `report.md`: monthly fetch status, publish dates, and check summary (`report.csv` opens directly in Excel)
- `manifest.json`: complete collection manifest and verification metadata
- `代理购电价格_YYYY-MM.zip`: ready-to-share archive containing `raw/` and the summary reports

## Usage

Supports Windows, macOS, and Linux (Python 3.10+ required).

### 1. Install Dependencies

```bash
cd power-price-fetcher
pip install -r requirements.txt
playwright install chromium
```

> If Playwright's bundled browser is not installed, the tool automatically falls back to a local Chrome or Edge installation.

### 2. Common Commands

```bash
# Fetch all regions for a target month, validate, and build the zip archive
python fetch_prices.py --month 2027-01 --zip

# Retry only unpublished or failed regions (skips regions already fetched)
python fetch_prices.py --month 2027-01 --retry-missing --zip

# Fetch specific regions or channels (sgcc / csg / mengxi)
python fetch_prices.py --month 2027-01 --regions 北京市,上海市,广东省
python fetch_prices.py --month 2027-01 --sources csg,mengxi

# Re-validate already downloaded files and rebuild reports/zip
python fetch_prices.py --month 2027-01 --validate-only --zip
```

## Branch Convention & Privacy Policy

- **Branch separation**:
  - `master`: stores only tool source code, config, and documentation (runtime caches and output data are ignored).
  - `data-YYYY-MM` (e.g., `data-2027-01`): **each data branch stores only that single month's archive** (`.zip`, `manifest.json`, `report.csv`, `report.md`), with no source code and no files from other months.
- **Strictly no private or sensitive information**:
  - This is a public repository collecting solely publicly published utility and government tariff announcements; no login is required.
  - Never commit personal accounts, passwords, cookies, tokens, API keys, real names, phone numbers, internal network addresses, local absolute paths, browser cache directories (`.cache/`), or non-public files to any branch.
  - Output manifests record relative paths only (no host usernames or absolute directories); confirm your Git email is a public or GitHub noreply address before committing.

## Regional Notes

- **Guizhou**: State Grid's portal erroneously displays Chongqing data under its Guizhou entry; this tool fetches Guizhou exclusively from China Southern Power Grid.
- **Guangdong**: Published as a single multi-page file covering Pearl River Delta 6 cities (merged former 5 cities + urban Jiangmen), Huizhou, East & West Wings (including Enping, Taishan, and Kaiping), and Northern Guangdong.
- **Shenzhen**: Published as a single multi-page file covering both Shenzhen and the Shenshan Special Cooperation Zone.
- **Shaanxi**: Fetched from State Grid; unified monthly notices cover both Shaanxi (excl. Yulin) and Yulin.
- **Inner Mongolia (East)**: Fetched from State Grid's Inner Mongolia region.
- **Inner Mongolia (West) / Mengxi**: Fetched from official local DRC / government portal reposts; when published as sequential images, they are losslessly combined into a single multi-page PDF.

## Troubleshooting

1. **Slow initial State Grid run**: The portal's frontend bundle is large, so the first load takes longer; subsequent runs reuse local cache and are noticeably faster. Add `--headful` to watch the browser live if needed.
2. **Regions showing `not_published_yet` near month-end**: Provincial publish times vary (typically between the 25th and the 1st of the next month). Re-run `--retry-missing --zip` later to fill in missing regions without re-downloading completed ones.
3. **Files flagged `passed_pending_visual`**: The official release is an image or scanned PDF without extractable text for automated date/region checks. Preview images are rendered to `output/YYYY-MM/_previews/` for quick manual review (excluded from `.zip`).
