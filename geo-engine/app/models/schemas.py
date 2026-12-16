from datetime import date
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

RecordKind = Literal[
    "fact",
    "question",
    "asset",
    "prompt",
    "content",
    "publish",
    "diagnostic",
    "metric",
    "action",
    "attribution",
]
RecordStatus = Literal[
    "draft",
    "ready",
    "queued",
    "running",
    "waiting_human",
    "completed",
    "failed",
    "stopped",
    "published",
    "archived",
    "stale",
]
ManualReview = Literal["pending", "confirmed", "rejected"]
HumanLevel = Literal["L1", "L2", "L3", "none"]
JobStatus = Literal[
    "draft",
    "queued",
    "leased",
    "running",
    "waiting_human",
    "completed",
    "failed",
    "stopped",
]
JobType = Literal["writing", "model_query", "publish", "data_collect", "custom", "attribution_analysis", "indexing_probe"]
PlatformType = Literal["media", "model"]
AuthStatus = Literal["pending", "authorized", "expired", "error"]


class TemplateField(BaseModel):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    label: str = Field(min_length=1, max_length=80)
    field_type: Literal["text", "number", "date", "url"] = "text"
    required: bool = True


class TestPolicy(BaseModel):
    default_max_questions: int = Field(default=1, ge=1, le=20)
    manual_review_required: bool = True


class TemplateCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    fact_fields: list[TemplateField] = Field(min_length=1, max_length=40)
    compliance_rules: list[str] = Field(default_factory=list, max_length=40)
    test_policy: TestPolicy = Field(default_factory=TestPolicy)


class TemplateUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    fact_fields: list[TemplateField] | None = Field(default=None, min_length=1, max_length=40)
    compliance_rules: list[str] | None = Field(default=None, max_length=40)
    test_policy: TestPolicy | None = None
    status: Literal["active", "disabled"] | None = None


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    template_id: str = Field(min_length=1, max_length=64)
    objective: str = Field(min_length=1, max_length=500)
    audience: str = Field(min_length=1, max_length=500)


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    objective: str | None = Field(default=None, min_length=1, max_length=500)
    audience: str | None = Field(default=None, min_length=1, max_length=500)
    status: Literal["active", "archived"] | None = None


class WorkspaceRecordCreate(BaseModel):
    kind: RecordKind
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=10000)
    status: RecordStatus = "draft"
    metadata: dict[str, Any] = Field(default_factory=dict, max_length=80)
    relations: list[int] = Field(default_factory=list, max_length=20)


class ContentBridgePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contract_version: Literal["content-geo.v1"]
    task_id: str = Field(
        min_length=1,
        max_length=200,
        pattern=r"^[A-Za-z0-9_.:-]+$",
    )
    generated_at: str = Field(min_length=10, max_length=40)
    content_hash: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    content_sources: list[dict[str, Any]] = Field(default_factory=list, max_length=50)
    approved_platform_content: dict[str, Any] = Field(default_factory=dict, max_length=20)
    platform_metrics: dict[str, Any]
    first_comment_package: dict[str, Any] = Field(default_factory=dict)
    data_records: list[dict[str, Any]] = Field(default_factory=list, max_length=200)
    confirmed: StrictBool = False
    preview_receipt: str = Field(default="", max_length=256)


class ContentSyncArtifact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_id: str = Field(
        min_length=1,
        max_length=240,
        pattern=r"^[A-Za-z0-9_.:-]+$",
    )
    artifact_type: str = Field(
        min_length=1,
        max_length=120,
        pattern=r"^[A-Za-z0-9_.:-]+$",
    )
    artifact_version: int = Field(ge=1)
    artifact_hash: str = Field(pattern=r"^[a-fA-F0-9]{64}$")


class ContentSyncRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_key: str = Field(
        min_length=1,
        max_length=240,
        pattern=r"^[A-Za-z0-9_.:-]+$",
    )
    previous_source_key: str = Field(
        default="",
        max_length=240,
        pattern=r"^[A-Za-z0-9_.:-]*$",
    )
    kind: RecordKind
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=10_000)
    status: RecordStatus = "ready"
    metadata: dict[str, Any] = Field(default_factory=dict, max_length=80)
    relation_source_keys: list[str] = Field(default_factory=list, max_length=20)

class ContentSyncEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contract_version: Literal["content-geo.sync.v1"]
    message_id: str = Field(
        min_length=1,
        max_length=240,
        pattern=r"^[A-Za-z0-9_.:-]+$",
    )
    event_type: Literal[
        "workspace.snapshot",
        "fact_pack.approved",
        "questions.approved",
        "content.approved",
        "publication.confirmed",
        "metrics.captured",
        "first_comment.verified",
    ]
    source_system: Literal["content-workbench"]
    source_task_id: str = Field(
        min_length=1,
        max_length=200,
        pattern=r"^[A-Za-z0-9_.:-]+$",
    )
    source_revision: int = Field(ge=1)
    source_execution_mode: Literal["real", "simulation", "test_fixture"]
    occurred_at: str = Field(min_length=10, max_length=40)
    artifact: ContentSyncArtifact
    records: list[ContentSyncRecord] = Field(min_length=1, max_length=100)
    confirmed: StrictBool = False
    preview_receipt: str = Field(default="", max_length=256)


class ContentBindingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_system: Literal["content-workbench"]


class RecordStatusUpdate(BaseModel):
    status: RecordStatus
    reason: str = Field(default="", max_length=1000)


