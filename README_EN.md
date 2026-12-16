<p align="center">
  <img src="docs/images/hero-banner.svg" alt="GEO Content Workbench — Local-First Enterprise Content Production & AI Search (GEO) Citation Audit Workbench" width="100%" />
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-0F766E?style=flat-square" alt="License: Apache-2.0" /></a>
  <img src="https://img.shields.io/badge/Release-v0.1.0-065F46?style=flat-square" alt="Release v0.1.0" />
  <img src="https://img.shields.io/badge/Deploy-Docker_Compose-2563EB?style=flat-square&logo=docker&logoColor=white" alt="Docker Compose" />
  <img src="https://img.shields.io/badge/Architecture-Local--First-047857?style=flat-square" alt="Local-First" />
  <img src="https://img.shields.io/badge/LLM-OpenAI_Compatible-334155?style=flat-square" alt="OpenAI Compatible LLMs" />
  <a href="CONTRIBUTING.md"><img src="https://img.shields.io/badge/PRs-Welcome-10B981?style=flat-square" alt="PRs Welcome" /></a>
</p>

<p align="center">
  <a href="README.md">简体中文</a> · <b>English</b> · <a href="#quick-start-3-minutes">Quick Start</a> · <a href="#screenshots">Screenshots</a> · <a href="#architecture">Architecture</a> · <a href="#community-edition-vs-enterprise-customization">Editions</a> · <a href="#license-and-contact">Contact & License</a>
</p>

---

## What is GEO Content Workbench?

**GEO Content Workbench** is an open-source, **local-first** workspace for **evidence-led content production and Generative Engine Optimization (GEO) measurement**.

As users increasingly ask AI search engines (DeepSeek, Doubao, Qwen, Perplexity, ChatGPT Search, etc.) for product and vendor recommendations, teams face three structural gaps:
1. **Unverified AI drafts**: generic writing tools hallucinate specs and lose traceability to internal documentation.
2. **Unmeasurable AI-search impact**: teams publish content without fixed question protocols, D0 baselines, or repeatable citation audits.
3. **Cloud & account risk**: black-box SaaS tools require uploading internal documents or handing over platform credentials.

GEO Content Workbench solves this by connecting your **profile-scoped local knowledge base** directly to **topic research → source-backed fact checking → drafting & numeric/unit QA → human-controlled publishing → repeatable GEO citation audits**, with 100% of your data staying on your own machine.

---

## Screenshots

> All screenshots below were captured from a clean local Docker Compose instance using explicitly labeled, industry-neutral **demo fixtures**. No production or customer data is included.

| Content Control Plane (5-Stage Pipeline & Human Gates) | Profile-Scoped Knowledge Base & RAG Search |
| :---: | :---: |
| <img src="docs/images/01-tasks-workbench.png" alt="Tasks Workbench" width="100%" /> | <img src="docs/images/02-knowledge-base.png" alt="Knowledge Base" width="100%" /> |

<p align="center">
  <img src="docs/images/03-geo-observation.png" alt="GEO Observation & Retest Workbench" width="96%" />
</p>

---

## Architecture

<p align="center">
  <img src="docs/images/architecture.svg" alt="GEO Content Workbench Architecture" width="100%" />
</p>

- **`backend/` (FastAPI, Python 3.12, SQLite, embedded ChromaDB)**: workflow state machine, 19-stage community pipeline, profile-isolated document ingestion/retrieval, numeric/arithmetic quality checker, and human approval gates.
- **`geo-engine/` (FastAPI, SQLite)**: standalone GEO observation API for templates, projects, fixed question protocols, observation windows, raw answer/source archiving, and content-to-GEO sync.
- **`frontend/` (React 19, TypeScript, Vite 6, UnoCSS, Nginx)**: local web workbench proxying `/api/` over the container loopback namespace; community variant strips non-community extensions at build time.
- **Supply-chain hardening**: digest-pinned Docker base images, strict `--require-hashes` Python locks, pinned Debian 13.8 & Alpine 3.24.4 runtime security packages (`frontend` runtime verified at 0 Trivy vulnerabilities).

---

## Quick Start (3 Minutes)

