# Third-Party Notices

GEO Content Workbench Community Edition (`v0.1.0`) is licensed under the **Apache License, Version 2.0** (`Copyright 2026 yanyuxiao`).

## Distribution Scope

This repository distributes **source code, lockfiles, and Dockerfiles only**. It does not bundle or redistribute third-party Python/npm binaries or Debian/Alpine OS layers. When operators run `docker compose up --build`, Docker pulls official upstream base images (`python:3.12-slim`, `node:22-alpine3.24`, `nginx:1.31.10-alpine3.24`) and installs locked third-party dependencies directly from PyPI and npm under their respective upstream licenses.

## Locked Dependency Manifests

- `backend/requirements.lock.txt` (SHA-256: `07e5339ecc05dd009636984e2d615db1059814a198f7f630ef0db87011d4b83a`)
- `geo-engine/requirements.lock.txt` (SHA-256: `9e16ff38fab44dad3d0fc3a9bf5ef80ed1556d95d006a8136e49050aac174caa`)
- `frontend/package-lock.json` (SHA-256: `03328fcee192ff23442212807861fa2721baec075efeca62622cfaf2487ff8ed`)

## Copyleft / Reciprocal Application Dependencies Highlight

Across all 436 locked application dependency versions (144 PyPI + 292 npm), there are **0 GPL/AGPL/proprietary** packages and **0 copyleft npm packages**. The 5 reciprocal/weak-copyleft Python packages installed at build time are:

| Ecosystem | Package | Version | License | Service | Notes |
|---|---|---|---|---|---|
| PyPI | `chardet` | `5.2.0` | `LGPL-2.1` (`LGPL-2.0-or-later`) | `control` | Unmodified dynamically imported Python library. |
| PyPI | `certifi` | `2026.11.20` | `MPL-2.0` | `control`, `geo-api` | Unmodified Mozilla CA certificate bundle. |
| PyPI | `tqdm` | `4.70.1` | `MPL-2.0 AND MIT` | `control` | Unmodified progress utility library. |
| PyPI | `orjson` | `3.13.0` | `MPL-2.0 AND (Apache-2.0 OR MIT)` | `control` | Unmodified JSON library. |
| PyPI | `meteorjson` | `3.13.0` | `MPL-2.0 AND (Apache-2.0 OR MIT)` | `control` | Unmodified JSON library. |

## 1. Python Dependencies (144 locked versions)

