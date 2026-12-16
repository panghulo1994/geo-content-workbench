"""AI 文档清洗/识别/质检模块。

使用知识库独立的 .env 配置 LLM 客户端，与主系统 model_gateway 并存。
"""

import json
import os
import re
from typing import Any

from dotenv import load_dotenv
from openai import AsyncOpenAI

from tax_agents.model_config import (
    ModelConfigValidationError,
    normalize_model_base_url,
)

from . import config as cfg

# 加载知识库自己的 .env
if cfg.ENV_FILE.exists():
    load_dotenv(str(cfg.ENV_FILE), override=True)

VALID_API_PLACEHOLDERS = {"your_api_key", "your_api_key_here", "填写你的真实 API Key"}


def get_llm_client() -> AsyncOpenAI:
    if cfg.ENV_FILE.exists():
        load_dotenv(str(cfg.ENV_FILE), override=True)
    api_key = os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY", "")
    if not api_key or api_key in VALID_API_PLACEHOLDERS:
        raise RuntimeError("尚未配置 LLM_API_KEY，无法执行 AI 处理")

    try:
        base_url = normalize_model_base_url(
            os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1"),
            field_name="LLM_BASE_URL",
        )
    except ModelConfigValidationError as exc:
        raise RuntimeError(f"LLM_BASE_URL 配置无效: {exc}") from exc

    # 显式设置环境变量，防止某些版本的 OpenAI SDK 报错
    os.environ["OPENAI_API_KEY"] = api_key
    return AsyncOpenAI(
        api_key=api_key,
        base_url=base_url,
    )


def compact_content(content: str, limit: int = 12000) -> str:
    if len(content) <= limit:
        return content
    head = content[: int(limit * 0.7)]
    tail = content[-int(limit * 0.3):]
    return f"{head}\n\n...（中间内容已截断，用于 AI 识别）...\n\n{tail}"


def parse_json_response(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)

    match = re.search(r"\{[\s\S]*\}", cleaned)
    if match:
        cleaned = match.group(0)

    try:
        result = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"AI 返回的 JSON 无法解析: {exc}") from exc

    if not isinstance(result, dict):
        raise RuntimeError("AI 返回结果不是 JSON 对象")
    return result


async def call_llm(messages: list[dict[str, str]], temperature: float = 0.2) -> str:
    client = get_llm_client()
    response = await client.chat.completions.create(
        model=os.getenv("LLM_MODEL", "deepseek-chat"),
        messages=messages,
        temperature=temperature,
    )
    return response.choices[0].message.content or ""


def normalize_target_dir(value: str) -> str:
    allowed_prefixes = (
        "industries/",
        "methods",
        "automation",
        "content-templates",
    )
    target = (value or "industries").replace("\\", "/").strip("/")
    if target == "industries" or target.startswith(allowed_prefixes):
        return target
    return "industries"


async def analyze_with_ai(
    content: str,
    filename: str,
    existing_docs: list[dict[str, str]] | None = None,
    preferred_industry: str | None = None,
) -> dict[str, Any]:
    existing_text = "\n".join(
        f"- {item.get('title') or item.get('filename')} | {item.get('path')} | {item.get('industry', '')}"
        for item in (existing_docs or [])[:80]
    )

    system_prompt = """你是知识库资料入库的 AI 分拣员。你的任务不是改写正文，而是判断这份资料是否值得进入知识库、适合哪个行业和目录、是否有风险。

必须只输出 JSON，不要输出 Markdown，不要添加解释文字。字段：
{
  "title": "",
  "industry": "企业产品服务 / AI科技 / 专业服务 / 其他",
  "type": "高频问答 / 单主题 / 政策 / 规则 / 案例 / 工具 / 选题 / 评测 / 其他",
  "source_level": "官方 / 权威 / 实操 / 未验证 / 内部整理",
  "risk_level": "low / medium / high",
  "confidence": "high / medium / low",
  "recommended_action": "process / needs_source / duplicate / skip / manual_review",
  "recommended_target_dir": "industries/ai-tools/topics",
  "recommended_filename": "",
  "summary": "",
  "reasons": [],
  "missing_fields": [],
  "possible_duplicates": [],
  "tags": []
}

目录只能从这些形态里选：industries/{general|ai-tools|professional-services}/{faq|topics|policies|cases|tools|content-ideas|evaluations}，或 methods / automation / content-templates / industries。
企业介绍、产品服务、客户问题和案例资料归入企业营销 general；只记录原文中的事实，不补充未经提供的行业结论。
如果用户手动指定行业分类，必须优先保持该行业，只允许细分 type、tags、risk_level、recommended_filename。
如果内容涉及法规、标准、产品安全或其他高影响结论且来源不明确，risk_level 至少 medium，recommended_action 优先 needs_source 或 manual_review。"""

    preferred_text = preferred_industry or "自动识别"

    user_prompt = f"""文件名：{filename}

用户手动指定行业：{preferred_text}

已有知识库相似候选：
{existing_text or "暂无"}

原始内容：
{compact_content(content)}
"""

    raw = await call_llm(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.1,
    )

    result = parse_json_response(raw)
    result["recommended_target_dir"] = normalize_target_dir(str(result.get("recommended_target_dir", "")))
    for key in ("reasons", "missing_fields", "possible_duplicates", "tags"):
        if not isinstance(result.get(key), list):
            result[key] = []
    return result


