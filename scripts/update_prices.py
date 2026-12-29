#!/usr/bin/env python3
"""Pipeline harian untuk memperbarui data/prices.json.

Dirancang agar 100% kompatibel dengan frontend statis di index.html & app.js:
- Mengambil harga harian 8 komoditas utama untuk Nasional & 5 provinsi di Jawa.
- Menyediakan adapter modular untuk endpoint JSON (mis. Panel Harga Bapanas)
  dan HTML (mis. PIHPS BI) dengan fallback aman ke harga sebelumnya.
- Menggunakan Google GenAI SDK (`google-genai`) dengan structured output untuk:
  1. Sanity check / deteksi anomali harga hasil scraping.
  2. Pembuatan ringkasan harian `ai_daily_insight` (1–2 kalimat bahasa Indonesia).
- Mengelola array `history` (maksimal `MAX_HISTORY_DAYS`), menghitung ulang
  `change_pct`, `status`, `lowest_region`, `highest_region`, dan `last_updated` (WIB).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

import requests

# -------------------- KONFIGURASI --------------------
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_PATH = REPO_ROOT / "data" / "prices.json"
WIB = timezone(timedelta(hours=7))

REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT") or "15")
MAX_HISTORY_DAYS = max(7, min(30, int(os.getenv("MAX_HISTORY_DAYS") or "30")))
ANOMALY_PCT_THRESHOLD = float(os.getenv("ANOMALY_PCT_THRESHOLD") or "35.0")
STABIL_PCT_THRESHOLD = 0.1  # perubahan < 0.1% dianggap stabil

AI_API_KEY = (os.getenv("AI_API_KEY") or os.getenv("GEMINI_API_KEY") or "").strip()
AI_MODEL = (os.getenv("AI_MODEL") or "gemini-3.5-flash-lite").strip()

# Mode sumber data: "auto" (Bapanas/HTML lalu AI Google Search), "bapanas", "html", "ai_search", "mock"
DATA_SOURCE_MODE = (os.getenv("DATA_SOURCE_MODE") or "auto").strip().lower()
BAPANAS_API_URL = (
    os.getenv("BAPANAS_API_URL")
    or "https://api-panelhargav2.badanpangan.go.id/api/front/harga-pangan-informasi"
).strip()
HTML_SOURCE_URL = (os.getenv("HTML_SOURCE_URL") or "").strip()

USER_AGENT = (
    "Mozilla/5.0 (compatible; MonitorKomoditasBot/1.0; "
    "+https://github.com/mrplague1244/monitor-komoditas-z)"
)

# 16 komoditas utama yang wajib cocok dengan data/prices.json & app.js
# bapanas_id mengacu pada ID resmi API Panel Harga Bapanas v2 (level_harga_id=3 / konsumen)
COMMODITIES: list[dict[str, Any]] = [
    {
        "id": "beras-medium",
        "name": "Beras Medium",
        "unit": "kg",
        "bapanas_id": 28,
        "aliases": ["beras medium"],
    },
    {
        "id": "beras-premium",
        "name": "Beras Premium",
        "unit": "kg",
        "bapanas_id": 27,
        "aliases": ["beras premium"],
    },
    {
        "id": "cabai-rawit-merah",
        "name": "Cabai Rawit Merah",
        "unit": "kg",
        "bapanas_id": 33,
        "aliases": ["cabai rawit merah", "cabe rawit merah"],
    },
    {
        "id": "cabai-merah-keriting",
        "name": "Cabai Merah Keriting",
        "unit": "kg",
        "bapanas_id": 32,
        "aliases": ["cabai merah keriting", "cabe merah keriting"],
    },
    {
        "id": "cabai-merah-besar",
        "name": "Cabai Merah Besar",
        "unit": "kg",
        "bapanas_id": 126,
        "aliases": ["cabai merah besar", "cabe merah besar"],
    },
    {
        "id": "bawang-merah",
        "name": "Bawang Merah",
        "unit": "kg",
        "bapanas_id": 30,
        "aliases": ["bawang merah"],
    },
    {
        "id": "bawang-putih-bonggol",
        "name": "Bawang Putih Bonggol",
        "unit": "kg",
        "bapanas_id": 31,
        "aliases": ["bawang putih bonggol", "bawang putih"],
    },
    {
        "id": "telur-ayam-ras",
        "name": "Telur Ayam Ras",
        "unit": "kg",
        "bapanas_id": 36,
        "aliases": ["telur ayam ras"],
    },
    {
        "id": "daging-ayam-ras",
        "name": "Daging Ayam Ras",
        "unit": "kg",
        "bapanas_id": 35,
        "aliases": ["daging ayam ras"],
    },
    {
        "id": "daging-sapi-murni",
        "name": "Daging Sapi Murni",
        "unit": "kg",
        "bapanas_id": 34,
        "aliases": ["daging sapi murni", "daging sapi"],
    },
    {
        "id": "minyak-goreng",
        "name": "Minyak Goreng Curah",
        "unit": "liter",
        "bapanas_id": 101,
        "aliases": ["minyak goreng curah"],
    },
    {
        "id": "minyak-goreng-kemasan",
        "name": "Minyak Goreng Kemasan",
        "unit": "liter",
        "bapanas_id": 38,
        "aliases": ["minyak goreng kemasan", "minyak goreng kemasan sederhana"],
    },
    {
        "id": "minyakita",
        "name": "Minyakita",
        "unit": "liter",
        "bapanas_id": 127,
        "aliases": ["minyakita"],
    },
    {
        "id": "gula-pasir",
        "name": "Gula Pasir",
        "unit": "kg",
        "bapanas_id": 37,  # Gula Konsumsi
        "aliases": ["gula konsumsi", "gula pasir"],
    },
    {
        "id": "tepung-terigu-curah",
        "name": "Tepung Terigu Curah",
        "unit": "kg",
        "bapanas_id": 40,
        "aliases": ["tepung terigu (curah)", "tepung terigu curah"],
    },
    {
        "id": "ikan-kembung",
        "name": "Ikan Kembung",
        "unit": "kg",
        "bapanas_id": 104,
        "aliases": ["ikan kembung"],
    },
]

# 5 provinsi di Jawa (kode province_id sesuai /api/provinces Bapanas v2)
REGIONS: dict[str, dict[str, Any]] = {
    "dki-jakarta": {"name": "DKI Jakarta", "bapanas_province_id": 11},
    "jawa-barat": {"name": "Jawa Barat", "bapanas_province_id": 12},
    "jawa-tengah": {"name": "Jawa Tengah", "bapanas_province_id": 13},
    "di-yogyakarta": {"name": "DI Yogyakarta", "bapanas_province_id": 14},
    "jawa-timur": {"name": "Jawa Timur", "bapanas_province_id": 15},
}

COMMODITY_BY_ID = {c["id"]: c for c in COMMODITIES}
COMMODITY_ID_BY_BAPANAS_ID = {c["bapanas_id"]: c["id"] for c in COMMODITIES}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("update_prices")


# -------------------- UTILITAS --------------------
def load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Tulis JSON secara atomik agar file tidak korup saat proses terhenti."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".prices-", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            json.dump(payload, tmp_file, indent=2, ensure_ascii=False)
            tmp_file.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip().lower())


def match_commodity_id(raw_name: str) -> str | None:
    """Cocokkan nama komoditas dari portal resmi ke ID internal."""
    text = normalize_text(raw_name)
    # Cek exact match dulu agar "beras medium" tidak tertukar dengan lainnya
    for item in COMMODITIES:
        if any(text == alias for alias in item["aliases"]):
            return item["id"]
    for item in COMMODITIES:
        if any(alias in text for alias in item["aliases"]):
            return item["id"]
    return None


def parse_rupiah(raw: Any) -> int | None:
    """Konversi nilai harga (int/float/string format Indonesia) menjadi int rupiah."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = int(round(raw))
        return val if val > 0 else None

    s = str(raw).strip()
    if not s or s in {"-", "N/A", "null"}:
        return None

    # Bersihkan prefix/suffix mata uang
    s = re.sub(r"[^\d.,]", "", s)
    if not s:
        return None

    # Tangani format "58.000", "58.000,00", "58,000.00", atau "58000"
    if "." in s and "," in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "." in s:
        parts = s.split(".")
        if len(parts[-1]) == 3:
            s = "".join(parts)
    elif "," in s:
        parts = s.split(",")
        if len(parts[-1]) == 3:
            s = "".join(parts)
        else:
            s = s.replace(",", ".")

    try:
        val = int(round(float(s)))
        return val if val > 0 else None
    except ValueError:
        return None


