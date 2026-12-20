"""Polite, idempotent crawler for https://sop.kemenkum.go.id/ (10-document scope)."""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

BASE_URL = "https://sop.kemenkum.go.id"
USER_AGENT = "Mozilla/5.0 (compatible; KemenkumSOPRAG/1.0; +https://sop.kemenkum.go.id/)"
DEFAULT_RAW_DIR = Path("data/raw")
MAX_DOCUMENTS = 10

# Prioritize the 3 required eval scenario documents first, then gather 7 more
# unique (kanwil, unit_kerja) pairs from the public search endpoint.
PRIORITY_KEYWORDS = [
    "Penggunaan Aplikasi Peminjaman Ruangan",
    "PENYULUHAN HUKUM TIDAK LANGSUNG",
    "PENYUSUNAN RENCANA STRATEGIS",
    "Peminjaman Ruangan",
]

# Mapping of Kemenkum Kanwil code prefix (from Nomor SOP) -> Kanwil display name
KANWIL_CODE_MAP: dict[str, str] = {
    "W.1": "Kanwil Aceh",
    "W.2": "Kanwil Sumatera Utara",
    "W.3": "Kanwil Sumatera Barat",
    "W.4": "Kanwil Riau",
    "W.5": "Kanwil Jambi",
    "W.6": "Kanwil Sumatera Selatan",
    "W.7": "Kanwil Kepulauan Bangka Belitung",
    "W.8": "Kanwil Bengkulu",
    "W.9": "Kanwil Lampung",
    "W.10": "Kanwil DKI Jakarta",
    "W.11": "Kanwil Jawa Barat",
    "W.12": "Kanwil Banten",
    "W.13": "Kanwil Jawa Tengah",
    "W.14": "Kanwil Daerah Istimewa Yogyakarta",
    "W.15": "Kanwil Jawa Timur",
    "W.16": "Kanwil Kalimantan Barat",
    "W.17": "Kanwil Kalimantan Tengah",
    "W.18": "Kanwil Kalimantan Selatan",
    "W.19": "Kanwil Kalimantan Timur",
    "W.20": "Kanwil Bali",
    "W.21": "Kanwil Nusa Tenggara Barat",
    "W.22": "Kanwil Nusa Tenggara Timur",
    "W.23": "Kanwil Sulawesi Selatan",
    "W.24": "Kanwil Sulawesi Tengah",
    "W.25": "Kanwil Sulawesi Utara",
    "W.26": "Kanwil Sulawesi Tenggara",
    "W.27": "Kanwil Sulawesi Barat",
    "W.28": "Kanwil Gorontalo",
    "W.29": "Kanwil Maluku",
    "W.30": "Kanwil Maluku Utara",
    "W.31": "Kanwil Papua",
    "W.32": "Kanwil Papua Barat",
    "W.33": "Kanwil Kepulauan Riau",
}


class BotProtectionError(RuntimeError):
    """Raised when CAPTCHA, authentication wall, or anti-bot challenge is encountered."""


@dataclass
class SOPDocument:
    dokumen_id: str
    nomor_sop: str
    judul_sop: str
    kanwil: str
    unit_kerja: str
    jenis_layanan: str
    status: str
    versi: str
    tanggal_efektif: str
    nama_pengesah: str
    jabatan_pengesah: str
    source_url: str
    pdf_url: str
    local_pdf_path: str


def _detect_bot_protection(html: str, url: str) -> None:
    lower = html.lower()
    if any(
        token in lower
        for token in (
            "g-recaptcha",
            "hcaptcha",
            "cf-turnstile",
            "verify you are human",
            "checking your browser",
        )
    ):
        raise BotProtectionError(f"CAPTCHA/anti-bot terdeteksi pada {url}. Pengambilan dihentikan.")


def _fetch_bytes(
    url: str,
    delay: float = 0.8,
    max_retries: int = 4,
    timeout: int = 30,
) -> bytes:
    last_exc: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            time.sleep(delay)
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                return data
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code in (401, 403) and "captcha" in (exc.reason or "").lower():
                raise BotProtectionError(f"Akses diblokir ({exc.code}) pada {url}") from exc
            if exc.code in (429, 500, 502, 503, 504) and attempt < max_retries:
                backoff = min(16.0, (2 ** (attempt - 1)) * 1.5)
                logger.warning("HTTP %s untuk %s, retry dalam %.1fs...", exc.code, url, backoff)
                time.sleep(backoff)
                continue
            raise
        except Exception as exc:
            last_exc = exc
            if attempt < max_retries:
                backoff = min(16.0, (2 ** (attempt - 1)) * 1.5)
                logger.warning("Error fetch %s (%s), retry dalam %.1fs...", url, exc, backoff)
                time.sleep(backoff)
                continue
            raise
    raise RuntimeError(f"Gagal fetch {url}: {last_exc}")