| Package | Version | License |
|---|---|---|
| `aiohappyeyeballs` | `2.7.1` | Python Software Foundation License |
| `aiohttp` | `3.14.5` | Apache-2.0 AND MIT |
| `aiohttp-retry` | `2.9.1` | MIT License |
| `aiosignal` | `1.4.0` | Apache Software License |
| `annotated-doc` | `0.0.7` | MIT |
| `annotated-types` | `0.8.0` | MIT |
| `anyio` | `4.16.0` | MIT |
| `asgiref` | `3.13.0` | BSD-3-Clause |
| `attrs` | `26.1.0` | MIT |
| `backoff` | `2.2.1` | MIT License |
| `bcrypt` | `5.1.0` | Apache-2.0 |
| `build` | `1.6.1` | MIT |
| `certifi` | `2026.11.20` | Mozilla Public License 2.0 (MPL 2.0) |
| `cffi` | `2.1.1` | MIT-0 |
| `chardet` | `5.2.0` | GNU Lesser General Public License v2 or later (LGPLv2+) |
| `charset-normalizer` | `3.5.3` | MIT |
| `chroma-hnswlib` | `0.7.6` | Apache-2.0 |
| `chromadb` | `0.6.3` | Apache Software License |
| `click` | `8.5.1` | BSD-3-Clause |
| `colorama` | `0.4.6` | BSD License |
| `cryptography` | `50.0.2` | Apache-2.0 OR BSD-3-Clause |
| `distro` | `1.9.0` | Apache Software License |
| `durationpy` | `0.12` | MIT |
| `et-xmlfile` | `2.0.0` | MIT License |
| `fastapi` | `0.139.0` | MIT |
| `fastapi` | `0.168.0` | MIT |
| `filelock` | `4.5.3` | MIT |
| `flatbuffers` | `26.12.11` | Apache 2.0 |
| `frozenlist` | `1.8.0` | Apache-2.0 |
| `fsspec` | `2026.9.0` | BSD-3-Clause |
| `googleapis-common-protos` | `1.76.0` | Apache-2.0 |
| `grpcio` | `1.86.0` | Apache-2.0 |
| `h11` | `0.16.0` | MIT License |
| `hf-xet` | `1.8.2` | Apache-2.0 |
| `httpcore` | `1.0.9` | BSD-3-Clause |
| `httpcore2` | `2.18.1` | BSD-3-Clause |
| `httptools` | `0.9.0` | MIT |
| `httpx` | `0.28.1` | BSD License |
| `httpx` | `0.29.0` | BSD-3-Clause |
| `httpx-sse` | `0.4.3` | MIT |
| `httpx2` | `2.18.1` | BSD-3-Clause |
| `httpx2-jsfetch` | `1.0` | BSD-3-Clause |
| `huggingface-hub` | `2.7.0` | Apache Software License |
| `idna` | `3.22` | BSD-3-Clause |
| `importlib-resources` | `7.1.0` | Apache-2.0 |
| `jiter` | `0.19.0` | MIT |
| `jsonpatch` | `1.48` | BSD-3-Clause |
| `jsonpointer` | `3.12` | BSD-3-Clause |
| `jsonschema` | `4.26.0` | MIT |
| `jsonschema-specifications` | `2025.9.1` | MIT |
| `kubernetes` | `37.0.3` | Apache-2.0 |
| `langchain-classic` | `1.1.0` | MIT License |
| `langchain-community` | `0.4.2` | MIT |
| `langchain-core` | `1.9.4` | MIT License |
| `langchain-protocol` | `0.0.22` | MIT License |
| `langchain-text-splitters` | `1.2.0` | MIT License |
| `langsmith` | `0.16.12` | MIT |
| `lxml` | `6.2.1` | BSD-3-Clause |
| `markdown-it-py` | `4.3.0` | MIT License |
| `mcp` | `1.30.0` | MIT License |
| `mdurl` | `0.1.2` | MIT License |
| `meteorjson` | `3.13.0` | MPL-2.0 AND (Apache-2.0 OR MIT) |
| `mmh3` | `5.3.2` | MIT License |
| `multidict` | `7.2.1` | Apache-2.0 |
| `numpy` | `2.4.6` | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 |
| `numpy` | `2.5.5` | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 |
| `oauthlib` | `4.0.1` | BSD-3-Clause |
| `onnxruntime` | `1.32.0` | MIT License |
| `openai` | `2.54.0` | Apache Software License |
| `openpyxl` | `3.1.5` | MIT License |
| `opentelemetry-api` | `1.46.1` | Apache-2.0 |
| `opentelemetry-exporter-otlp-common` | `0.67b1` | Apache-2.0 |
| `opentelemetry-exporter-otlp-proto-common` | `1.46.1` | Apache-2.0 |
| `opentelemetry-exporter-otlp-proto-grpc` | `1.46.1` | Apache-2.0 |
| `opentelemetry-instrumentation` | `0.67b1` | Apache-2.0 |
| `opentelemetry-instrumentation-asgi` | `0.67b1` | Apache-2.0 |
| `opentelemetry-instrumentation-fastapi` | `0.67b1` | Apache-2.0 |
| `opentelemetry-proto` | `1.46.1` | Apache-2.0 |
| `opentelemetry-sdk` | `1.46.1` | Apache-2.0 |
| `opentelemetry-semantic-conventions` | `0.67b1` | Apache-2.0 |
| `opentelemetry-util-http` | `0.67b1` | Apache-2.0 |
| `orjson` | `3.13.0` | MPL-2.0 AND (Apache-2.0 OR MIT) |
| `overrides` | `7.7.0` | Apache License, Version 2.0 |
| `packaging` | `26.4` | Apache-2.0 OR BSD-2-Clause |
| `pandas` | `2.3.3` | BSD License |
| `pdfminer-six` | `20260107` | MIT |
| `pdfplumber` | `0.11.10` | MIT License |
| `pillow` | `13.0.0` | MIT-CMU |
| `posthog` | `5.4.0` | MIT License |
| `propcache` | `0.5.4` | Apache-2.0 |
| `protobuf` | `7.37.0` | BSD-3-Clause |
| `psutil` | `7.2.2` | BSD-3-Clause |
| `pycparser` | `3.12` | BSD-3-Clause |
| `pydantic` | `2.14.4` | MIT |
| `pydantic-core` | `2.50.5` | MIT |
| `pydantic-settings` | `2.16.4` | MIT |
| `pygments` | `2.21.0` | BSD-2-Clause |
| `pyjwt` | `2.15.1` | MIT |
| `pypdfium2` | `5.15.2` | BSD-3-Clause, Apache-2.0, dependency licenses |
| `pypika` | `0.51.1` | Apache Software License |
| `pyproject-hooks` | `1.3.3` | MIT |
| `python-dateutil` | `4.0.0` | BSD-3-Clause |
| `python-docx` | `1.2.0` | MIT License |
| `python-dotenv` | `1.2.4` | BSD-3-Clause |
| `python-multipart` | `0.0.34` | Apache-2.0 |
| `pytz` | `2026.6` | MIT License |
| `pywin32` | `312` | Python Software Foundation License |
| `pyyaml` | `6.0.4` | MIT License |
| `referencing` | `0.37.0` | MIT |
| `requests` | `2.34.2` | Apache Software License |
| `requests-oauthlib` | `2.0.0` | BSD License |
| `requests-toolbelt` | `1.0.0` | Apache Software License |
| `rich` | `15.0.0` | MIT License |
| `rpds-py` | `2026.9.1` | MIT |
| `send2trash` | `1.8.3` | BSD License |
| `shellingham` | `1.5.4` | ISC License (ISCL) |
| `six` | `1.17.0` | MIT License |
| `sniffio` | `1.3.1` | Apache Software License ; MIT License |
| `sqlalchemy` | `2.1.10` | MIT |
| `sse-starlette` | `3.8.0` | BSD-3-Clause |
| `starlette` | `1.10.0` | BSD-3-Clause |
| `starlette` | `1.3.1` | BSD-3-Clause |
| `tabulate` | `0.10.0` | MIT |
| `tenacity` | `9.2.1` | Apache-2.0 |
| `tokenizers` | `0.23.3` | Apache Software License |
| `tqdm` | `4.70.1` | MPL-2.0 AND MIT |
| `truststore` | `0.10.5` | MIT |
| `typer` | `0.29.3` | MIT |
| `typing-extensions` | `4.16.0` | PSF-2.0 |
| `typing-inspection` | `0.4.5` | MIT |
| `tzdata` | `2026.6` | Apache-2.0 |
| `urllib3` | `2.8.0` | MIT |
| `uuid-utils` | `0.20.0` | BSD-3-Clause |
| `uvicorn` | `0.50.2` | BSD-3-Clause |
| `uvicorn` | `0.56.0` | BSD-3-Clause |
| `uvloop` | `0.24.0` | Apache Software License ; MIT License |
| `watchfiles` | `1.3.0` | MIT License |
| `websocket-client` | `1.9.2` | Apache-2.0 |
| `websockets` | `16.1.1` | BSD-3-Clause |
| `wrapt` | `2.5.2` | BSD-2-Clause |
| `xlrd` | `2.0.2` | BSD License |
| `xxhash` | `4.1.0` | BSD-2-Clause |
| `yarl` | `1.25.1` | Apache-2.0 |
| `zstandard` | `0.26.0` | BSD-3-Clause |

