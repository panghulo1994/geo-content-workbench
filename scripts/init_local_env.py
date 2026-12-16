from __future__ import annotations

from pathlib import Path
import secrets
import sys


ROOT = Path(__file__).resolve().parents[1]
DESTINATION = ROOT / ".env"


def main() -> int:
    if DESTINATION.exists():
        print("Refusing to overwrite existing .env", file=sys.stderr)
        return 1

    values = {
        "TAX_AGENTS_API_TOKEN": secrets.token_urlsafe(48),
        "TAX_AGENTS_MCP_API_TOKEN": secrets.token_urlsafe(48),
        "TAX_AGENTS_AUTHORITY_SECRET": secrets.token_urlsafe(48),
        "TAX_AGENTS_GEO_INTERNAL_TOKEN": secrets.token_urlsafe(48),
        "TAX_AGENTS_MODEL_BASE_URL": "https://api.openai.com/v1",
        "TAX_AGENTS_MODEL_API_KEY": "replace-with-your-provider-key",
        "TAX_AGENTS_MODEL_NAME": "gpt-4.1-mini",
    }
    body = "".join(f"{name}={value}\n" for name, value in values.items())
    DESTINATION.write_text(body, encoding="utf-8")
    print("Created .env with four independent local secrets.")
    print("Edit TAX_AGENTS_MODEL_API_KEY before making model requests.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