def _infer_kanwil_from_nomor(nomor_sop: str) -> str | None:
    if not nomor_sop:
        return None
    m = re.match(r"^\s*(W)\.?\s*(\d{1,2})\b", nomor_sop.strip(), re.I)
    if m:
        code = f"W.{int(m.group(2))}"
        return KANWIL_CODE_MAP.get(code)
    return None


def _extract_kanwil_from_soup(soup: BeautifulSoup, nomor_sop: str) -> str:
    # Check breadcrumb or subtitle labels on the page first
    for text in soup.stripped_strings:
        if re.search(r"^Kantor Wilayah\s+", text, re.I) or re.search(r"^Kanwil\s+", text, re.I):
            cleaned = re.sub(r"\s+", " ", text).strip()
            cleaned = re.sub(r"^Kantor Wilayah\s+", "Kanwil ", cleaned, flags=re.I)
            if 5 < len(cleaned) < 80:
                return cleaned
    inferred = _infer_kanwil_from_nomor(nomor_sop)
    if inferred:
        return inferred
    return "Kementerian Hukum (Pusat)"


def _extract_unit_kerja_from_soup(soup: BeautifulSoup) -> str:
    # On /new/detail/{id}, the unit name appears right above the title after "Standar Operasional Prosedur"
    strings = [re.sub(r"\s+", " ", s).strip() for s in soup.stripped_strings]
    for idx, s in enumerate(strings):
        if s.lower() == "standar operasional prosedur" and idx + 1 < len(strings):
            candidate = strings[idx + 1]
            if candidate and candidate.lower() != "metadata sop":
                return candidate
    return "Tidak Diketahui"


def _extract_status_from_soup(soup: BeautifulSoup) -> str:
    strings = [re.sub(r"\s+", " ", s).strip() for s in soup.stripped_strings]
    for idx, s in enumerate(strings):
        if s.lower() == "status dokumen" and idx + 1 < len(strings):
            return strings[idx + 1]
    return "Berlaku"


def search_detail_ids(keyword: str = "", kategori: str = "kanwil", page: int = 1) -> list[str]:
    params: dict[str, Any] = {}
    if keyword:
        params["keyword"] = keyword
    if kategori:
        params["kategori"] = kategori
    if page > 1:
        params["page"] = page
    url = f"{BASE_URL}/search"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    html = _fetch_bytes(url).decode("utf-8", errors="replace")
    _detect_bot_protection(html, url)
    ids = re.findall(r"/new/detail/(\d+)", html)
    seen: list[str] = []
    for doc_id in ids:
        if doc_id not in seen:
            seen.append(doc_id)
    return seen