def build_previous_price_map(
    existing_data: dict[str, Any],
) -> tuple[dict[str, int], dict[str, dict[str, int]]]:
    """Ekstrak peta harga sebelumnya dari data/prices.json."""
    prev_national: dict[str, int] = {}
    for item in existing_data.get("national_summary", []):
        price = parse_rupiah(item.get("price"))
        if item.get("id") and price:
            prev_national[item["id"]] = price

    prev_regions: dict[str, dict[str, int]] = {}
    for slug, region_obj in existing_data.get("regions", {}).items():
        region_map: dict[str, int] = {}
        for item in region_obj.get("commodities", []):
            price = parse_rupiah(item.get("price"))
            if item.get("id") and price:
                region_map[item["id"]] = price
        prev_regions[slug] = region_map

    return prev_national, prev_regions


# -------------------- PENGAMBILAN DATA (MODULAR) --------------------
def create_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
            "Accept-Language": "id-ID,id;q=0.9,en;q=0.8",
        }
    )
    return session


def extract_bapanas_rows_with_prev(payload: Any) -> tuple[dict[str, int], dict[str, int]]:
    """Ekstrak ({commodity_id: today}, {commodity_id: yesterday}) dari API Bapanas v2."""
    rows: list[Any] = []
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            rows = data
        elif isinstance(data, dict):
            # Beberapa endpoint membungkus daftar di dalam data.data / data.items
            for key in ("data", "items", "list", "komoditas"):
                if isinstance(data.get(key), list):
                    rows = data[key]
                    break
    elif isinstance(payload, list):
        rows = payload

    has_bapanas_ids = any(
        isinstance(row, dict)
        and isinstance(row.get("id"), int)
        and row.get("id") in COMMODITY_ID_BY_BAPANAS_ID
        for row in rows
    )

    today_map: dict[str, int] = {}
    prev_map: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue

        # Jika payload memakai bapanas_id resmi, cocokkan ketat berdasarkan ID
        # agar varian lain (mis. Minyak Goreng Kemasan vs Curah) tidak tertukar.
        raw_id = row.get("id")
        if has_bapanas_ids:
            cid = COMMODITY_ID_BY_BAPANAS_ID.get(raw_id) if isinstance(raw_id, int) else None
        else:
            raw_name = (
                row.get("name")
                or row.get("komoditas")
                or row.get("commodity_name")
                or row.get("nama_komoditas")
                or ""
            )
            cid = match_commodity_id(str(raw_name))

        if not cid or cid in today_map:
            continue

        raw_price = (
            row.get("today")
            or row.get("harga")
            or row.get("price")
            or row.get("harga_raw")
            or row.get("rata_rata")
        )
        price = parse_rupiah(raw_price)
        if price:
            today_map[cid] = price
            yday_price = parse_rupiah(row.get("yesterday"))
            if yday_price:
                prev_map[cid] = yday_price

    return today_map, prev_map


def extract_bapanas_rows(payload: Any) -> dict[str, int]:
    """Ekstrak {commodity_id: price} dari payload JSON gaya Panel Harga Bapanas."""
    today_map, _ = extract_bapanas_rows_with_prev(payload)
    return today_map


