"""Structure/heading-aware PDF text extractor and chunker for SOP documents."""

from __future__ import annotations

import hashlib
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader

from ingestion.crawler import SOPDocument

logger = logging.getLogger(__name__)
MIN_EXTRACTED_CHARS_PER_DOC = 80
OCR_MODEL = "gemini-4-hydrogen"

HEADING_PATTERN = re.compile(
    r"^(DASAR HUKUM|KUALIFIKASI PELAKSANA|KETERKAITAN|PERALATAN\s*/?\s*PERLENGKAPAN|"
    r"PERINGATAN|PENCATATAN DAN PENDATAAN|ALUR PELAKSANAAN|PROSEDUR|PELAKSANA|"
    r"MUTU BAKU|JUDUL SOP|NOMOR SOP)\b",
    re.I,
)


@dataclass(frozen=True)
class SOPChunk:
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
    chunk_index: int
    section_heading: str
    content: str
    content_hash: str


def compute_content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def extract_pdf_text(pdf_path: str | Path) -> list[tuple[int, str]]:
    """Extract cleaned text per page from a PDF file."""
    reader = PdfReader(str(pdf_path))
    pages: list[tuple[int, str]] = []
    for idx, page in enumerate(reader.pages, start=1):
        raw = page.extract_text() or ""
        # Normalize excessive spaces/blank lines while preserving line breaks for steps/tables
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        cleaned_lines = [ln for ln in lines if ln]
        if cleaned_lines:
            pages.append((idx, "\n".join(cleaned_lines)))
    return pages


def _split_into_sections(pages: list[tuple[int, str]]) -> list[tuple[str, str]]:
    sections: list[tuple[str, str]] = []
    current_heading = "Metadata & Ringkasan SOP"
    buffer: list[str] = []

    for page_num, page_text in pages:
        buffer.append(f"[Halaman {page_num}]")
        for line in page_text.splitlines():
            if HEADING_PATTERN.match(line):
                if buffer:
                    sections.append((current_heading, "\n".join(buffer).strip()))
                    buffer = []
                current_heading = line[:120].strip()
            buffer.append(line)

    if buffer:
        sections.append((current_heading, "\n".join(buffer).strip()))
    return [(h, t) for h, t in sections if len(t.strip()) > 0]


def _chunk_text_with_overlap(text: str, max_chars: int = 1600, overlap_chars: int = 200) -> list[str]:
    if len(text) <= max_chars:
        return [text]

    lines = text.splitlines()
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for line in lines:
        line_len = len(line) + 1
        if current and current_len + line_len > max_chars:
            chunk_str = "\n".join(current).strip()
            if chunk_str:
                chunks.append(chunk_str)
            # Keep tail lines up to overlap_chars to avoid splitting context mid-step
            overlap: list[str] = []
            ov_len = 0
            for prev_line in reversed(current):
                if ov_len + len(prev_line) + 1 > overlap_chars:
                    break
                overlap.insert(0, prev_line)
                ov_len += len(prev_line) + 1
            current = overlap
            current_len = ov_len
        current.append(line)
        current_len += line_len

    if current:
        chunk_str = "\n".join(current).strip()
        if chunk_str:
            chunks.append(chunk_str)
    return chunks


def is_scanned_pdf(pages: list[tuple[int, str]], min_chars: int = MIN_EXTRACTED_CHARS_PER_DOC) -> bool:
    """Return True when pypdf extracted too little text (likely scanned image PDF or complex graphic)."""
    total_chars = sum(len(text.strip()) for _, text in pages)
    return total_chars < min_chars