class RecordEdit(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    body: str | None = Field(default=None, max_length=10000)
    metadata: dict[str, Any] | None = Field(default=None, max_length=80)
    relations: list[int] | None = Field(default=None, max_length=20)


class TestRunCreate(BaseModel):
    question_id: int = Field(gt=0)
    model_name: str = Field(min_length=1, max_length=120)
    max_questions: int | None = Field(default=None, ge=1, le=20)


class TestBatchCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    round_number: int = Field(ge=1, le=999)
    model_name: str = Field(min_length=1, max_length=120)
    question_ids: list[int] = Field(min_length=1, max_length=20)
    account_id: int | None = Field(default=None, gt=0)
    platform: str | None = Field(default=None, max_length=80)
    auto_queue: bool = False


class EvidenceSource(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    url: str = Field(pattern=r"^https?://", max_length=1000)


class DiagnosticOutcomes(BaseModel):
    query_succeeded: bool = False
    web_search_enabled: bool = False
    content_retrieved: bool = False
    cited_as_source: bool = False
    brand_mentioned: bool = False
    fact_accuracy: bool = False
    candidate_recommendation: bool = False
    final_recommendation: bool = False


class EvidenceUpdate(BaseModel):
    answer: str = Field(min_length=1, max_length=30000)
    sources: list[EvidenceSource] = Field(default_factory=list, max_length=50)
    outcomes: DiagnosticOutcomes = Field(default_factory=DiagnosticOutcomes)
    manual_review: ManualReview = "pending"
    human_level: HumanLevel = "none"
    exception_reason: str = Field(default="", max_length=1000)
    model_version: str = Field(default="", max_length=120)
    tested_at: str = Field(default="", max_length=40)
    evidence_reference: str = Field(default="", max_length=1000)


# --- Stage A Additions ---


class JobCreate(BaseModel):
    job_type: str = Field(min_length=1, max_length=80)
    target_id: int | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: int = Field(default=0, ge=-100, le=100)
    idempotency_key: str | None = Field(default=None, max_length=120)
    auto_dispatch: bool = False


class JobStatusUpdate(BaseModel):
    status: JobStatus
    reason: str = Field(default="", max_length=1000)
    error_reason: str = Field(default="", max_length=1000)
    result: dict[str, Any] | None = None


class JobStopRequest(BaseModel):
    reason: str = Field(default="人工停止", max_length=1000)


class JobLeaseRequest(BaseModel):
    worker_id: str = Field(min_length=1, max_length=120)
    timeout_seconds: int = Field(default=60, ge=10, le=3600)


class BrowserProfileCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    profile_dir: str = Field(default="", max_length=500)


class AccountCreate(BaseModel):
    platform_type: PlatformType
    platform: str = Field(min_length=1, max_length=80)
    account_name: str = Field(min_length=1, max_length=120)
    browser_profile_id: int | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class AccountStatusUpdate(BaseModel):
    auth_status: AuthStatus
    metadata: dict[str, Any] | None = None


























class KeywordCreate(BaseModel):
    brand_name: str = Field(min_length=1, max_length=120)
    industry_term: str = Field(default="", max_length=120)
    aliases: list[str] = Field(default_factory=list, max_length=20)
    notes: str = Field(default="", max_length=1000)


class KeywordUpdate(BaseModel):
    brand_name: str | None = Field(default=None, min_length=1, max_length=120)
    industry_term: str | None = Field(default=None, max_length=120)
    aliases: list[str] | None = Field(default=None, max_length=20)
    notes: str | None = Field(default=None, max_length=1000)


class KeywordIndexCreate(BaseModel):
    keyword: str = Field(min_length=1, max_length=120)


class KeywordExpandCreate(BaseModel):
    seed: str = Field(min_length=1, max_length=120)
    mode: str = Field(default="ai", max_length=20)
    count: int = Field(default=5, ge=3, le=30)
    terms: list[str] = Field(default_factory=list, max_length=50)
    persist_keywords: bool = False


class TitleExpandRequest(BaseModel):
    count: int = Field(default=5, ge=3, le=20)
    persist_questions: bool = False


class DiagnosisTaskCreate(BaseModel):
    keyword_id: int | None = None
    brand_name: str = Field(default="", max_length=120)
    industry_terms: list[str] = Field(default_factory=list, max_length=5)
    model_names: list[str] = Field(default_factory=lambda: ["deepseek", "doubao", "qwen"], max_length=8)
    include_suggestions: bool = False


























class IndexingCheckCreate(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    target_url: str = Field(min_length=1, max_length=1000)
    platform: str = Field(default="web", max_length=80)


class IndexingCheckReview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    confirmed: Literal[True]
    is_indexed: bool
    evidence_note: str = Field(min_length=1, max_length=4000)
    snippet: str | None = Field(default=None, max_length=4000)


class IndexingCheckReopenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    actor: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=1000)
    expected_reviewed_by: str = Field(max_length=120)
    expected_candidate_status: str = Field(max_length=60)
    expected_updated_at: str = Field(max_length=120)

    @field_validator("actor", "reason")
    @classmethod
    def validate_non_empty_trimmed(cls, v: str) -> str:
        trimmed = v.strip()
        if not trimmed:
            raise ValueError("字段去除空白字符后不能为空")
        return trimmed

class IndexingAuditResolve(BaseModel):
    """处理一条系统定版抽检：通过保留结论；不通过则重开为待复核。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    passed: bool
    note: str = Field(min_length=1, max_length=4000)


class ModelQueryTaskCreate(BaseModel):
    question_id: int = Field(gt=0)
    model_name: str = Field(min_length=1, max_length=120)
    account_id: int = Field(gt=0)
    round_number: int = Field(default=1, ge=1, le=999)
    is_web_search: bool = True
    batch_name: str = Field(default="受控模型测试", max_length=120)
    priority: int = Field(default=0, ge=-100, le=100)
    auto_dispatch: bool = False






# --- Content Package & Platform Variant ---


VALID_VARIANT_FORMATS = ("article", "image_text", "short_content", "video")
VALID_AI_DECLARATION = ("unset", "declared", "not_declared")
VALID_PACKAGE_REVIEW = ("draft", "pending", "approved", "rejected", "stale")
VALID_VARIANT_STATUS = ("draft", "ready", "stale", "published")












class RetestPlanCreate(BaseModel):
    publish_record_id: int = Field(gt=0)
    # D28 起是 2026-09-18 新口径（全部节点取 7 的倍数，观测点等距且落在发布日
    # 同一周几）；D30 保留是为了兼容存量计划，D56/D84 是「出现过命中信号才延长」
    # 的条件节点。默认值只给 D0/D7/D14/D28（30 天结论期）。
    intervals: list[Literal["D0", "D7", "D14", "D28", "D30", "D56", "D84"]] = Field(
        default_factory=lambda: ["D0", "D7", "D14", "D28"],
        min_length=1,
        max_length=7,
    )
    model_names: list[str] = Field(
        default_factory=lambda: ["doubao", "deepseek"],
        min_length=1,
        max_length=8,
    )
    account_ids: list[int] = Field(default_factory=list, max_length=8)
    question_id: int | None = Field(default=None, gt=0)
    auto_dispatch: bool = False


class RetestPlanBind(BaseModel):
    question_id: int = Field(gt=0)
    account_ids: list[int] = Field(min_length=1, max_length=8)


# --- Question Clusters, Campaigns, Indexing Probes & Reviews ---


IndexingMachineStatus = Literal["evidence_found", "evidence_not_found", "inconclusive", "conflict", "unprobed"]


class QuestionClusterGenerateRequest(BaseModel):
    keyword_id: int | None = None
    seed: str = Field(default="", max_length=500)
    brand_name: str = Field(default="", max_length=120)
    industry_term: str = Field(default="", max_length=120)
    target_models: list[str] | None = Field(default=None, max_length=10)
    count_per_variant: int = Field(default=2, ge=1, le=10)
    persist_records: bool = True


class QuestionClusterApproveRequest(BaseModel):
    approved_by: str = Field(default="human_operator", min_length=1, max_length=80)
    allow_partial: bool = False
    selected_record_ids: list[int] | None = None


class QuestionClusterDispatchRequest(BaseModel):
    target_models: list[str] | None = None
    dry_run: bool = False
    source_task_id: str | None = Field(default=None, min_length=1, max_length=200)
    publication_date: date | None = None
    publication_date_basis: Literal["task_artifact_and_publish_confirmation_same_day"] | None = None

class CampaignCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    cluster_id: str | None = Field(default=None, max_length=100)
    fixed_question_ids: list[int] = Field(default_factory=list, max_length=100)
    adaptive_question_ids: list[int] = Field(default_factory=list, max_length=100)
    target_models: list[str] = Field(default_factory=list, max_length=10)
    account_ids: list[int] = Field(default_factory=list, max_length=50)
    budget_queries: int = Field(default=50, ge=1, le=500)
    max_rounds: int = Field(default=3, ge=1, le=3)
    stop_rules: dict[str, Any] = Field(default_factory=dict)
    notes: str = Field(default="", max_length=2000)
    pillar: str | None = Field(default=None, max_length=64)


class QuestionReviewRequest(BaseModel):
    action: Literal["approve", "reject"]
    reviewer: str = Field(default="human_operator", max_length=80)


class CampaignBindRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    fixed_question_ids: list[int] = Field(min_length=1, max_length=100)
    account_ids: list[int] = Field(min_length=1, max_length=50)


class CampaignAdvanceRequest(BaseModel):
    round_limit: int = Field(default=1, ge=1, le=3)
    dry_run: bool = False


class IndexingProbeExecuteRequest(BaseModel):
    priority: int = Field(default=0, ge=-100, le=100)


class IndexingCheckBatchReviewItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    check_id: int = Field(gt=0)
    confirmed: Literal[True]
    is_indexed: bool
    evidence_note: str = Field(min_length=1, max_length=4000)
    snippet: str | None = Field(default=None, max_length=4000)


class IndexingCheckBatchReviewRequest(BaseModel):
    items: list[IndexingCheckBatchReviewItem] = Field(min_length=1, max_length=200)


class ModelQueryExecuteRequest(BaseModel):
    priority: int = Field(default=100, ge=-100, le=100)
