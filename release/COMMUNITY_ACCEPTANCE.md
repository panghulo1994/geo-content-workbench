# Community Edition Scope and Acceptance

Current release state: **v0.1.0 Community Edition (Apache-2.0, source + Dockerfile release)**. Maintained by `yanyuxiao <526524557@qq.com>`. Distributed strictly as source code, lockfiles, and Dockerfiles (no prebuilt OCI container images are distributed in v0.1.0). The internal `tax_agents` / `TAX_AGENTS_*` namespace is retained in v0.1.0 for compatibility while all default profiles, knowledge bases, and workflows are industry-neutral.

## Capability Scope

| Capability | Community base | Acceptance evidence | Current state |
|---|---|---|---|
| Profile-scoped knowledge base | Include | Upload a synthetic reference, retrieve its passage, and prove a second profile cannot read it | Candidate 16 clean Compose smoke passed upload, indexing, retrieval, and profile-scoped listing/retrieval checks |
| Topic research | Include | Candidate topics identify audience need and source basis; no unsupported trend claims | Local targeted acceptance passed same-task topic research from a synthetic `.md` reference, with six candidates per slot and source linkage; all stage responses came from the deterministic offline fixture gateway |
| Fact checking | Include | Claims retain source URL, date, scope, and support status; unsupported claims stay unknown | Local targeted acceptance passed both-slot fact-pack schema and downstream approval using the synthetic supplied-material fixture; no live source lookup was run |
| Draft and platform adaptation | Include | Draft derives from approved facts; each channel version preserves claims and reports changes | Local targeted acceptance passed outline, draft, WeChat adaptation, and platform copy-contract checks with deterministic offline stage responses |
| Quality review and self-review | Include | Automated checks are distinguished from human approval; exact artifact revision is recorded | Local targeted acceptance passed same-task copy QA, completed three human record gates, and reached GEO event creation; outputs are explicitly synthetic, not model quality evidence |
| Manual publication handoff | Include | Approved copy is available to copy; operator records each platform, public URL, optional timezone-aware time, and evidence without browser login | Local targeted acceptance passed same-task copy QA, manual handoff, fixture publication identity, self-review, and GEO event generation. No external platform post occurred |
| Post-publication self-review | Include | Show the approved self-review by platform; operator records posted manually or not posted before data review | Candidate 16 same-task synthetic self-review record and Compose GEO action import passed; no external platform interaction was performed |
| GEO baseline and retest | Include | Same question and protocol can be repeated; report separates observations, citations, and missing data | Candidate 16 Compose smoke passed two synthetic manual observations; same-task publication/self-review import is tagged `test_fixture`. No real browser/model observation was run |
| Platform login, editor fill, comment send, auto-reply, lead acquisition | Exclude from base | No such action or platform account state is present in the base package | Browser start is unregistered, platform-fill/comment routes fail closed, and harvest is rejected; historical standard-mode source remains outside the approved community runtime |
| Fiscal production data and credentials | Exclude | Source package and test fixtures contain no production database, customer records, account state, or credentials | Candidate 16 uses a 254-file exact allowlist, blank `general` profile, synthetic fixtures, and automated private-IP/brand leak guard (`0` leaks); formal owner sign-off and clean-repo export remain open |

## Release Acceptance

| Gate | Required check | Evidence to record | Status |
|---|---|---|---|
| File scope | Build the release source tree only from approved allowlisted files; fail closed on unknown paths | Allowlist manifest, hashes, leak scan | Verified: exact allowlist (`release/community-files.txt`), `0` secrets, `0` private IP/brand leaks, `0` third-party copyright headers, exported via clean root commit |
| Source rights | Identify each source family, rightsholder, license, and public relicensing permission | Signed rights register | Owner-signed (`yanyuxiao`, 2026-12-16): sole ownership & Apache-2.0 authorization confirmed for all community release files; `tax_agents` namespace retained in v0.1.0 |
| Dependency notices | Resolve exact Python and Node package licenses for locked dependencies, then emit notices | Lockfile hashes plus `THIRD_PARTY_NOTICES.md` | Verified for **source + Dockerfile** distribution: 436/436 locked application dependency versions audited (`0` errors, `0` hash mismatches; 0 GPL/AGPL/proprietary; 1 LGPL-2.1 `chardet` + 4 MPL-2.0), documented in `THIRD_PARTY_NOTICES.md` |
| Application security | Review and resolve applicable CVEs in exact locked runtime dependencies and base images | Patched lock hashes, regression run and image scan | Verified on clean Docker Compose build with Trivy 0.77: `frontend` Alpine 3.24.4 **`0` total vulnerabilities**; `control` and `geo-api` have **0 `pip` vulns** (`pip==26.3.1` hash-verified) and 0 fixable application/OS High/Critical CVEs; remaining upstream-unfixed Debian OS / ChromaDB advisories triaged with embedded-only evidence. Backend suite passed 50/50; frontend suite passed 24/24 |
| Community workflow | Run knowledge → topic → fact check → draft → QA → manual publish record → self-review record → GEO retest | Synthetic end-to-end verification | Verified: offline synthetic task completed all seven fixture stages, content QA, manual handoff, synthetic publication/self-review records, and Compose GEO import |
| Isolation and security | Verify profile isolation, local-only defaults, no account state, no production endpoints, and browser-publish actions absent | Automated tests and leak scan | Verified: Compose security-boundary smoke, profile isolation, browser fail-closed, and automated allowlist leak-guard regression passed |
| Clean deployment | Build and start all services from a clean checkout and synthetic `.env` | Docker build/start/health verification | Verified: serial `--pull --no-cache` builds, fresh fixture volumes, three-service health, API/KB smoke, same-task offline workflow, both Python `pip check`, and pinned package verification passed |
| Public case study | Publish only synthetic or separately rights-cleared material with evidence labels | Case permission and source records | Excluded from v0.1.0 (only blank `general` profile and clearly labeled synthetic demo fixtures are included) |
| GitHub launch | Add license, notices, bilingual README, screenshots, issue/PR templates, and release tag | Public repository checklist | Ready for `v0.1.0` public release (`Apache-2.0`, `yanyuxiao <526524557@qq.com>`) |

## Operating Rules

- The community base is a single local-first workbench. Platform adapters remain outside the community edition.
- GEO web sampling remains in scope because it measures published pages; it is not a social-platform publishing adapter.
- A passing synthetic test or demo fixture does not establish production performance or a real GEO citation result.
- Prebuilt OCI container images are not distributed in `v0.1.0`; operators build locally via `docker compose up --build`.
