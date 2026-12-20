-- Template Query Hybrid Search (BigQuery SEARCH + VECTOR_SEARCH + Reciprocal Rank Fusion)
-- dengan Strict Metadata Filtering.
-- Semua parameter di-bind secara aman melalui bigquery.QueryJobConfig (cegah SQL injection).

WITH filtered AS (
  SELECT
    dokumen_id,
    nomor_sop,
    judul_sop,
    kanwil,
    unit_kerja,
    jenis_layanan,
    status,
    versi,
    tanggal_efektif,
    nama_pengesah,
    jabatan_pengesah,
    source_url,
    pdf_url,
    chunk_index,
    section_heading,
    content,
    embedding
  FROM `{PROJECT_ID}.{DATASET}.{TABLE}`
  WHERE
    (@status IS NULL OR LOWER(COALESCE(status, '')) = LOWER(@status))
    AND (@kanwil IS NULL OR CONTAINS_SUBSTR(LOWER(kanwil), LOWER(@kanwil)))
    AND (@unit_kerja IS NULL OR CONTAINS_SUBSTR(LOWER(unit_kerja), LOWER(@unit_kerja)))
),
lexical_hits AS (
  SELECT
    dokumen_id,
    chunk_index,
    ROW_NUMBER() OVER (ORDER BY chunk_index ASC) AS lex_rank
  FROM filtered
  WHERE SEARCH(
    (judul_sop, nomor_sop, content, section_heading),
    @query
  )
  LIMIT @candidate_k
),
vector_hits AS (
  SELECT
    base.dokumen_id,
    base.chunk_index,
    distance,
    ROW_NUMBER() OVER (ORDER BY distance ASC) AS vec_rank
  FROM VECTOR_SEARCH(
    (SELECT * FROM filtered WHERE ARRAY_LENGTH(embedding) > 0),
    'embedding',
    (SELECT @query_embedding AS embedding),
    top_k => @candidate_k,
    distance_type => 'COSINE',
    options => '{"use_brute_force": true}'
  )
),
fused AS (
  SELECT
    COALESCE(l.dokumen_id, v.dokumen_id) AS dokumen_id,
    COALESCE(l.chunk_index, v.chunk_index) AS chunk_index,
    l.lex_rank,
    v.vec_rank,
    v.distance,
    (IF(l.lex_rank IS NOT NULL, 1.0 / (@rrf_k + l.lex_rank), 0.0)
     + IF(v.vec_rank IS NOT NULL, 1.0 / (@rrf_k + v.vec_rank), 0.0)) AS rrf_score
  FROM lexical_hits l
  FULL OUTER JOIN vector_hits v
    ON l.dokumen_id = v.dokumen_id
   AND l.chunk_index = v.chunk_index
)
SELECT
  f.dokumen_id,
  f.nomor_sop,
  f.judul_sop,
  f.kanwil,
  f.unit_kerja,
  f.jenis_layanan,
  f.status,
  f.versi,
  f.tanggal_efektif,
  f.nama_pengesah,
  f.jabatan_pengesah,
  f.source_url,
  f.pdf_url,
  f.chunk_index,
  f.section_heading,
  f.content,
  u.lex_rank,
  u.vec_rank,
  u.distance,
  u.rrf_score
FROM fused u
JOIN filtered f
  ON f.dokumen_id = u.dokumen_id
 AND f.chunk_index = u.chunk_index
ORDER BY u.rrf_score DESC
LIMIT @top_k;
