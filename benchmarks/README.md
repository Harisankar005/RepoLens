# RepoLens Benchmarks

This directory will house reproducible evaluation suites for indexing throughput, hybrid retrieval quality, and RAG citation accuracy starting in **Phase 2** and **Phase 3**.

> **Phase 1 Notice:** No benchmark numbers are reported here yet. RepoLens strictly prohibits fabricated or placeholder benchmark metrics.

## Planned Evaluation Suites

1. **AST Indexing Throughput (Phase 2):**
   - Wall-clock parse/chunk duration and memory footprint across small, medium, and large open-source repositories.
2. **Hybrid Retrieval Quality (Phase 3):**
   - Recall@k, MRR, and nDCG comparing lexical-only (`tsvector`/`pg_trgm`), dense-only (`pgvector`), and RRF hybrid retrieval on curated codebase Q&A pairs.
3. **Citation Faithfulness & Latency (Phase 3):**
   - Automated verification that every cited file path and line range exists in the indexed snapshot and supports the generated claim, alongside p50/p95 query latency.

## Structure

- `fixtures/`: Curated repository manifests and ground-truth evaluation datasets (added in Phase 2/3).