def parse_detail_page(dokumen_id: str, raw_dir: Path = DEFAULT_RAW_DIR) -> SOPDocument | None:
    source_url = f"{BASE_URL}/new/detail/{dokumen_id}"
    html = _fetch_bytes(source_url).decode("utf-8", errors="replace")
    _detect_bot_protection(html, source_url)
    soup = BeautifulSoup(html, "html.parser")

    meta: dict[str, str] = {}
    for tr in soup.select("table tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
        if len(cells) >= 2:
            meta[cells[0]] = cells[1]

    judul = meta.get("Judul", "").strip()
    nomor = meta.get("Nomor SOP", "").strip()
    if not judul:
        return None

    iframe = soup.find("iframe")
    pdf_url = str(iframe.get("src")).strip() if iframe and iframe.get("src") else ""
    if pdf_url and pdf_url.startswith("/"):
        pdf_url = f"{BASE_URL}{pdf_url}"
    if not pdf_url:
        logger.warning("Dokumen %s tidak memiliki PDF stream, dilewati.", dokumen_id)
        return None

    kanwil = _extract_kanwil_from_soup(soup, nomor)
    unit_kerja = _extract_unit_kerja_from_soup(soup)
    status = _extract_status_from_soup(soup)
    versi = meta.get("Tgl Revisi", "").strip() or "-"
    tanggal_efektif = meta.get("Tgl Efektif", "").strip() or "-"

    raw_dir.mkdir(parents=True, exist_ok=True)
    local_pdf = raw_dir / f"{dokumen_id}.pdf"
    if not local_pdf.exists() or local_pdf.stat().st_size == 0:
        pdf_bytes = _fetch_bytes(pdf_url, delay=0.5)
        if not pdf_bytes.startswith(b"%PDF"):
            logger.warning("Konten %s bukan PDF valid, dilewati.", pdf_url)
            return None
        local_pdf.write_bytes(pdf_bytes)

    return SOPDocument(
        dokumen_id=dokumen_id,
        nomor_sop=nomor,
        judul_sop=judul,
        kanwil=kanwil,
        unit_kerja=unit_kerja,
        jenis_layanan=meta.get("Jenis SOP", "").strip() or "-",
        status=status,
        versi=versi,
        tanggal_efektif=tanggal_efektif,
        nama_pengesah=meta.get("Nama Pengesah", "").strip() or "-",
        jabatan_pengesah=meta.get("Jabatan Pengesah", "").strip() or "-",
        source_url=source_url,
        pdf_url=pdf_url,
        local_pdf_path=str(local_pdf),
    )


def crawl_sop_documents(
    max_docs: int = MAX_DOCUMENTS,
    raw_dir: Path = DEFAULT_RAW_DIR,
) -> list[SOPDocument]:
    """Select up to max_docs active SOPs with unique (kanwil, unit_kerja) pairs."""
    candidate_ids: list[str] = []

    # 1. Search priority keywords for required evaluation scenarios
    for kw in PRIORITY_KEYWORDS:
        try:
            for doc_id in search_detail_ids(keyword=kw, kategori=""):
                if doc_id not in candidate_ids:
                    candidate_ids.append(doc_id)
        except BotProtectionError:
            raise
        except Exception as exc:
            logger.warning("Gagal mencari keyword %r: %s", kw, exc)

    # 2. Add general kanwil & upt candidates to reach 10 unique (kanwil, unit_kerja)
    for kat in ("kanwil", "upt"):
        for page in (1, 2):
            try:
                for doc_id in search_detail_ids(keyword="", kategori=kat, page=page):
                    if doc_id not in candidate_ids:
                        candidate_ids.append(doc_id)
            except BotProtectionError:
                raise
            except Exception as exc:
                logger.warning("Gagal mengambil daftar %s halaman %d: %s", kat, page, exc)

    selected: list[SOPDocument] = []
    seen_pairs: set[tuple[str, str]] = set()
    seen_ids: set[str] = set()

    for doc_id in candidate_ids:
        if len(selected) >= max_docs:
            break
        if doc_id in seen_ids:
            continue
        seen_ids.add(doc_id)
        try:
            doc = parse_detail_page(doc_id, raw_dir=raw_dir)
        except BotProtectionError:
            raise
        except Exception as exc:
            logger.warning("Gagal memproses detail dokumen %s: %s", doc_id, exc)
            continue

        if doc is None:
            continue
        if doc.status.lower() != "berlaku":
            continue

        pair = (doc.kanwil.lower().strip(), doc.unit_kerja.lower().strip())
        if pair in seen_pairs:
            logger.info("Melewati %s karena kombinasi %s telah terwakili.", doc_id, pair)
            continue

        seen_pairs.add(pair)
        selected.append(doc)
        logger.info(
            "Terpilih [%d/%d]: id=%s | %s | %s | %s",
            len(selected),
            max_docs,
            doc.dokumen_id,
            doc.kanwil,
            doc.unit_kerja,
            doc.judul_sop,
        )

    manifest_path = raw_dir / "manifest.json"
    raw_dir.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps([asdict(d) for d in selected], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    logger.info("Manifest tersimpan di %s (%d dokumen).", manifest_path, len(selected))
    return selected


def load_local_manifest(raw_dir: Path = DEFAULT_RAW_DIR) -> list[SOPDocument]:
    """Fallback loader reading already-downloaded metadata & PDFs from data/raw/."""
    manifest_path = raw_dir / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(
            f"Manifest lokal tidak ditemukan di {manifest_path}. "
            "Jalankan tanpa --local-only terlebih dahulu."
        )
    items = json.loads(manifest_path.read_text(encoding="utf-8"))
    return [SOPDocument(**item) for item in items]
