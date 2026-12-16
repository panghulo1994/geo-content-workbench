# Changelog

All notable changes to **GEO Content Workbench Community Edition** are documented in this file.

## [0.1.0] - 2026-12-16

### Added
- **Profile-scoped local knowledge base**: upload Markdown/document references, keyword/vector retrieval, and strict cross-profile isolation.
- **Evidence-led content workflow**: intake → topic research → fact check (with source URL, date, scope, and unresolved status) → outline → draft → platform adaptation → automated copy quality checks → human approval gates.
- **Human-controlled publication handoff**: copy-ready delivery package, manual public URL and timezone-aware publication time registration, and post-publication self-review recording without browser login or platform automation.
- **GEO observation & retest workbench**: fixed-question & model protocol tracking, raw answer & source preservation, D0 baseline separation, repeatable retest windows, and content-to-GEO evidence sync.
- **Reproducible Docker Compose stack**: pinned base-image digests, strict `--require-hashes` Python locks (`Pillow 13.0.0`, `pip 26.3.1`), pinned Debian 13.8 & Alpine 3.24.4 runtime security patches (`frontend` runtime image verified at 0 Trivy vulnerabilities).
- **Apache-2.0 open-source release package**: `LICENSE`, `THIRD_PARTY_NOTICES.md`, bilingual documentation (`README.md`, `README_EN.md`), `CONTRIBUTING.md`, and `SECURITY.md`.

### Fixed
- Fixed `CommunityLayout` viewport positioning (`relative`) so the Knowledge Base view never overlaps the top navigation bar.
- Scrubbed legacy internal comments/labels from release files and added automated allowlist leak-guard regression tests.