async def review_with_ai(content: str, filename: str, analysis: dict[str, Any] | None = None) -> dict[str, Any]:
    system_prompt = """你是知识库入库前的 AI 质检员。你要检查整理后的 Markdown 是否可以入库，并给出人工确认建议。

必须只输出 JSON，不要输出 Markdown，不要添加解释文字。字段：
{
  "decision": "ready / needs_review / needs_source / duplicate / skip",
  "quality_score": 0,
  "recommended_target_dir": "",
  "recommended_filename": "",
  "summary": "",
  "issues": [],
  "required_fixes": [],
  "index_keywords": [],
  "suggested_questions": [],
  "risk_notes": []
}

判断规则：
1. frontmatter 缺 title、industry、type、source_level、risk_level、confidence 时，不能 ready。
2. 合规、法律、金融类资料如果来源为空或来源等级不可靠，不能 ready。
3. 高风险内容没有未确认点或风险提醒，不能 ready。
4. 如果内容适合入库但需人工确认，decision 用 needs_review。
5. recommended_target_dir 必须给出可用目录。"""

    user_prompt = f"""文件名：{filename}

AI 识别结果：
{json.dumps(analysis or {}, ensure_ascii=False)}

整理后的 Markdown：
{compact_content(content, 16000)}
"""

    raw = await call_llm(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.1,
    )

    result = parse_json_response(raw)
    result["recommended_target_dir"] = normalize_target_dir(str(result.get("recommended_target_dir", "")))
    for key in ("issues", "required_fixes", "index_keywords", "suggested_questions", "risk_notes"):
        if not isinstance(result.get(key), list):
            result[key] = []
    try:
        result["quality_score"] = int(result.get("quality_score", 0))
    except (TypeError, ValueError):
        result["quality_score"] = 0
    return result


async def process_with_ai(content: str, filename: str, analysis: dict[str, Any] | None = None) -> str:
    get_llm_client()

    system_prompt = """你是一个专业的知识库内容整理助手。请将用户提供的原始文档内容整理为结构化的 Markdown 格式。

要求：
1. 必须在文档开头输出 YAML frontmatter，字段如下：
---
title: 标题
industry: 企业合规 / AI科技 / 金融 / 法律 / 其他
type: 高频问答 / 单主题 / 政策 / 规则 / 案例 / 工具 / 选题 / 评测
source_level: 官方 / 权威 / 实操 / 未验证 / 内部整理
source_url: ""
updated: 2026-07-07
status: draft
risk_level: low / medium / high
confidence: high / medium / low
tags: []
---
2. 无法判断的字段可以留空，但不要删除字段。
3. 提取文档的核心内容，去除无关信息。
4. 使用清晰的标题层级结构（# ## ###）。
5. 重要内容使用**加粗**标记。
6. 列表内容使用 - 格式。
7. 如果有数据表格，使用 Markdown 表格格式。
8. 在正文开头添加一个简短的内容摘要。
9. 保持专业性，不要改变原文的核心含义。
10. 高风险内容不要写成确定结论，必须保留未确认点。
11. 参考 AI 识别结果补齐行业、类型、来源等级、风险等级、标签和推荐标题。

输出格式：直接输出 Markdown 内容，不要添加额外说明。"""

    user_prompt = f"请整理以下文档内容（文件名：{filename}）。\n\nAI 识别结果：\n{json.dumps(analysis or {}, ensure_ascii=False)}\n\n原始内容：\n{content}"

    try:
        return await call_llm(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.3,
        )
    except Exception as e:
        raise RuntimeError(f"AI 整理失败: {str(e)}") from e