def extract_scanned_pdf_with_gemini(pdf_path: str | Path) -> list[tuple[int, str]]:
    """Optional multimodal extraction fallback for scanned/flowchart PDFs (guarded by ENABLE_GEMINI_PDF_OCR)."""
    from google import genai
    from google.genai import types

    from retrieval.hybrid import RETRY_HTTP_OPTIONS

    path = Path(pdf_path)
    pdf_bytes = path.read_bytes()
    project = os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
    location = os.getenv("GOOGLE_CLOUD_LOCATION", "global").strip() or "global"
    api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
    if api_key and os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "").lower() not in ("true", "1"):
        client = genai.Client(api_key=api_key, http_options=RETRY_HTTP_OPTIONS)
    else:
        client = genai.Client(
            vertexai=True,
            project=project,
            location=location,
            http_options=RETRY_HTTP_OPTIONS,
        )

    prompt = (
        "Ekstrak seluruh teks dan struktur prosedur dari dokumen SOP PDF ini secara akurat. "
        "Pertahankan judul bagian (DASAR HUKUM, PELAKSANA, PROSEDUR, MUTU BAKU, dll.) dan "
        "urutan langkah bernomor. Jangan menambahkan informasi yang tidak ada di dokumen."
    )
    response = client.models.generate_content(
        model=OCR_MODEL,
        contents=[
            types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"),
            prompt,
        ],
    )
    text = (response.text or "").strip()
    if not text:
        return []
    return [(1, text)]


def chunk_sop_document(
    doc: SOPDocument,
    max_chars: int = 1600,
    overlap_chars: int = 200,
) -> list[SOPChunk]:
    """Extract and chunk a single SOP document preserving headings and numbered steps."""
    pages = extract_pdf_text(doc.local_pdf_path)
    if is_scanned_pdf(pages):
        if os.getenv("ENABLE_GEMINI_PDF_OCR", "").lower() in ("true", "1"):
            logger.info("PDF %s terdeteksi minim teks; menjalankan ekstraksi multimodal Gemini...", doc.dokumen_id)
            try:
                pages = extract_scanned_pdf_with_gemini(doc.local_pdf_path)
            except Exception as exc:
                logger.warning("Ekstraksi multimodal Gemini gagal untuk %s: %s", doc.dokumen_id, exc)
        else:
            logger.warning(
                "PDF %s terdeteksi minim teks (kemungkinan scan/gambar). Set ENABLE_GEMINI_PDF_OCR=true untuk fallback OCR Gemini.",
                doc.dokumen_id,
            )
    header_summary = (
        f"Judul SOP: {doc.judul_sop}\n"
        f"Nomor SOP: {doc.nomor_sop}\n"
        f"Kanwil: {doc.kanwil}\n"
        f"Unit Kerja: {doc.unit_kerja}\n"
        f"Jenis Layanan: {doc.jenis_layanan}\n"
        f"Status: {doc.status}\n"
        f"Tanggal Efektif: {doc.tanggal_efektif}\n"
        f"Pengesah: {doc.nama_pengesah} ({doc.jabatan_pengesah})\n"
        f"URL Sumber: {doc.source_url}"
    )

    chunks_data: list[tuple[str, str]] = [("Metadata Dokumen", header_summary)]

    if pages:
        for heading, section_text in _split_into_sections(pages):
            for piece in _chunk_text_with_overlap(section_text, max_chars=max_chars, overlap_chars=overlap_chars):
                # Prefix each chunk with key identity metadata for sharper hybrid retrieval
                enriched = f"[{doc.judul_sop} | {doc.kanwil} | {doc.unit_kerja}]\n{heading}\n{piece}"
                chunks_data.append((heading, enriched))

    result: list[SOPChunk] = []
    for idx, (heading, content) in enumerate(chunks_data):
        result.append(
            SOPChunk(
                dokumen_id=doc.dokumen_id,
                nomor_sop=doc.nomor_sop,
                judul_sop=doc.judul_sop,
                kanwil=doc.kanwil,
                unit_kerja=doc.unit_kerja,
                jenis_layanan=doc.jenis_layanan,
                status=doc.status,
                versi=doc.versi,
                tanggal_efektif=doc.tanggal_efektif,
                nama_pengesah=doc.nama_pengesah,
                jabatan_pengesah=doc.jabatan_pengesah,
                source_url=doc.source_url,
                pdf_url=doc.pdf_url,
                chunk_index=idx,
                section_heading=heading,
                content=content,
                content_hash=compute_content_hash(content),
            )
        )
    return result