## 2. Node / npm Dependencies (292 locked versions in `frontend/package-lock.json`)

Build-only packages (TypeScript, Vite, UnoCSS, Rollup, esbuild, etc.) run inside the Node build stage and are not copied into the final Nginx runtime stage.

| Package | Version | License |
|---|---|---|
| `@ampproject/remapping` | `2.3.0` | Apache-2.0 |
| `@antfu/install-pkg` | `1.1.0` | MIT |
| `@antfu/utils` | `8.1.1` | MIT |
| `@babel/code-frame` | `7.29.7` | MIT |
| `@babel/compat-data` | `7.29.7` | MIT |
| `@babel/core` | `7.29.7` | MIT |
| `@babel/generator` | `7.29.7` | MIT |
| `@babel/helper-compilation-targets` | `7.29.7` | MIT |
| `@babel/helper-globals` | `7.29.7` | MIT |
| `@babel/helper-module-imports` | `7.29.7` | MIT |
| `@babel/helper-module-transforms` | `7.29.7` | MIT |
| `@babel/helper-plugin-utils` | `7.29.7` | MIT |
| `@babel/helper-string-parser` | `7.29.17` | MIT |
| `@babel/helper-validator-identifier` | `7.29.17` | MIT |
| `@babel/helper-validator-option` | `7.29.7` | MIT |
| `@babel/helpers` | `7.29.7` | MIT |
| `@babel/parser` | `7.29.19` | MIT |
| `@babel/plugin-transform-react-jsx-self` | `7.29.7` | MIT |
| `@babel/plugin-transform-react-jsx-source` | `7.29.7` | MIT |
| `@babel/template` | `7.29.7` | MIT |
| `@babel/traverse` | `7.29.7` | MIT |
| `@babel/types` | `7.29.18` | MIT |
| `@esbuild/aix-ppc64` | `0.25.12` | MIT |
| `@esbuild/aix-ppc64` | `0.28.2` | MIT |
| `@esbuild/android-arm` | `0.25.12` | MIT |
| `@esbuild/android-arm` | `0.28.2` | MIT |
| `@esbuild/android-arm64` | `0.25.12` | MIT |
| `@esbuild/android-arm64` | `0.28.2` | MIT |
| `@esbuild/android-x64` | `0.25.12` | MIT |
| `@esbuild/android-x64` | `0.28.2` | MIT |
| `@esbuild/darwin-arm64` | `0.25.12` | MIT |
| `@esbuild/darwin-arm64` | `0.28.2` | MIT |
| `@esbuild/darwin-x64` | `0.25.12` | MIT |
| `@esbuild/darwin-x64` | `0.28.2` | MIT |
| `@esbuild/freebsd-arm64` | `0.25.12` | MIT |
| `@esbuild/freebsd-arm64` | `0.28.2` | MIT |
| `@esbuild/freebsd-x64` | `0.25.12` | MIT |
| `@esbuild/freebsd-x64` | `0.28.2` | MIT |
| `@esbuild/linux-arm` | `0.25.12` | MIT |
| `@esbuild/linux-arm` | `0.28.2` | MIT |
| `@esbuild/linux-arm64` | `0.25.12` | MIT |
| `@esbuild/linux-arm64` | `0.28.2` | MIT |
| `@esbuild/linux-ia32` | `0.25.12` | MIT |
| `@esbuild/linux-ia32` | `0.28.2` | MIT |
| `@esbuild/linux-loong64` | `0.25.12` | MIT |
| `@esbuild/linux-loong64` | `0.28.2` | MIT |
| `@esbuild/linux-mips64el` | `0.25.12` | MIT |
| `@esbuild/linux-mips64el` | `0.28.2` | MIT |
| `@esbuild/linux-ppc64` | `0.25.12` | MIT |
| `@esbuild/linux-ppc64` | `0.28.2` | MIT |
| `@esbuild/linux-riscv64` | `0.25.12` | MIT |
| `@esbuild/linux-riscv64` | `0.28.2` | MIT |
| `@esbuild/linux-s390x` | `0.25.12` | MIT |
| `@esbuild/linux-s390x` | `0.28.2` | MIT |
| `@esbuild/linux-x64` | `0.25.12` | MIT |
| `@esbuild/linux-x64` | `0.28.2` | MIT |
| `@esbuild/netbsd-arm64` | `0.25.12` | MIT |
| `@esbuild/netbsd-arm64` | `0.28.2` | MIT |
| `@esbuild/netbsd-x64` | `0.25.12` | MIT |
| `@esbuild/netbsd-x64` | `0.28.2` | MIT |
| `@esbuild/openbsd-arm64` | `0.25.12` | MIT |
| `@esbuild/openbsd-arm64` | `0.28.2` | MIT |
| `@esbuild/openbsd-x64` | `0.25.12` | MIT |
| `@esbuild/openbsd-x64` | `0.28.2` | MIT |
| `@esbuild/openharmony-arm64` | `0.25.12` | MIT |
| `@esbuild/openharmony-arm64` | `0.28.2` | MIT |
| `@esbuild/sunos-x64` | `0.25.12` | MIT |
| `@esbuild/sunos-x64` | `0.28.2` | MIT |
| `@esbuild/win32-arm64` | `0.25.12` | MIT |
| `@esbuild/win32-arm64` | `0.28.2` | MIT |
| `@esbuild/win32-ia32` | `0.25.12` | MIT |
| `@esbuild/win32-ia32` | `0.28.2` | MIT |
| `@esbuild/win32-x64` | `0.25.12` | MIT |
| `@esbuild/win32-x64` | `0.28.2` | MIT |
| `@floating-ui/core` | `1.8.0` | MIT |
| `@floating-ui/dom` | `1.8.0` | MIT |
| `@floating-ui/react-dom` | `2.1.9` | MIT |
| `@floating-ui/utils` | `0.2.12` | MIT |
| `@iconify/types` | `2.0.0` | MIT |
| `@iconify/utils` | `2.3.0` | MIT |
| `@jridgewell/gen-mapping` | `0.3.13` | MIT |
| `@jridgewell/remapping` | `2.3.5` | MIT |
| `@jridgewell/resolve-uri` | `3.1.2` | MIT |
| `@jridgewell/sourcemap-codec` | `1.5.5` | MIT |
| `@jridgewell/trace-mapping` | `0.3.31` | MIT |
| `@polka/url` | `1.0.0-next.29` | MIT |
| `@radix-ui/primitive` | `1.1.7` | MIT |
| `@radix-ui/react-arrow` | `1.1.15` | MIT |
| `@radix-ui/react-collection` | `1.1.15` | MIT |
| `@radix-ui/react-compose-refs` | `1.1.5` | MIT |
| `@radix-ui/react-context` | `1.2.2` | MIT |
| `@radix-ui/react-dialog` | `1.1.23` | MIT |
| `@radix-ui/react-direction` | `1.1.4` | MIT |
| `@radix-ui/react-dismissable-layer` | `1.1.19` | MIT |
| `@radix-ui/react-dropdown-menu` | `2.1.24` | MIT |
| `@radix-ui/react-focus-guards` | `1.1.6` | MIT |
| `@radix-ui/react-focus-scope` | `1.1.16` | MIT |
| `@radix-ui/react-id` | `1.1.4` | MIT |
| `@radix-ui/react-menu` | `2.1.24` | MIT |
| `@radix-ui/react-popover` | `1.1.23` | MIT |
| `@radix-ui/react-popper` | `1.3.7` | MIT |
| `@radix-ui/react-portal` | `1.1.17` | MIT |
| `@radix-ui/react-presence` | `1.1.10` | MIT |
| `@radix-ui/react-primitive` | `2.1.10` | MIT |
| `@radix-ui/react-roving-focus` | `1.1.19` | MIT |
| `@radix-ui/react-slot` | `1.3.3` | MIT |
| `@radix-ui/react-tooltip` | `1.2.16` | MIT |
| `@radix-ui/react-use-callback-ref` | `1.1.4` | MIT |
| `@radix-ui/react-use-controllable-state` | `1.2.6` | MIT |
| `@radix-ui/react-use-effect-event` | `0.0.5` | MIT |
| `@radix-ui/react-use-is-hydrated` | `0.1.3` | MIT |
| `@radix-ui/react-use-layout-effect` | `1.1.4` | MIT |
| `@radix-ui/react-use-rect` | `1.1.4` | MIT |
| `@radix-ui/react-use-size` | `1.1.4` | MIT |
| `@radix-ui/react-visually-hidden` | `1.2.11` | MIT |
| `@radix-ui/rect` | `1.1.3` | MIT |
| `@rolldown/pluginutils` | `1.0.0-beta.27` | MIT |
| `@rollup/pluginutils` | `5.6.1` | MIT |
| `@rollup/rollup-android-arm-eabi` | `4.62.3` | MIT |
| `@rollup/rollup-android-arm64` | `4.62.3` | MIT |
| `@rollup/rollup-darwin-arm64` | `4.62.3` | MIT |
| `@rollup/rollup-darwin-x64` | `4.62.3` | MIT |
| `@rollup/rollup-freebsd-arm64` | `4.62.3` | MIT |
| `@rollup/rollup-freebsd-x64` | `4.62.3` | MIT |
| `@rollup/rollup-linux-arm-gnueabihf` | `4.62.3` | MIT |
| `@rollup/rollup-linux-arm-musleabihf` | `4.62.3` | MIT |
| `@rollup/rollup-linux-arm64-gnu` | `4.62.3` | MIT |
| `@rollup/rollup-linux-arm64-musl` | `4.62.3` | MIT |
| `@rollup/rollup-linux-loong64-gnu` | `4.62.3` | MIT |
| `@rollup/rollup-linux-loong64-musl` | `4.62.3` | MIT |
| `@rollup/rollup-linux-ppc64-gnu` | `4.62.3` | MIT |
| `@rollup/rollup-linux-ppc64-musl` | `4.62.3` | MIT |
| `@rollup/rollup-linux-riscv64-gnu` | `4.62.3` | MIT |
| `@rollup/rollup-linux-riscv64-musl` | `4.62.3` | MIT |
| `@rollup/rollup-linux-s390x-gnu` | `4.62.3` | MIT |
| `@rollup/rollup-linux-x64-gnu` | `4.62.3` | MIT |
| `@rollup/rollup-linux-x64-musl` | `4.62.3` | MIT |
| `@rollup/rollup-openbsd-x64` | `4.62.3` | MIT |
| `@rollup/rollup-openharmony-arm64` | `4.62.3` | MIT |
| `@rollup/rollup-win32-arm64-msvc` | `4.62.3` | MIT |
| `@rollup/rollup-win32-ia32-msvc` | `4.62.3` | MIT |
| `@rollup/rollup-win32-x64-gnu` | `4.62.3` | MIT |
| `@rollup/rollup-win32-x64-msvc` | `4.62.3` | MIT |
| `@types/babel__core` | `7.20.5` | MIT |
| `@types/babel__generator` | `7.27.0` | MIT |
| `@types/babel__template` | `7.4.4` | MIT |
| `@types/babel__traverse` | `7.28.0` | MIT |
| `@types/estree` | `1.0.9` | MIT |
| `@types/prop-types` | `15.7.15` | MIT |
| `@types/react` | `18.3.31` | MIT |
| `@types/react-dom` | `18.3.7` | MIT |
| `@unocss/astro` | `0.65.4` | MIT |
| `@unocss/cli` | `0.65.4` | MIT |
| `@unocss/config` | `0.65.4` | MIT |
| `@unocss/core` | `0.65.4` | MIT |
| `@unocss/extractor-arbitrary-variants` | `0.65.4` | MIT |
| `@unocss/inspector` | `0.65.4` | MIT |
| `@unocss/postcss` | `0.65.4` | MIT |
| `@unocss/preset-attributify` | `0.65.4` | MIT |
| `@unocss/preset-icons` | `0.65.4` | MIT |
| `@unocss/preset-mini` | `0.65.4` | MIT |
| `@unocss/preset-tagify` | `0.65.4` | MIT |
| `@unocss/preset-typography` | `0.65.4` | MIT |
| `@unocss/preset-uno` | `0.65.4` | MIT |
| `@unocss/preset-web-fonts` | `0.65.4` | MIT |
| `@unocss/preset-wind` | `0.65.4` | MIT |
| `@unocss/reset` | `0.65.4` | MIT |
| `@unocss/rule-utils` | `0.65.4` | MIT |
| `@unocss/transformer-attributify-jsx` | `0.65.4` | MIT |
| `@unocss/transformer-compile-class` | `0.65.4` | MIT |
| `@unocss/transformer-directives` | `0.65.4` | MIT |
| `@unocss/transformer-variant-group` | `0.65.4` | MIT |
| `@unocss/vite` | `0.65.4` | MIT |
| `@vitejs/plugin-react` | `4.7.0` | MIT |
| `@vue/compiler-core` | `3.5.47` | MIT |
| `@vue/compiler-dom` | `3.5.47` | MIT |
| `@vue/compiler-sfc` | `3.5.47` | MIT |
| `@vue/compiler-ssr` | `3.5.47` | MIT |
| `@vue/reactivity` | `3.5.47` | MIT |
| `@vue/runtime-core` | `3.5.47` | MIT |
| `@vue/runtime-dom` | `3.5.47` | MIT |
| `@vue/server-renderer` | `3.5.47` | MIT |
| `@vue/shared` | `3.5.47` | MIT |
| `acorn` | `8.19.2` | MIT |
| `anymatch` | `3.1.3` | ISC |
| `aria-hidden` | `1.2.6` | MIT |
| `baseline-browser-mapping` | `2.11.7` | Apache-2.0 |
| `binary-extensions` | `2.3.0` | MIT |
| `braces` | `3.0.3` | MIT |
| `browserslist` | `4.28.7` | MIT |
| `bundle-require` | `5.1.0` | MIT |
| `cac` | `6.7.14` | MIT |
| `caniuse-lite` | `1.0.30001806` | CC-BY-4.0 |
| `chokidar` | `3.6.0` | MIT |
| `clsx` | `2.1.1` | MIT |
| `colorette` | `2.0.20` | MIT |
| `confbox` | `0.1.8` | MIT |
| `confbox` | `0.3.2` | MIT |
| `consola` | `3.4.2` | MIT |
| `convert-source-map` | `2.0.0` | MIT |
| `css-tree` | `3.2.1` | MIT |
| `csstype` | `3.2.4` | MIT |
| `debug` | `4.4.3` | MIT |
| `defu` | `6.1.7` | MIT |
| `dequal` | `2.0.3` | MIT |
| `destr` | `2.0.5` | MIT |
| `detect-node-es` | `1.1.0` | MIT |
| `duplexer` | `0.1.2` | MIT |
| `electron-to-chromium` | `1.5.398` | ISC |
| `entities` | `7.0.1` | BSD-2-Clause |
| `esbuild` | `0.25.12` | MIT |
| `esbuild` | `0.28.2` | MIT |
| `escalade` | `3.2.0` | MIT |
| `estree-walker` | `2.0.2` | MIT |
| `exsolve` | `1.3.1` | MIT |
| `fdir` | `6.5.0` | MIT |
| `fill-range` | `7.1.1` | MIT |
| `fsevents` | `2.3.3` | MIT |
| `gensync` | `1.0.0-beta.2` | MIT |
| `get-nonce` | `1.0.1` | MIT |
| `glob-parent` | `5.1.2` | ISC |
| `globals` | `15.15.0` | MIT |
| `gzip-size` | `6.0.0` | MIT |
| `importx` | `0.5.2` | MIT |
| `is-binary-path` | `2.1.0` | MIT |
| `is-extglob` | `2.1.1` | MIT |
| `is-glob` | `4.0.3` | MIT |
| `is-number` | `7.0.0` | MIT |
| `jiti` | `2.7.0` | MIT |
| `js-tokens` | `4.0.0` | MIT |
| `jsesc` | `3.1.0` | MIT |
| `json5` | `2.2.3` | MIT |
| `kolorist` | `1.8.0` | MIT |
| `load-tsconfig` | `0.2.5` | MIT |
| `local-pkg` | `1.2.1` | MIT |
| `loose-envify` | `1.4.0` | MIT |
| `lru-cache` | `5.1.1` | ISC |
| `lucide-react` | `0.344.0` | ISC |
| `magic-string` | `0.30.21` | MIT |
| `mdn-data` | `2.27.1` | CC0-1.0 |
| `mlly` | `1.8.2` | MIT |
| `mrmime` | `2.0.1` | MIT |
| `ms` | `2.1.3` | MIT |
| `nanoid` | `3.3.20` | MIT |
| `node-fetch-native` | `1.6.7` | MIT |
| `node-releases` | `2.0.51` | MIT |
| `normalize-path` | `3.0.0` | MIT |
| `ofetch` | `1.5.1` | MIT |
| `package-manager-detector` | `1.10.0` | MIT |
| `pathe` | `1.1.2` | MIT |
| `pathe` | `2.0.3` | MIT |
| `perfect-debounce` | `1.0.0` | MIT |
| `picocolors` | `1.1.1` | ISC |
| `picomatch` | `2.3.2` | MIT |
| `picomatch` | `4.0.7` | MIT |
| `pkg-types` | `1.3.1` | MIT |
| `pkg-types` | `2.4.0` | MIT |
| `postcss` | `8.5.35` | MIT |
| `quansync` | `0.2.11` | MIT |
| `react` | `18.3.1` | MIT |
| `react-dom` | `18.3.1` | MIT |
| `react-refresh` | `0.17.0` | MIT |
| `react-remove-scroll` | `2.7.2` | MIT |
| `react-remove-scroll-bar` | `2.3.9` | MIT |
| `react-style-singleton` | `2.2.3` | MIT |
| `readdirp` | `3.6.0` | MIT |
| `rollup` | `4.62.3` | MIT |
| `scheduler` | `0.23.2` | MIT |
| `semver` | `6.3.2` | ISC |
| `sirv` | `3.0.2` | MIT |
| `sonner` | `2.0.7` | MIT |
| `source-map-js` | `1.3.0` | BSD-3-Clause |
| `swr` | `2.4.2` | MIT |
| `tailwind-merge` | `2.6.1` | MIT |
| `tinyexec` | `1.5.1` | MIT |
| `tinyglobby` | `0.2.17` | MIT |
| `to-regex-range` | `5.0.1` | MIT |
| `totalist` | `3.0.1` | MIT |
| `tslib` | `2.8.1` | 0BSD |
| `tsx` | `4.23.16` | MIT |
| `typescript` | `5.9.3` | Apache-2.0 |
| `ufo` | `1.6.4` | MIT |
| `unconfig` | `0.6.1` | MIT |
| `unocss` | `0.65.4` | MIT |
| `update-browserslist-db` | `1.2.3` | MIT |
| `use-callback-ref` | `1.3.3` | MIT |
| `use-sidecar` | `1.1.3` | MIT |
| `use-sync-external-store` | `1.6.0` | MIT |
| `vite` | `6.4.6` | MIT |
| `vue` | `3.5.47` | MIT |
| `vue-flow-layout` | `0.1.1` | MIT |
| `yallist` | `3.1.1` | ISC |
