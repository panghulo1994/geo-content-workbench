"""知识库子模块路径与配置。

默认使用本仓库 `data/knowledge`；部署时可通过 TAX_AGENTS_KB_ROOT 指定根目录。
"""

from ..data_paths import KB_ROOT, DOCS_DIR, DB_DIR

BACKEND_DIR = KB_ROOT / "backend"
UPLOADS_DIR = KB_ROOT / "uploads"
RAW_DIR = UPLOADS_DIR / "raw"
PROCESSED_DIR = UPLOADS_DIR / "processed"
META_FILE = UPLOADS_DIR / "metadata.json"
ENV_FILE = BACKEND_DIR / ".env"
FRONTEND_DIR = KB_ROOT / "frontend"
SITE_DIR = KB_ROOT / "site"

# 确保上传目录存在
RAW_DIR.mkdir(parents=True, exist_ok=True)
PROCESSED_DIR.mkdir(parents=True, exist_ok=True)
DOCS_DIR.mkdir(parents=True, exist_ok=True)
