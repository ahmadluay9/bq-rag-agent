-- BigQuery DDL untuk Kemenkum SOP RAG Agent
-- Ganti placeholder `{PROJECT_ID}`, `{DATASET}`, dan `{TABLE}` sebelum eksekusi
-- (atau jalankan melalui `python -m ingestion.pipeline --init-schema`).

CREATE SCHEMA IF NOT EXISTS `{PROJECT_ID}.{DATASET}`
OPTIONS (
  location = '{LOCATION}',
  description = 'Indeks Hybrid RAG (lexical + vector) untuk dokumen SOP Kementerian Hukum RI'
);

CREATE TABLE IF NOT EXISTS `{PROJECT_ID}.{DATASET}.{TABLE}` (
  dokumen_id STRING NOT NULL OPTIONS(description = 'ID unik dokumen SOP dari sop.kemenkum.go.id'),
  nomor_sop STRING OPTIONS(description = 'Nomor resmi SOP'),
  judul_sop STRING NOT NULL OPTIONS(description = 'Judul SOP'),
  kanwil STRING NOT NULL OPTIONS(description = 'Nama Kantor Wilayah atau Unit Pusat'),
  unit_kerja STRING NOT NULL OPTIONS(description = 'Divisi / Bagian / UPT pemilik SOP'),
  jenis_layanan STRING OPTIONS(description = 'Jenis SOP/layanan (administratif/teknis)'),
  status STRING OPTIONS(description = 'Status berlaku dokumen SOP'),
  versi STRING OPTIONS(description = 'Versi / tanggal revisi SOP'),
  tanggal_efektif STRING OPTIONS(description = 'Tanggal efektif SOP'),
  nama_pengesah STRING OPTIONS(description = 'Nama pejabat pengesah'),
  jabatan_pengesah STRING OPTIONS(description = 'Jabatan pejabat pengesah'),
  source_url STRING NOT NULL OPTIONS(description = 'URL halaman detail SOP'),
  pdf_url STRING OPTIONS(description = 'URL stream PDF dokumen SOP'),
  chunk_index INT64 NOT NULL OPTIONS(description = 'Urutan chunk dalam satu dokumen'),
  section_heading STRING OPTIONS(description = 'Heading/bagian tempat chunk berada'),
  content STRING NOT NULL OPTIONS(description = 'Isi teks chunk'),
  content_hash STRING NOT NULL OPTIONS(description = 'SHA-256 hash dari teks chunk untuk incremental indexing'),
  embedding ARRAY<FLOAT64> OPTIONS(description = 'Vektor embedding dari gemini-embedding-001'),
  updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP() NOT NULL OPTIONS(description = 'Waktu pembaruan terakhir')
)
CLUSTER BY kanwil, unit_kerja, status;

-- Tabel audit untuk sinkronisasi berkala (delta sync, lifecycle soft-delete, dan monitoring alert)
CREATE TABLE IF NOT EXISTS `{PROJECT_ID}.{DATASET}.ingestion_runs` (
  run_id STRING NOT NULL OPTIONS(description = 'ID unik eksekusi pipeline ingestion'),
  started_at TIMESTAMP NOT NULL OPTIONS(description = 'Waktu mulai eksekusi'),
  finished_at TIMESTAMP OPTIONS(description = 'Waktu selesai eksekusi'),
  mode STRING NOT NULL OPTIONS(description = 'local atau remote'),
  docs_checked INT64 NOT NULL OPTIONS(description = 'Jumlah dokumen SOP diperiksa dari sumber'),
  docs_new_or_updated INT64 NOT NULL OPTIONS(description = 'Jumlah dokumen dengan chunk baru/berubah'),
  docs_deprecated INT64 NOT NULL OPTIONS(description = 'Jumlah dokumen ditandai Tidak Berlaku (soft-delete)'),
  chunks_merged INT64 NOT NULL OPTIONS(description = 'Jumlah chunk yang di-MERGE ke tabel utama'),
  circuit_breaker_triggered BOOL NOT NULL OPTIONS(description = 'True jika soft-delete dibatalkan oleh circuit breaker'),
  status STRING NOT NULL OPTIONS(description = 'SUCCESS, NO_CHANGES, SKIPPED_CIRCUIT_BREAKER, atau FAILED'),
  error_message STRING OPTIONS(description = 'Pesan error jika eksekusi gagal')
)
OPTIONS (
  description = 'Riwayat audit eksekusi sinkronisasi SOP Kemenkum'
);

-- SEARCH INDEX untuk pencarian leksikal/kata kunci (kode SOP, aplikasi, formulir, regulasi, SLA)
CREATE SEARCH INDEX IF NOT EXISTS `idx_{TABLE}_search`
ON `{PROJECT_ID}.{DATASET}.{TABLE}` (
  judul_sop,
  nomor_sop,
  content,
  section_heading,
  kanwil,
  unit_kerja
);

-- VECTOR INDEX untuk pencarian semantik skala besar.
-- Catatan: BigQuery mewajibkan minimal ~5.000 baris untuk membuat VECTOR INDEX (IVF/TreeAH).
-- Untuk dataset kecil (misalnya 10 dokumen SOP), query VECTOR_SEARCH otomatis menggunakan
-- exact brute-force search (options => '{"use_brute_force": true}').
-- Aktifkan pernyataan di bawah saat jumlah baris >= 5.000:
--
-- CREATE VECTOR INDEX IF NOT EXISTS `idx_{TABLE}_vector`
-- ON `{PROJECT_ID}.{DATASET}.{TABLE}` (embedding)
-- OPTIONS (
--   index_type = 'IVF',
--   distance_type = 'COSINE'
-- );