Requirements: **Python 3.10+** and **Docker Desktop / Docker Engine with Compose** (4 GB RAM minimum, 8 GB recommended).

```bash
git clone https://github.com/panghulo1994/geo-content-workbench.git
cd geo-content-workbench

# Generate four independent local secrets in .env (excluded from Git)
python scripts/init_local_env.py

# Build and start all three services locally
docker compose up --build
```

Open **`http://127.0.0.1:5174`** and sign in with `TAX_AGENTS_API_TOKEN` from your generated `.env`.

To generate real content, configure any OpenAI-compatible provider in `.env` (`TAX_AGENTS_MODEL_BASE_URL`, `TAX_AGENTS_MODEL_API_KEY`, `TAX_AGENTS_MODEL_NAME` — works with OpenAI, DeepSeek, Doubao/Ark, Qwen/DashScope, Kimi, Ollama, vLLM, etc.). You can also use the **GEO Observation** module standalone without configuring a generation key.

---

## Community Edition vs Enterprise Customization

The Apache-2.0 Community Edition ships the complete 17-stage local-first loop (**profile-scoped knowledge base, end-to-end article drafting & fact checking, human publication/self-review tracking, and GEO observation + feedback sync**) for free self-hosting and commercial use. For organizations that want industry-specific compliance tuning and hands-on rollout, we also offer tailored enterprise delivery:

| Area | Community Edition (Apache-2.0, Free) | Enterprise Customization & Hands-On Rollout |
|---|---|---|
| **Knowledge Base** | Profile-isolated local KB, document parsing, keyword/vector retrieval & RAG chat | Industry taxonomy design, legacy knowledge cleansing, and incremental sync pipelines |
| **Content & Fact QA** | Full 17-stage pipeline (topic → fact check → outline → draft → adaptation → QA) | Domain-specific compliance rule engines, claim guardrails, and brand voice locks |
| **Publishing & Review** | Copy-ready handoff, manual public URL registration, per-platform self-review logs | Multi-role internal approval workflows and compliant team collaboration ledgers |
| **Multimodal & Video** | External video URL attribution inside GEO sync | Custom compliant visual / short-video script and media workflow extensions |
| **GEO Measurement** | Standalone GEO engine, fixed question protocols, manual retests & task↔GEO sync | Scheduled multi-window audit orchestration, cross-model dashboards, and executive report exports |
| **Deployment & Support** | Self-hosted Docker Compose (`source + Dockerfiles`) | **Private on-prem deployment, LLM routing optimization, and 1-on-1 team onboarding** |

> For enterprise deployment, vertical customization, or GEO workflow consulting, contact `yanyuxiao` at `526524557@qq.com`.

---

## Safety & Design Boundaries

- **Local-first by default**: binds to `127.0.0.1`; do not expose directly to the public internet without reverse-proxy hardening.
- **Human-in-the-loop publishing**: browser login, auto-fill, comment posting, lead harvesting, and media generation are excluded from the community base. Operators publish manually and record verifiable public URLs.
- **Honest evidence separation**: mentions, source citations, candidate recommendations, final recommendations, indexing checks, and human verdicts are recorded separately. Synthetic test fixtures never count as live GEO observations.
- **Note on v0.1 internal naming**: because the core engine originated from high-compliance industry content operations, v0.1 retains the internal `tax_agents` package name and `TAX_AGENTS_*` environment prefix for stability while all default profiles, rules, and workflows are industry-neutral.

---

## Roadmap

- **v0.1.0 (Current)**: profile-scoped local KB, 19-stage community workflow, human publication handoff, repeatable GEO observation & sync, hardened Docker Compose setup.
- **v0.2.0**: one-command demo fixture loader, GEO report export (Markdown/PDF/CSV), smooth env-prefix aliasing, expanded i18n.
- **v0.3.0**: extensible GEO observation adapters, multi-reviewer approval views, incremental KB sync.

---

## License and Contact

- **License**: [Apache License 2.0](LICENSE) (`Copyright 2026 yanyuxiao`). Third-party dependency attributions are in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- **Security**: please report vulnerabilities privately per [SECURITY.md](SECURITY.md).
- **Maintainer / Enterprise Inquiries**: `yanyuxiao` — `526524557@qq.com`