def fetch_from_bapanas_json(
    session: requests.Session,
    province_id: int | None = None,
    url: str = BAPANAS_API_URL,
) -> tuple[dict[str, int], dict[str, int]]:
    """Ambil data harga tingkat konsumen (hari ini & kemarin) dari API Bapanas v2.

    Parameter `province_id=None` untuk skala Nasional, atau ID provinsi untuk daerah.
    """
    if not url:
        return {}, {}

    params: dict[str, Any] = {
        "province_id": province_id if province_id is not None else "",
        "city_id": "",
        "level_harga_id": 3,  # 3 = tingkat konsumen
    }
    resp = session.get(url, params=params, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    return extract_bapanas_rows_with_prev(resp.json())


def fetch_from_html_portal(session: requests.Session, url: str) -> dict[str, int]:
    """Adapter scraping HTML menggunakan BeautifulSoup4.

    Siap diarahkan ke tabel HTML portal resmi (mis. PIHPS BI atau dinas pangan)
    dengan mengatur environment variable `HTML_SOURCE_URL`.
    """
    if not url:
        return {}

    try:
        from bs4 import BeautifulSoup
    except ImportError:
        log.warning("beautifulsoup4 belum terpasang; melewati adapter HTML.")
        return {}

    resp = session.get(url, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    extracted: dict[str, int] = {}
    for tr in soup.select("table tr"):
        cells = [td.get_text(" ", strip=True) for td in tr.select("th, td")]
        if len(cells) < 2:
            continue
        cid = match_commodity_id(cells[0])
        if not cid or cid in extracted:
            continue
        # Cari sel numerik terakhir sebagai harga hari ini
        for cell in reversed(cells[1:]):
            price = parse_rupiah(cell)
            if price and price >= 1000:
                extracted[cid] = price
                break

    return extracted


def _extract_grounding_sources(response: Any) -> list[str]:
    """Ekstrak daftar judul/URL sumber web dari grounding_metadata Gemini."""
    sources: list[str] = []
    seen: set[str] = set()
    try:
        candidates = getattr(response, "candidates", None) or []
        for cand in candidates:
            meta = getattr(cand, "grounding_metadata", None)
            chunks = getattr(meta, "grounding_chunks", None) or []
            for chunk in chunks:
                web = getattr(chunk, "web", None)
                if not web:
                    continue
                uri = getattr(web, "uri", "") or ""
                title = getattr(web, "title", "") or ""
                label = f"{title} ({uri})" if title and uri else (uri or title)
                if label and label not in seen:
                    seen.add(label)
                    sources.append(label)
    except Exception:
        pass
    return sources


def search_prices_grounded(
    client: Any,
    scope_labels: dict[str, str],
    now_wib: datetime,
) -> tuple[str, list[str]]:
    """Tahap 1: Cari harga terbaru via Google Search Grounding pada sumber resmi."""
    from google.genai import types

    date_str = now_wib.strftime("%d %B %Y")
    commodity_lines = "\n".join(
        f"- {c['id']} ({c['name']}, Rp/{c['unit']})" for c in COMMODITIES
    )
    region_lines = "\n".join(
        f"- {slug}: {label}" for slug, label in scope_labels.items()
    )

    prompt = (
        f"Cari data harga pangan eceran / tingkat konsumen TERBARU di Indonesia "
        f"(sekitar tanggal {date_str}) dari sumber resmi dan terpercaya seperti:\n"
        "- Panel Harga Pangan Bapanas (panelharga.badanpangan.go.id)\n"
        "- PIHPS Bank Indonesia (hargapangan.id)\n"
        "- Info Pangan Jakarta (infopangan.jakarta.go.id)\n"
        "- Siskaperbapo Jawa Timur (siskaperbapo.jatimprov.go.id)\n"
        "- Portal harga pangan resmi pemprov (Silinda Jabar, dll.) atau berita ekonomi kredibel Indonesia.\n\n"
        f"Wilayah yang dicari:\n{region_lines}\n\n"
        f"Komoditas yang dicari:\n{commodity_lines}\n\n"
        "Aturan KETAT:\n"
        "1. Hanya laporkan harga yang benar-benar ditemukan di hasil pencarian beserta tanggal data dan nama sumbernya.\n"
        "2. Jika harga untuk suatu wilayah/komoditas tidak ditemukan secara jelas di hasil pencarian, tulis 'TIDAK DITEMUKAN'.\n"
        "3. JANGAN menebak, mengarang, atau menginterpolasi angka.\n"
        "4. Tulis dalam daftar terstruktur per wilayah: `<scope> | <commodity_id> | <harga_rupiah_per_unit> | <sumber & tanggal>`."
    )

    response = client.models.generate_content(
        model=AI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            tools=[{"google_search": {}}],
            temperature=0.1,
        ),
    )
    raw_text = (getattr(response, "text", None) or "").strip()
    sources = _extract_grounding_sources(response)
    return raw_text, sources


def extract_prices_from_search_text(
    client: Any,
    raw_text: str,
    allowed_scopes: set[str],
) -> dict[str, dict[str, int]]:
    """Tahap 2: Ekstrak angka harga terstruktur (Pydantic) tanpa tool search aktif."""
    if not raw_text:
        return {}

    from pydantic import BaseModel, Field

    class FoundPrice(BaseModel):
        scope: str = Field(
            description="Slug wilayah persis sesuai daftar: nasional, dki-jakarta, jawa-barat, jawa-tengah, di-yogyakarta, atau jawa-timur"
        )
        commodity_id: str = Field(description="ID komoditas persis sesuai daftar")
        price_rp: int = Field(description="Harga rupiah per kg/liter sebagai bilangan bulat positif")
        source_note: str = Field(default="", description="Nama sumber dan tanggal data jika disebutkan")

    class GroundedPriceBatch(BaseModel):
        prices: list[FoundPrice] = Field(
            default_factory=list,
            description="Hanya harga yang benar-benar tertulis di teks sumber. Jangan mengarang.",
        )

    valid_cids = {c["id"] for c in COMMODITIES}
    prompt = (
        "Ekstrak hanya pasangan wilayah, komoditas, dan harga rupiah bulat yang tertulis eksplisit "
        "di laporan pencarian berikut. Abaikan entri 'TIDAK DITEMUKAN'. Jangan menambahkan angka baru.\n\n"
        f"Slug wilayah yang valid: {sorted(allowed_scopes)}\n"
        f"ID komoditas yang valid: {sorted(valid_cids)}\n\n"
        f"Laporan pencarian:\n{raw_text}"
    )

    response = client.models.generate_content(
        model=AI_MODEL,
        contents=prompt,
        config={
            "response_mime_type": "application/json",
            "response_schema": GroundedPriceBatch,
            "temperature": 0.0,
        },
    )
    parsed = response.parsed
    if not parsed:
        return {}

    extracted: dict[str, dict[str, int]] = {}
    for entry in parsed.prices:
        if entry.scope not in allowed_scopes or entry.commodity_id not in valid_cids:
            continue
        price = parse_rupiah(entry.price_rp)
        # Batas kewajaran kasar untuk harga komoditas pokok per kg/liter
        if price and 1000 <= price <= 500000:
            extracted.setdefault(entry.scope, {})[entry.commodity_id] = price
    return extracted


def fetch_prices_with_ai_search(
    client: Any,
    missing_scopes: list[str],
    now_wib: datetime,
) -> tuple[dict[str, dict[str, int]], list[str]]:
    """Ambil harga via AI Google Search Grounding (2 tahap) dalam batch kecil."""
    if client is None or not missing_scopes:
        return {}, []

    scope_label_map = {
        "nasional": "Rata-rata Nasional Indonesia",
        **{slug: meta["name"] for slug, meta in REGIONS.items()},
    }

    # Bagi menjadi batch kecil (maks 3 wilayah per search call) agar hasil lebih akurat
    batches = [missing_scopes[i : i + 3] for i in range(0, len(missing_scopes), 3)]
    collected: dict[str, dict[str, int]] = {}
    all_sources: list[str] = []

    for batch in batches:
        labels = {s: scope_label_map[s] for s in batch if s in scope_label_map}
        if not labels:
            continue
        try:
            log.info("Menjalankan AI Google Search untuk wilayah: %s", ", ".join(labels.values()))
            raw_text, sources = search_prices_grounded(client, labels, now_wib)
            if sources:
                all_sources.extend(sources)
                log.info("Sumber grounding ditemukan (%d): %s", len(sources), "; ".join(sources[:5]))
            extracted = extract_prices_from_search_text(client, raw_text, set(labels.keys()))
            for scope, price_map in extracted.items():
                collected.setdefault(scope, {}).update(price_map)
                log.info(
                    "AI Google Search mengisi %d/%d komoditas untuk %s.",
                    len(price_map),
                    len(COMMODITIES),
                    scope,
                )
        except Exception as exc:
            msg = str(exc)
            log.warning("AI Google Search gagal untuk batch %s: %s", list(labels.keys()), msg)
            if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                log.warning("Kuota AI Google Search habis (429); melewati batch tersisa.")
                break

    # Deduplikasi sumber sambil menjaga urutan
    unique_sources = list(dict.fromkeys(all_sources))
    return collected, unique_sources


def fetch_all_prices(
    existing_data: dict[str, Any],
    ai_client: Any = None,
    now_wib: datetime | None = None,
) -> tuple[
    dict[str, int],
    dict[str, dict[str, int]],
    dict[str, int],
    dict[str, dict[str, int]],
    bool,
    list[str],
]:
    """Ambil seluruh harga Nasional & 5 provinsi Jawa dengan fallback aman.

    Urutan sumber di mode `auto`:
    1. Endpoint JSON langsung (API Panel Harga Bapanas v2) — short-circuit bila timeout.
    2. Adapter tabel HTML opsional (`HTML_SOURCE_URL`).
    3. AI Google Search Grounding (`google-genai`) untuk mengisi data yang masih kosong.
    4. Fallback aman ke harga sebelumnya di `data/prices.json`.

    Returns:
        (national_prices, regional_prices, live_prev_national, live_prev_regions, is_mock, notes)
    """
    prev_national, prev_regions = build_previous_price_map(existing_data)
    national_prices: dict[str, int] = {}
    regional_prices: dict[str, dict[str, int]] = {slug: {} for slug in REGIONS}
    live_prev_national: dict[str, int] = {}
    live_prev_regions: dict[str, dict[str, int]] = {slug: {} for slug in REGIONS}
    notes: list[str] = []
    now_wib = now_wib or datetime.now(WIB)

    expected_total = len(COMMODITIES) * (1 + len(REGIONS))
    live_hits = 0

    if DATA_SOURCE_MODE == "mock":
        log.info("DATA_SOURCE_MODE=mock: memakai harga sebelumnya sebagai fallback.")
        notes.append("Mode mock aktif; harga sebelumnya dipertahankan.")
    else:
        session = create_session()
        bapanas_reachable = True

        # 1. Coba ambil data Nasional & provinsi dari API JSON Panel Harga Bapanas v2
        if DATA_SOURCE_MODE in ("auto", "bapanas") and BAPANAS_API_URL:
            try:
                res = fetch_from_bapanas_json(session, province_id=None)
                fetched_nat, fetched_nat_prev = res if isinstance(res, tuple) else (res, {})
                if fetched_nat:
                    national_prices.update(fetched_nat)
                    live_prev_national.update(fetched_nat_prev)
                    log.info(
                        "Berhasil mengambil %d/%d komoditas Nasional dari Bapanas JSON.",
                        len(fetched_nat),
                        len(COMMODITIES),
                    )
                else:
                    log.warning("Respons Bapanas Nasional tidak berisi komoditas yang cocok.")
            except (requests.exceptions.ConnectTimeout, requests.exceptions.ConnectionError) as exc:
                bapanas_reachable = False
                log.warning(
                    "Bapanas tidak dapat dijangkau dari runner ini (%s); melewati request provinsi Bapanas.",
                    type(exc).__name__,
                )
                notes.append(f"Bapanas tidak terjangkau ({type(exc).__name__}); skip 5 provinsi.")
            except Exception as exc:
                log.warning("Gagal mengambil data Nasional dari Bapanas: %s", exc)
                notes.append(f"Fallback Nasional (error Bapanas: {type(exc).__name__}).")

            # 2. Ambil data 5 provinsi di Jawa hanya jika host dapat dijangkau
            if bapanas_reachable:
                for slug, meta in REGIONS.items():
                    try:
                        res = fetch_from_bapanas_json(
                            session, province_id=meta["bapanas_province_id"]
                        )
                        fetched_reg, fetched_reg_prev = (
                            res if isinstance(res, tuple) else (res, {})
                        )
                        if fetched_reg:
                            regional_prices[slug].update(fetched_reg)
                            live_prev_regions[slug].update(fetched_reg_prev)
                            log.info(
                                "Berhasil mengambil %d/%d komoditas %s dari Bapanas JSON.",
                                len(fetched_reg),
                                len(COMMODITIES),
                                meta["name"],
                            )
                        else:
                            log.warning("Respons Bapanas %s kosong/tidak cocok.", meta["name"])
                    except Exception as exc:
                        log.warning("Gagal mengambil data %s dari Bapanas: %s", meta["name"], exc)
                        notes.append(
                            f"Fallback {meta['name']} (error Bapanas: {type(exc).__name__})."
                        )

        # 3. Adapter HTML opsional (mis. PIHPS BI) jika ada komoditas nasional yang belum terisi
        if (
            DATA_SOURCE_MODE in ("auto", "html")
            and HTML_SOURCE_URL
            and len(national_prices) < len(COMMODITIES)
        ):
            try:
                fetched_html = fetch_from_html_portal(session, HTML_SOURCE_URL)
                for cid, price in fetched_html.items():
                    national_prices.setdefault(cid, price)
                log.info(
                    "Adapter HTML mengisi %d komoditas dari %s.",
                    len(fetched_html),
                    HTML_SOURCE_URL,
                )
            except Exception as exc:
                log.warning("Gagal mengambil data HTML dari %s: %s", HTML_SOURCE_URL, exc)
                notes.append(f"Adapter HTML gagal ({type(exc).__name__}).")

        # 4. AI Google Search Grounding (mencari ke sumber terpercaya bila ada data belum lengkap)
        if DATA_SOURCE_MODE in ("auto", "ai_search") and ai_client is not None:
            missing_scopes: list[str] = []
            if len(national_prices) < len(COMMODITIES):
                missing_scopes.append("nasional")
            for slug in REGIONS:
                if len(regional_prices[slug]) < len(COMMODITIES):
                    missing_scopes.append(slug)

            if missing_scopes:
                ai_found, ai_sources = fetch_prices_with_ai_search(
                    ai_client, missing_scopes, now_wib
                )
                for cid, price in ai_found.get("nasional", {}).items():
                    national_prices.setdefault(cid, price)
                for slug in REGIONS:
                    for cid, price in ai_found.get(slug, {}).items():
                        regional_prices[slug].setdefault(cid, price)
                if ai_sources:
                    notes.append(
                        f"AI Google Search menggunakan {len(ai_sources)} sumber web."
                    )
        elif DATA_SOURCE_MODE in ("auto", "ai_search") and ai_client is None:
            log.info("AI Google Search dilewati karena AI_API_KEY tidak tersedia.")

    # Hitung berapa harga yang benar-benar berasal dari sumber live
    live_hits += len(national_prices)
    for slug in REGIONS:
        live_hits += len(regional_prices[slug])

    # Fallback aman: isi nilai yang gagal diambil dengan harga terakhir yang valid
    for item in COMMODITIES:
        cid = item["id"]
        if cid not in national_prices:
            if cid in prev_national:
                national_prices[cid] = prev_national[cid]
            else:
                raise ValueError(f"Tidak ada harga live maupun fallback untuk nasional:{cid}")
        for slug in REGIONS:
            if cid not in regional_prices[slug]:
                if cid in prev_regions.get(slug, {}):
                    regional_prices[slug][cid] = prev_regions[slug][cid]
                else:
                    regional_prices[slug][cid] = national_prices[cid]

    # Tentukan status is_mock secara jujur
    if live_hits == expected_total:
        is_mock = False
    elif live_hits == 0:
        is_mock = bool(existing_data.get("is_mock", True))
    else:
        is_mock = bool(existing_data.get("is_mock", False))
        notes.append(f"Sebagian data ({live_hits}/{expected_total}) berasal dari sumber live.")

    log.info(
        "Ringkasan fetch: %d/%d titik data live (is_mock=%s).",
        live_hits,
        expected_total,
        is_mock,
    )
    return (
        national_prices,
        regional_prices,
        live_prev_national,
        live_prev_regions,
        is_mock,
        notes,
    )


# -------------------- SANITY CHECK & AI (GOOGLE GENAI) --------------------
def apply_deterministic_sanity_check(
    national_prices: dict[str, int],
    regional_prices: dict[str, dict[str, int]],
    prev_national: dict[str, int],
    prev_regions: dict[str, dict[str, int]],
    threshold_pct: float = ANOMALY_PCT_THRESHOLD,
) -> list[dict[str, Any]]:
    """Cek anomali deterministik sebelum memanggil AI (mencegah angka ngaco/nol)."""
    changed_candidates: list[dict[str, Any]] = []

    def check_pair(scope: str, cid: str, new_val: int, prev_val: int | None) -> int:
        if prev_val is None or prev_val <= 0:
            return new_val
        if new_val == prev_val:
            return new_val

        pct = ((new_val - prev_val) / prev_val) * 100.0
        if new_val <= 0 or abs(pct) > threshold_pct:
            log.warning(
                "Anomali deterministik pada %s/%s: %d -> %d (%.1f%%). Revert ke harga lama.",
                scope,
                cid,
                prev_val,
                new_val,
                pct,
            )
            return prev_val

        changed_candidates.append(
            {
                "scope": scope,
                "commodity_id": cid,
                "previous_price": prev_val,
                "new_price": new_val,
                "change_pct": round(pct, 1),
            }
        )
        return new_val

    for cid, val in list(national_prices.items()):
        national_prices[cid] = check_pair("nasional", cid, val, prev_national.get(cid))

    for slug, reg_map in regional_prices.items():
        for cid, val in list(reg_map.items()):
            reg_map[cid] = check_pair(slug, cid, val, prev_regions.get(slug, {}).get(cid))

    return changed_candidates


def get_genai_client(api_key: str):
    """Inisialisasi Google GenAI Client secara lazy."""
    if not api_key:
        return None
    try:
        from google import genai

        return genai.Client(api_key=api_key)
    except Exception as exc:
        log.warning("Gagal menginisialisasi google-genai client: %s", exc)
        return None


def run_ai_sanity_check(
    client: Any,
    candidates: list[dict[str, Any]],
    national_prices: dict[str, int],
    regional_prices: dict[str, dict[str, int]],
    prev_national: dict[str, int],
    prev_regions: dict[str, dict[str, int]],
) -> list[str]:
    """Gunakan structured output google-genai untuk mendeteksi anomali harga."""
    if client is None or not candidates:
        return []

    try:
        from pydantic import BaseModel, Field

        class AnomalyItem(BaseModel):
            scope: str = Field(description="'nasional' atau slug provinsi")
            commodity_id: str = Field(description="ID komoditas yang diperiksa")
            reason: str = Field(description="Alasan singkat mengapa harga dicurigai anomali")
            action: Literal["keep", "fallback_previous"] = Field(
                description="Gunakan 'fallback_previous' jika jelas tampak error scraping"
            )

        class AnomalyReport(BaseModel):
            flagged: list[AnomalyItem] = Field(
                default_factory=list,
                description="Daftar harga yang mencurigakan saja; kosongkan jika semua wajar",
            )

        prompt = (
            "Anda adalah validator kualitas data harga pangan Indonesia. "
            "Periksa perubahan harga harian berikut dibandingkan hari sebelumnya. "
            "Tandai hanya entri yang tampak tidak masuk akal akibat error scraping "
            "(mis. kurang/lebih nol, salah satuan, atau lonjakan ekstrem yang tidak wajar). "
            "Perubahan normal harian (mis. cabai 1–15%, beras 0–3%, bawang 1–10%) adalah wajar.\n\n"
            f"Data perubahan:\n{json.dumps(candidates, ensure_ascii=False)}"
        )

        response = client.models.generate_content(
            model=AI_MODEL,
            contents=prompt,
            config={
                "response_mime_type": "application/json",
                "response_schema": AnomalyReport,
                "temperature": 0.0,
            },
        )
        report = response.parsed
        if not report:
            return []

        reverted: list[str] = []
        for item in report.flagged:
            if item.action != "fallback_previous":
                log.info(
                    "Catatan AI (dipertahankan) %s/%s: %s",
                    item.scope,
                    item.commodity_id,
                    item.reason,
                )
                continue

            if item.scope == "nasional" and item.commodity_id in prev_national:
                national_prices[item.commodity_id] = prev_national[item.commodity_id]
                reverted.append(f"nasional/{item.commodity_id}: {item.reason}")
            elif (
                item.scope in regional_prices
                and item.commodity_id in prev_regions.get(item.scope, {})
            ):
                regional_prices[item.scope][item.commodity_id] = prev_regions[item.scope][
                    item.commodity_id
                ]
                reverted.append(f"{item.scope}/{item.commodity_id}: {item.reason}")

        if reverted:
            log.warning("AI mengembalikan %d harga ke nilai sebelumnya: %s", len(reverted), reverted)
        else:
            log.info("AI sanity check selesai: tidak ada anomali yang perlu direvert.")
        return reverted
    except Exception as exc:
        log.warning("AI sanity check gagal (dilewati dengan aman): %s", exc)
        return []


def format_pct_id(val: float) -> str:
    return f"{abs(val):.1f}".replace(".", ",") + "%"


def generate_fallback_insight(national_summary: list[dict[str, Any]]) -> str:
    """Bangun ringkasan deterministik 1–2 kalimat jika AI tidak tersedia."""
    if not national_summary:
        return "Data harga komoditas belum tersedia hari ini."

    gainer = max(national_summary, key=lambda x: x["change_pct"])
    loser = min(national_summary, key=lambda x: x["change_pct"])

    parts: list[str] = []
    if gainer["change_pct"] > 0 and loser["change_pct"] < 0:
        parts.append(
            f"{gainer['name']} mencatat kenaikan tertinggi ({format_pct_id(gainer['change_pct'])}), "
            f"sementara {loser['name']} turun {format_pct_id(loser['change_pct'])}."
        )
    elif gainer["change_pct"] > 0:
        parts.append(
            f"{gainer['name']} naik paling tinggi hari ini sebesar {format_pct_id(gainer['change_pct'])}, "
            "sementara komoditas lain cenderung stabil."
        )
    elif loser["change_pct"] < 0:
        parts.append(
            f"{loser['name']} turun paling dalam hari ini sebesar {format_pct_id(loser['change_pct'])}, "
            "sementara komoditas lain relatif stabil."
        )
    else:
        parts.append("Harga seluruh komoditas utama terpantau stabil dibandingkan hari sebelumnya.")

    # Soroti perbandingan daerah termurah vs termahal untuk komoditas paling dinamis
    focus = gainer if abs(gainer["change_pct"]) >= abs(loser["change_pct"]) else loser
    if focus["lowest_region"] != focus["highest_region"]:
        parts.append(
            f"Untuk {focus['name'].lower()}, harga termurah berada di {focus['lowest_region']} "
            f"dan termahal di {focus['highest_region']}."
        )

    return " ".join(parts[:2])


def generate_ai_insight(
    client: Any,
    national_summary: list[dict[str, Any]],
    regional_output: dict[str, dict[str, Any]],
) -> str:
    """Buat ringkasan harian `ai_daily_insight` (1–2 kalimat bahasa Indonesia)."""
    if client is None:
        log.info("AI_API_KEY tidak tersedia; menggunakan ringkasan deterministik.")
        return generate_fallback_insight(national_summary)

    try:
        from pydantic import BaseModel, Field

        class DailyInsight(BaseModel):
            summary: str = Field(
                description=(
                    "Ringkasan 1–2 kalimat berbahasa Indonesia yang jelas, netral, "
                    "tanpa markdown/emoji, menyoroti kenaikan/penurunan terbesar dan "
                    "perbandingan daerah termurah vs termahal."
                )
            )

        digest = {
            "national": [
                {
                    "name": item["name"],
                    "price_rp": item["price"],
                    "change_pct": item["change_pct"],
                    "status": item["status"],
                    "lowest_region": item["lowest_region"],
                    "highest_region": item["highest_region"],
                }
                for item in national_summary
            ],
            "regions_sample": {
                meta["name"]: {
                    COMMODITY_BY_ID[c["id"]]["name"]: c["price"]
                    for c in meta["commodities"]
                }
                for meta in regional_output.values()
            },
        }

        prompt = (
            "Tulis ringkasan harian monitoring harga kebutuhan pokok Indonesia dalam "
            "tepat 1–2 kalimat bahasa Indonesia yang singkat, informatif, dan mudah dibaca masyarakat. "
            "Sebutkan komoditas dengan kenaikan atau penurunan paling menonjol (gunakan koma untuk desimal, "
            "mis. 4,2%) serta perbandingan daerah termurah dan termahal. Jangan mengarang angka di luar data.\n\n"
            f"Data:\n{json.dumps(digest, ensure_ascii=False)}"
        )

        response = client.models.generate_content(
            model=AI_MODEL,
            contents=prompt,
            config={
                "response_mime_type": "application/json",
                "response_schema": DailyInsight,
                "temperature": 0.2,
            },
        )
        parsed = response.parsed
        if parsed and parsed.summary.strip():
            return re.sub(r"\s+", " ", parsed.summary.strip())
    except Exception as exc:
        log.warning("Gagal membuat ai_daily_insight via GenAI (pakai fallback): %s", exc)

    return generate_fallback_insight(national_summary)


# -------------------- MANAJEMEN HISTORY & OUTPUT --------------------
def classify_status(change_pct: float) -> str:
    if change_pct >= STABIL_PCT_THRESHOLD:
        return "naik"
    if change_pct <= -STABIL_PCT_THRESHOLD:
        return "turun"
    return "stabil"


def update_price_series(
    prev_history: list[int],
    new_price: int,
    is_same_day: bool,
    max_history: int = MAX_HISTORY_DAYS,
) -> tuple[list[int], float, str]:
    """Perbarui array history dan hitung change_pct + status terhadap hari sebelumnya."""
    clean_history = [int(p) for p in prev_history if isinstance(p, (int, float)) and p > 0]

    if not clean_history:
        history = [new_price]
        ref_price = new_price
    elif is_same_day:
        # Jika script dijalankan lebih dari sekali di tanggal WIB yang sama,
        # timpa titik hari ini dan bandingkan dengan hari kemarin.
        ref_price = clean_history[-2] if len(clean_history) >= 2 else clean_history[-1]
        history = clean_history[:-1] + [new_price]
    else:
        ref_price = clean_history[-1]
        history = clean_history + [new_price]

    history = history[-max_history:]

    if ref_price > 0:
        change_pct = round(((new_price - ref_price) / ref_price) * 100.0, 1)
    else:
        change_pct = 0.0

    # Hindari "-0.0" pada JSON
    if change_pct == 0.0:
        change_pct = 0.0

    return history, change_pct, classify_status(change_pct)


def is_same_wib_date(last_updated_iso: str | None, now_wib: datetime) -> bool:
    if not last_updated_iso:
        return False
    try:
        prev_dt = datetime.fromisoformat(last_updated_iso)
        return prev_dt.astimezone(WIB).date() == now_wib.date()
    except ValueError:
        return False


def build_updated_payload(
    existing_data: dict[str, Any],
    national_prices: dict[str, int],
    regional_prices: dict[str, dict[str, int]],
    is_mock: bool,
    now_wib: datetime,
    ai_client: Any,
    max_history: int = MAX_HISTORY_DAYS,
    live_prev_national: dict[str, int] | None = None,
    live_prev_regions: dict[str, dict[str, int]] | None = None,
) -> dict[str, Any]:
    """Susun payload final data/prices.json sesuai skema app.js."""
    was_mock = bool(existing_data.get("is_mock", False))
    reset_from_mock = was_mock and not is_mock
    same_day = is_same_wib_date(existing_data.get("last_updated"), now_wib)
    live_prev_national = live_prev_national or {}
    live_prev_regions = live_prev_regions or {}

    prev_nat_by_id = {
        item["id"]: item for item in existing_data.get("national_summary", []) if "id" in item
    }
    prev_reg_by_slug = {
        slug: {c["id"]: c for c in reg.get("commodities", []) if "id" in c}
        for slug, reg in existing_data.get("regions", {}).items()
    }

    def compute_series(
        prev_hist: list[int],
        price: int,
        live_yesterday: int | None,
    ) -> tuple[list[int], float, str]:
        if reset_from_mock or not prev_hist:
            # Transisi bersih dari mock atau komoditas baru: seed riwayat dari yesterday resmi
            seed_history = [live_yesterday] if live_yesterday and live_yesterday > 0 else []
            return update_price_series(
                seed_history, price, is_same_day=False, max_history=max_history
            )
        return update_price_series(
            prev_hist, price, is_same_day=same_day, max_history=max_history
        )

    # Bangun regions terlebih dahulu agar lowest_region & highest_region dihitung aktual
    regions_output: dict[str, dict[str, Any]] = {}
    for slug, meta in REGIONS.items():
        commodities_out: list[dict[str, Any]] = []
        for item in COMMODITIES:
            cid = item["id"]
            price = int(regional_prices[slug][cid])
            prev_hist = prev_reg_by_slug.get(slug, {}).get(cid, {}).get("history", [])
            live_yday = live_prev_regions.get(slug, {}).get(cid)
            history, change_pct, status = compute_series(prev_hist, price, live_yday)
            commodities_out.append(
                {
                    "id": cid,
                    "price": price,
                    "change_pct": change_pct,
                    "status": status,
                    "history": history,
                }
            )
        regions_output[slug] = {
            "name": meta["name"],
            "commodities": commodities_out,
        }

    national_summary: list[dict[str, Any]] = []
    for item in COMMODITIES:
        cid = item["id"]
        price = int(national_prices[cid])
        prev_hist = prev_nat_by_id.get(cid, {}).get("history", [])
        live_yday = live_prev_national.get(cid)
        history, change_pct, status = compute_series(prev_hist, price, live_yday)

        # Hitung provinsi termurah & termahal secara dinamis dari harga 5 provinsi
        region_pairs = [(meta["name"], regional_prices[slug][cid]) for slug, meta in REGIONS.items()]
        lowest_region = min(region_pairs, key=lambda pair: pair[1])[0]
        highest_region = max(region_pairs, key=lambda pair: pair[1])[0]

        national_summary.append(
            {
                "id": cid,
                "name": item["name"],
                "unit": item["unit"],
                "price": price,
                "change_pct": change_pct,
                "status": status,
                "history": history,
                "lowest_region": lowest_region,
                "highest_region": highest_region,
            }
        )

    insight = generate_ai_insight(ai_client, national_summary, regions_output)

    return {
        "last_updated": now_wib.replace(microsecond=0).isoformat(),
        "is_mock": is_mock,
        "ai_daily_insight": insight,
        "national_summary": national_summary,
        "regions": regions_output,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Perbarui data/prices.json secara harian dengan validasi AI."
    )
    parser.add_argument(
        "--data-path",
        type=Path,
        default=DEFAULT_DATA_PATH,
        help="Lokasi file prices.json (default: data/prices.json).",
    )
    parser.add_argument(
        "--max-history",
        type=int,
        default=MAX_HISTORY_DAYS,
        help="Jumlah maksimum titik riwayat yang disimpan (7–30, default: 30).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Jalankan pipeline dan cetak ringkasan tanpa menulis ke file.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    max_history = max(7, min(30, args.max_history))
    now_wib = datetime.now(WIB)

    if not args.data_path.exists():
        log.error("File %s tidak ditemukan.", args.data_path)
        return 1

    existing_data = load_json(args.data_path)
    prev_national, prev_regions = build_previous_price_map(existing_data)

    # Inisialisasi client AI lebih awal agar bisa dipakai untuk Google Search grounding
    ai_client = get_genai_client(AI_API_KEY)

    # 1. Ambil harga harian (Bapanas v2 → HTML → AI Google Search → fallback aman)
    (
        national_prices,
        regional_prices,
        live_prev_national,
        live_prev_regions,
        is_mock,
        notes,
    ) = fetch_all_prices(existing_data, ai_client=ai_client, now_wib=now_wib)
    for note in notes:
        log.info("Catatan sumber data: %s", note)

    # 2. Sanity check deterministik + AI
    # Saat transisi perdana dari mock ke data live resmi, bandingkan terhadap harga kemarin resmi
    # (bukan angka mock lama) agar harga asli tidak salah dianggap anomali.
    was_mock = bool(existing_data.get("is_mock", False))
    baseline_nat = live_prev_national if (was_mock and not is_mock and live_prev_national) else prev_national
    baseline_reg = live_prev_regions if (was_mock and not is_mock and any(live_prev_regions.values())) else prev_regions
    if was_mock and not is_mock:
        log.info("Transisi mock -> live terdeteksi: sanity check memakai baseline kemarin resmi.")

    changed_candidates = apply_deterministic_sanity_check(
        national_prices, regional_prices, baseline_nat, baseline_reg
    )
    if changed_candidates:
        run_ai_sanity_check(
            ai_client,
            changed_candidates,
            national_prices,
            regional_prices,
            baseline_nat,
            baseline_reg,
        )

    # 3. Bangun payload akhir + riwayat + ringkasan AI
    updated_payload = build_updated_payload(
        existing_data=existing_data,
        national_prices=national_prices,
        regional_prices=regional_prices,
        is_mock=is_mock,
        now_wib=now_wib,
        ai_client=ai_client,
        max_history=max_history,
        live_prev_national=live_prev_national,
        live_prev_regions=live_prev_regions,
    )

    if args.dry_run:
        log.info("Dry run selesai. Preview metadata:")
        print(
            json.dumps(
                {
                    "last_updated": updated_payload["last_updated"],
                    "is_mock": updated_payload["is_mock"],
                    "ai_daily_insight": updated_payload["ai_daily_insight"],
                    "commodities": len(updated_payload["national_summary"]),
                    "regions": list(updated_payload["regions"].keys()),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    save_json_atomic(args.data_path, updated_payload)
    log.info("Berhasil memperbarui %s (last_updated=%s).", args.data_path, updated_payload["last_updated"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
