import json
import sqlite3
from pathlib import Path
from app.db.connection import connect, ensure_column, utc_now


def apply_migrations(database_file: Path) -> None:
    with connect(database_file) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL,
                description TEXT NOT NULL
            )
            """
        )
        connection.commit()

        applied = {
            row["version"]
            for row in connection.execute("SELECT version FROM schema_migrations").fetchall()
        }

        if 1 not in applied:
            # Migration v1: Baseline tables
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS templates (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    fact_fields TEXT NOT NULL,
                    compliance_rules TEXT NOT NULL,
                    test_policy TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS projects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    template_id TEXT NOT NULL,
                    objective TEXT NOT NULL,
                    audience TEXT NOT NULL,
                    fact_fields TEXT NOT NULL,
                    compliance_rules TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS workspace_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    status TEXT NOT NULL,
                    metadata TEXT NOT NULL,
                    relations TEXT NOT NULL DEFAULT '[]',
                    version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT '',
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                )
                """
            )
            ensure_column(connection, "workspace_records", "relations", "TEXT NOT NULL DEFAULT '[]'")
            ensure_column(connection, "workspace_records", "version", "INTEGER NOT NULL DEFAULT 1")
            ensure_column(connection, "workspace_records", "created_at", "TEXT NOT NULL DEFAULT ''")

            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (1, utc_now(), "Baseline schema: templates, projects, workspace_records"),
            )
            connection.commit()

        if 2 not in applied:
            # Migration v2: Stage A additions (Jobs, BrowserProfiles, Accounts, Assets, KnowledgeEntries, WritingInstructions, Projects & Templates enhancements)
            ensure_column(connection, "projects", "status", "TEXT NOT NULL DEFAULT 'active'")
            ensure_column(connection, "projects", "version", "INTEGER NOT NULL DEFAULT 1")
            ensure_column(connection, "projects", "updated_at", "TEXT NOT NULL DEFAULT ''")

            ensure_column(connection, "templates", "status", "TEXT NOT NULL DEFAULT 'active'")
            ensure_column(connection, "templates", "version", "INTEGER NOT NULL DEFAULT 1")
            ensure_column(connection, "templates", "updated_at", "TEXT NOT NULL DEFAULT ''")

            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    job_type TEXT NOT NULL,
                    target_id INTEGER DEFAULT NULL,
                    payload TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'draft',
                    priority INTEGER NOT NULL DEFAULT 0,
                    idempotency_key TEXT DEFAULT NULL,
                    lease_token TEXT DEFAULT NULL,
                    leased_at TEXT DEFAULT NULL,
                    heartbeat_at TEXT DEFAULT NULL,
                    error_reason TEXT NOT NULL DEFAULT '',
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    max_retries INTEGER NOT NULL DEFAULT 3,
                    result TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                )
                """
            )

            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS job_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id INTEGER NOT NULL,
                    event TEXT NOT NULL,
                    from_status TEXT DEFAULT NULL,
                    to_status TEXT DEFAULT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    details TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES jobs(id)
                )
                """
            )

            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS browser_profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    profile_dir TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )

            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    platform_type TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    account_name TEXT NOT NULL,
                    auth_status TEXT NOT NULL DEFAULT 'pending',
                    browser_profile_id INTEGER DEFAULT NULL,
                    last_verified_at TEXT NOT NULL DEFAULT '',
                    metadata TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id),
                    FOREIGN KEY(browser_profile_id) REFERENCES browser_profiles(id)
                )
                """
            )

            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS assets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    mime_type TEXT NOT NULL,
                    asset_type TEXT NOT NULL,
                    folder TEXT NOT NULL DEFAULT 'default',
                    tags TEXT NOT NULL DEFAULT '[]',
                    version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                )
                """
            )

            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS knowledge_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    category TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    source_url TEXT NOT NULL DEFAULT '',
                    verification_status TEXT NOT NULL DEFAULT 'pending',
                    version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                )
                """
            )

            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS writing_instructions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    instruction_type TEXT NOT NULL,
                    prompt_template TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                )
                """
            )

            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (2, utc_now(), "Stage A schema: jobs, job_events, browser_profiles, accounts, assets, knowledge_entries, writing_instructions"),
            )
            connection.commit()


        if 3 not in applied:
            # Migration v3: execution_mode isolation & state machine hardening
            ensure_column(connection, "jobs", "execution_mode", "TEXT NOT NULL DEFAULT 'real'")
            ensure_column(connection, "workspace_records", "execution_mode", "TEXT NOT NULL DEFAULT 'real'")

            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (3, utc_now(), "Add execution_mode to jobs and workspace_records"),
            )
            connection.commit()

        if 4 not in applied:
            # Migration v4: P0-08 — file_hash column for asset integrity tracking
            ensure_column(connection, "assets", "file_hash", "TEXT NOT NULL DEFAULT ''")

            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (4, utc_now(), "Add file_hash to assets for integrity verification"),
            )
            connection.commit()

        if 5 not in applied:
            # Migration v5: content_packages, platform_variants, execution_artifacts
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS content_packages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    content_id INTEGER NOT NULL,
                    content_version INTEGER NOT NULL DEFAULT 1,
                    fact_snapshot_id INTEGER DEFAULT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    cover_asset_id INTEGER DEFAULT NULL,
                    media_asset_ids TEXT NOT NULL DEFAULT '[]',
                    source_urls TEXT NOT NULL DEFAULT '[]',
                    content_origin TEXT NOT NULL DEFAULT 'human_original',
                    review_status TEXT NOT NULL DEFAULT 'draft',
                    reviewer TEXT NOT NULL DEFAULT '',
                    reviewed_at TEXT NOT NULL DEFAULT '',
                    frozen_at TEXT NOT NULL DEFAULT '',
                    version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id),
                    FOREIGN KEY(content_id) REFERENCES workspace_records(id),
                    FOREIGN KEY(cover_asset_id) REFERENCES assets(id)
                )
                """
            )

            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS platform_variants (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    content_package_id INTEGER NOT NULL,
                    platform TEXT NOT NULL,
                    format TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    tags TEXT NOT NULL DEFAULT '[]',
                    cover_asset_id INTEGER DEFAULT NULL,
                    media_asset_ids TEXT NOT NULL DEFAULT '[]',
                    ai_declaration_choice TEXT NOT NULL DEFAULT 'unset',
                    publish_options TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'draft',
                    version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(content_package_id) REFERENCES content_packages(id),
                    FOREIGN KEY(cover_asset_id) REFERENCES assets(id)
                )
                """
            )

            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS execution_artifacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id INTEGER NOT NULL,
                    artifact_type TEXT NOT NULL,
                    value TEXT NOT NULL,
                    mime_type TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES jobs(id)
                )
                """
            )

            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (5, utc_now(), "Content packages, platform variants, execution artifacts"),
            )
            connection.commit()

        if 6 not in applied:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS keywords (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    brand_name TEXT NOT NULL,
                    industry_term TEXT NOT NULL DEFAULT '',
                    aliases TEXT NOT NULL DEFAULT '[]',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS diagnosis_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    keyword_id INTEGER DEFAULT NULL,
                    brand_name TEXT NOT NULL,
                    industry_terms TEXT NOT NULL DEFAULT '[]',
                    model_names TEXT NOT NULL DEFAULT '[]',
                    include_suggestions INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'draft',
                    visibility_score REAL NOT NULL DEFAULT 0,
                    report_summary TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id),
                    FOREIGN KEY(keyword_id) REFERENCES keywords(id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS diagnosis_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    model_name TEXT NOT NULL,
                    question TEXT NOT NULL,
                    answer TEXT NOT NULL DEFAULT '',
                    sources TEXT NOT NULL DEFAULT '[]',
                    outcomes TEXT NOT NULL DEFAULT '{}',
                    visibility_score REAL NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(task_id) REFERENCES diagnosis_tasks(id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS indexing_checks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    target_url TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT 'web',
                    is_indexed INTEGER NOT NULL DEFAULT 0,
                    snippet TEXT NOT NULL DEFAULT '',
                    evidence_note TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'draft',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                )
                """
            )
            ensure_column(connection, "writing_instructions", "is_system", "INTEGER NOT NULL DEFAULT 0")
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (6, utc_now(), "Keywords, diagnosis, indexing, system writing instructions"),
            )
            connection.commit()

        if 7 not in applied:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS media_outlets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    channel_type TEXT NOT NULL,
                    name TEXT NOT NULL,
                    site_url TEXT NOT NULL DEFAULT '',
                    contact TEXT NOT NULL DEFAULT '',
                    requirements TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS media_submissions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    outlet_id INTEGER NOT NULL,
                    content_package_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'draft',
                    submitted_at TEXT NOT NULL DEFAULT '',
                    published_url TEXT NOT NULL DEFAULT '',
                    published_id TEXT NOT NULL DEFAULT '',
                    indexing_check_id INTEGER DEFAULT NULL,
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id),
                    FOREIGN KEY(outlet_id) REFERENCES media_outlets(id),
                    FOREIGN KEY(content_package_id) REFERENCES content_packages(id)
                )
                """
            )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (7, utc_now(), "Media outlets and submission ledger"),
            )
            connection.commit()

        if 8 not in applied:
            ensure_column(connection, "media_outlets", "industry", "TEXT NOT NULL DEFAULT ''")
            ensure_column(connection, "media_outlets", "region", "TEXT NOT NULL DEFAULT ''")
            ensure_column(connection, "media_outlets", "weight", "INTEGER NOT NULL DEFAULT 0")
            ensure_column(connection, "media_outlets", "price", "TEXT NOT NULL DEFAULT ''")
            ensure_column(connection, "media_outlets", "inclusion_note", "TEXT NOT NULL DEFAULT ''")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS media_collections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    channel_type TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS media_collection_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    collection_id INTEGER NOT NULL,
                    outlet_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(collection_id, outlet_id),
                    FOREIGN KEY(collection_id) REFERENCES media_collections(id),
                    FOREIGN KEY(outlet_id) REFERENCES media_outlets(id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS media_contacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    phone TEXT NOT NULL DEFAULT '',
                    wechat TEXT NOT NULL DEFAULT '',
                    email TEXT NOT NULL DEFAULT '',
                    company TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                )
                """
            )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (8, utc_now(), "Media catalog fields, collections, contacts"),
            )
            connection.commit()

        if 9 not in applied:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS article_categories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                )
                """
            )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (9, utc_now(), "Article categories"),
            )
            connection.commit()

        if 10 not in applied:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS sites (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    site_url TEXT NOT NULL,
                    cms_note TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS seo_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    site_id INTEGER NOT NULL,
                    content_package_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'draft',
                    published_url TEXT NOT NULL DEFAULT '',
                    indexing_check_id INTEGER DEFAULT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id),
                    FOREIGN KEY(site_id) REFERENCES sites(id),
                    FOREIGN KEY(content_package_id) REFERENCES content_packages(id)
                )
                """
            )
            ensure_column(connection, "indexing_checks", "screenshot_path", "TEXT NOT NULL DEFAULT ''")
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (10, utc_now(), "Sites, SEO tasks, indexing screenshot path"),
            )
            connection.commit()

        if 11 not in applied:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS keyword_index_queries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    keyword TEXT NOT NULL,
                    search_index INTEGER NOT NULL DEFAULT 0,
                    competition TEXT NOT NULL DEFAULT 'medium',
                    suggestion TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS keyword_expands (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    seed TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    terms TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                )
                """
            )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (11, utc_now(), "Keyword index and expand tools"),
            )
            connection.commit()

        if 12 not in applied:
            ensure_column(connection, "jobs", "scheduled_at", "TEXT NOT NULL DEFAULT ''")
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (12, utc_now(), "Scheduled publish support for jobs"),
            )
            connection.commit()

        if 13 not in applied:
            ensure_column(connection, "jobs", "safety_seal", "TEXT NOT NULL DEFAULT 'unsealed'")
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (13, utc_now(), "Safety seal for publish jobs"),
            )
            connection.commit()

        if 14 not in applied:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS record_versions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    record_id INTEGER NOT NULL,
                    version INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    status TEXT NOT NULL,
                    metadata TEXT NOT NULL,
                    relations TEXT NOT NULL,
                    execution_mode TEXT NOT NULL DEFAULT 'real',
                    snapshot_at TEXT NOT NULL,
                    FOREIGN KEY(record_id) REFERENCES workspace_records(id)
                )
                """
            )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (14, utc_now(), "Record version snapshots for edit history"),
            )
            connection.commit()

        if 15 not in applied:
            # 历史库可能已有重复记录，不在迁移中删数据。
            # 两个触发器仅阻止从现在起新增或更新出精确重复。
            connection.execute(
                """
                CREATE TRIGGER IF NOT EXISTS keywords_no_exact_duplicate_insert
                BEFORE INSERT ON keywords
                WHEN EXISTS (
                    SELECT 1 FROM keywords
                    WHERE project_id = NEW.project_id
                      AND brand_name = NEW.brand_name
                      AND industry_term = NEW.industry_term
                )
                BEGIN
                    SELECT RAISE(ABORT, 'duplicate keyword');
                END
                """
            )
            connection.execute(
                """
                CREATE TRIGGER IF NOT EXISTS keywords_no_exact_duplicate_update
                BEFORE UPDATE OF project_id, brand_name, industry_term ON keywords
                WHEN EXISTS (
                    SELECT 1 FROM keywords
                    WHERE project_id = NEW.project_id
                      AND brand_name = NEW.brand_name
                      AND industry_term = NEW.industry_term
                      AND id != OLD.id
                )
                BEGIN
                    SELECT RAISE(ABORT, 'duplicate keyword');
                END
                """
            )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (15, utc_now(), "Prevent new exact keyword duplicates without deleting history"),
            )
            connection.commit()

        if 16 not in applied:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS integration_bindings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_system TEXT NOT NULL,
                    source_task_id TEXT NOT NULL,
                    project_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active' CHECK (
                        status IN ('active', 'disabled')
                    ),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(source_system, source_task_id),
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                );

                CREATE TABLE IF NOT EXISTS integration_inbox (
                    message_id TEXT PRIMARY KEY,
                    project_id INTEGER NOT NULL,
                    source_system TEXT NOT NULL,
                    source_task_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    source_revision INTEGER NOT NULL CHECK (source_revision >= 1),
                    payload_hash TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('applied', 'rejected')),
                    error TEXT NOT NULL DEFAULT '',
                    received_at TEXT NOT NULL,
                    applied_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                );

                CREATE TABLE IF NOT EXISTS integration_record_links (
                    project_id INTEGER NOT NULL,
                    source_system TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    record_id INTEGER NOT NULL,
                    source_revision INTEGER NOT NULL CHECK (source_revision >= 1),
                    content_hash TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(project_id, source_system, source_key),
                    UNIQUE(record_id),
                    FOREIGN KEY(project_id) REFERENCES projects(id),
                    FOREIGN KEY(record_id) REFERENCES workspace_records(id)
                );

                CREATE INDEX IF NOT EXISTS integration_inbox_task_revision
                ON integration_inbox(source_system, source_task_id, source_revision);
                """
            )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (16, utc_now(), "Tax content sync inbox, bindings, and record links"),
            )
            connection.commit()

        if 17 not in applied:
            # v16 的链接主键没有 source_task_id，同一 GEO 项目中不同财税任务会互相覆盖。
            # 新表按任务流隔离，并保留显式活跃/归档状态供 workspace.snapshot 使用。
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DROP TABLE IF EXISTS integration_record_links_v17")
            connection.execute(
                """
                CREATE TABLE integration_record_links_v17 (
                    project_id INTEGER NOT NULL,
                    source_system TEXT NOT NULL,
                    source_task_id TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    record_id INTEGER NOT NULL,
                    source_revision INTEGER NOT NULL CHECK (source_revision >= 1),
                    content_hash TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
                    archived_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(project_id, source_system, source_task_id, source_key),
                    UNIQUE(record_id),
                    FOREIGN KEY(project_id) REFERENCES projects(id),
                    FOREIGN KEY(record_id) REFERENCES workspace_records(id)
                )
                """
            )
            legacy_links = connection.execute(
                """
                SELECT links.project_id, links.source_system, links.source_key,
                       links.record_id, links.source_revision, links.content_hash,
                       links.updated_at, records.metadata
                FROM integration_record_links AS links
                JOIN workspace_records AS records ON records.id = links.record_id
                ORDER BY links.project_id, links.source_system, links.source_key
                """
            ).fetchall()
            for row in legacy_links:
                try:
                    metadata = json.loads(row["metadata"] or "{}")
                except (TypeError, ValueError):
                    metadata = {}
                source_task_id = str(metadata.get("source_task_id") or "").strip()
                if not source_task_id:
                    bindings = connection.execute(
                        """
                        SELECT source_task_id FROM integration_bindings
                        WHERE project_id = ? AND source_system = ? AND status = 'active'
                        ORDER BY id
                        """,
                        (row["project_id"], row["source_system"]),
                    ).fetchall()
                    source_task_id = (
                        str(bindings[0]["source_task_id"])
                        if len(bindings) == 1
                        else f"legacy-record:{int(row['record_id'])}"
                    )
                connection.execute(
                    """
                    INSERT INTO integration_record_links_v17 (
                        project_id, source_system, source_task_id, source_key,
                        record_id, source_revision, content_hash, is_active,
                        archived_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, '', ?)
                    """,
                    (
                        row["project_id"],
                        row["source_system"],
                        source_task_id,
                        row["source_key"],
                        row["record_id"],
                        row["source_revision"],
                        row["content_hash"],
                        row["updated_at"],
                    ),
                )
            connection.execute("DROP TABLE integration_record_links")
            connection.execute(
                "ALTER TABLE integration_record_links_v17 RENAME TO integration_record_links"
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS integration_record_links_task_active
                ON integration_record_links(
                    project_id, source_system, source_task_id, is_active
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS integration_inbox_project_task_revision
                ON integration_inbox(
                    project_id, source_system, source_task_id, source_revision
                )
                """
            )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (
                    17,
                    utc_now(),
                    "Isolate tax sync record links by task and track snapshot archival state",
                ),
            )
            connection.commit()

        if 18 not in applied:
            # 历史导入曾把空对象或平台信息对象写进 relations；
            # 当前正式契约只允许记录 ID 数组，迁移时保留非空旧载荷。
            connection.execute("BEGIN IMMEDIATE")
            for table_name in ("workspace_records", "record_versions"):
                rows = connection.execute(
                    f"""
                    SELECT id, metadata, relations
                    FROM {table_name}
                    WHERE json_valid(relations) = 1
                      AND json_type(relations) != 'array'
                    ORDER BY id
                    """
                ).fetchall()
                for row in rows:
                    try:
                        metadata = json.loads(row["metadata"] or "{}")
                    except (TypeError, ValueError):
                        metadata = {}
                    if not isinstance(metadata, dict):
                        metadata = {}
                    try:
                        legacy_relations = json.loads(row["relations"] or "[]")
                    except (TypeError, ValueError):
                        legacy_relations = None
                    if legacy_relations not in ({}, [], None):
                        key = "_legacy_relation_payload"
                        if key in metadata and metadata[key] != legacy_relations:
                            key = "_legacy_relation_payload_v18"
                        metadata[key] = legacy_relations
                    connection.execute(
                        f"UPDATE {table_name} SET metadata = ?, relations = '[]' WHERE id = ?",
                        (
                            json.dumps(metadata, ensure_ascii=False),
                            row["id"],
                        ),
                    )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (
                    18,
                    utc_now(),
                    "Normalize legacy relation objects and preserve their payload in metadata",
                ),
            )
            connection.commit()

        if 19 not in applied:
            connection.execute("BEGIN IMMEDIATE")
            # 1. model_account_runtime
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS model_account_runtime (
                    project_id INTEGER NOT NULL,
                    model_name TEXT NOT NULL,
                    account_id INTEGER NOT NULL,
                    last_started_at TEXT DEFAULT '',
                    last_completed_at TEXT DEFAULT '',
                    cooldown_seconds INTEGER NOT NULL DEFAULT 60,
                    consecutive_successes INTEGER NOT NULL DEFAULT 0,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    captcha_count INTEGER NOT NULL DEFAULT 0,
                    risk_level TEXT NOT NULL DEFAULT 'normal',
                    blocked_until TEXT DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(project_id, model_name, account_id)
                )
                """
            )
            # 2. indexing_attempts
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS indexing_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    check_id INTEGER NOT NULL,
                    project_id INTEGER NOT NULL,
                    job_id INTEGER NOT NULL,
                    engine TEXT NOT NULL,
                    machine_status TEXT NOT NULL,
                    candidate_url TEXT NOT NULL DEFAULT '',
                    candidate_title TEXT NOT NULL DEFAULT '',
                    candidate_snippet TEXT NOT NULL DEFAULT '',
                    screenshot_path TEXT NOT NULL DEFAULT '',
                    evidence_score REAL NOT NULL DEFAULT 0.0,
                    raw_response TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (check_id) REFERENCES indexing_checks(id),
                    FOREIGN KEY (project_id) REFERENCES projects(id)
                )
                """
            )
            # 3. indexing_checks columns enhancement
            ensure_column(connection, "indexing_checks", "machine_status", "TEXT NOT NULL DEFAULT 'unprobed'")
            ensure_column(connection, "indexing_checks", "candidate_status", "TEXT NOT NULL DEFAULT 'unprobed'")
            ensure_column(connection, "indexing_checks", "candidate_confidence", "REAL NOT NULL DEFAULT 0.0")
            ensure_column(connection, "indexing_checks", "last_probe_job_id", "INTEGER DEFAULT NULL")
            ensure_column(connection, "indexing_checks", "last_probed_at", "TEXT NOT NULL DEFAULT ''")
            ensure_column(connection, "indexing_checks", "review_status", "TEXT NOT NULL DEFAULT 'pending'")
            ensure_column(connection, "indexing_checks", "reviewer_notes", "TEXT NOT NULL DEFAULT ''")
            ensure_column(connection, "indexing_checks", "reviewed_at", "TEXT NOT NULL DEFAULT ''")

            # 4. question_clusters
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS question_clusters (
                    id TEXT PRIMARY KEY,
                    project_id INTEGER NOT NULL,
                    keyword_id INTEGER,
                    name TEXT NOT NULL,
                    brand_name TEXT NOT NULL,
                    industry_term TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending_review',
                    provenance TEXT NOT NULL,
                    metadata TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (project_id) REFERENCES projects(id)
                )
                """
            )
            ensure_column(connection, "question_clusters", "subject", "TEXT NOT NULL DEFAULT ''")
            ensure_column(connection, "question_clusters", "scenario", "TEXT NOT NULL DEFAULT ''")
            ensure_column(connection, "question_clusters", "region", "TEXT NOT NULL DEFAULT ''")
            ensure_column(connection, "question_clusters", "temporal", "TEXT NOT NULL DEFAULT ''")
            ensure_column(connection, "question_clusters", "audit_status", "TEXT NOT NULL DEFAULT 'pending_review'")
            ensure_column(connection, "question_clusters", "approved_at", "TEXT NOT NULL DEFAULT ''")
            ensure_column(connection, "question_clusters", "generation_mode", "TEXT NOT NULL DEFAULT 'llm'")
            ensure_column(connection, "question_clusters", "raw_response", "TEXT NOT NULL DEFAULT ''")
            # 5. campaigns
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS campaigns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    cluster_id TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    fixed_question_ids TEXT NOT NULL DEFAULT '[]',
                    adaptive_question_ids TEXT NOT NULL DEFAULT '[]',
                    target_models TEXT NOT NULL DEFAULT '[]',
                    account_ids TEXT NOT NULL DEFAULT '[]',
                    budget_queries INTEGER NOT NULL DEFAULT 50,
                    queries_used INTEGER NOT NULL DEFAULT 0,
                    current_round INTEGER NOT NULL DEFAULT 0,
                    max_rounds INTEGER NOT NULL DEFAULT 3,
                    stop_reason TEXT,
                    stop_rules TEXT NOT NULL DEFAULT '{}',
                    anomaly_summary TEXT NOT NULL DEFAULT '[]',
                    history TEXT NOT NULL DEFAULT '[]',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (project_id) REFERENCES projects(id)
                )
                """
            )
            ensure_column(connection, "campaigns", "budget_total", "INTEGER NOT NULL DEFAULT 100")
            ensure_column(connection, "campaigns", "budget_used", "INTEGER NOT NULL DEFAULT 0")
            ensure_column(connection, "campaigns", "metadata", "TEXT NOT NULL DEFAULT '{}'")
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (
                    19,
                    utc_now(),
                    "P0-P3: Add model_account_runtime, indexing_attempts, question_clusters, campaigns and indexing_checks candidate columns",
                ),
            )
            connection.commit()

        if 20 not in applied:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS geo_citation_sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    diagnostic_record_id INTEGER NOT NULL,
                    job_id INTEGER NOT NULL,
                    model_name TEXT NOT NULL,
                    source_rank INTEGER NOT NULL,
                    raw_title TEXT NOT NULL,
                    clean_title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    domain TEXT NOT NULL,
                    platform_tag TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    metadata TEXT NOT NULL DEFAULT '{}',
                    FOREIGN KEY (project_id) REFERENCES projects(id),
                    FOREIGN KEY (diagnostic_record_id) REFERENCES workspace_records(id)
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_citation_domain ON geo_citation_sources (project_id, domain)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_citation_platform ON geo_citation_sources (project_id, platform_tag)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_citation_diagnostic ON geo_citation_sources (diagnostic_record_id)"
            )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (
                    20,
                    utc_now(),
                    "Add geo_citation_sources for large-model citation intelligence and content-gap analysis",
                ),
            )
            connection.commit()

        if 21 not in applied:
            connection.execute("BEGIN IMMEDIATE")
            # AI 结构化解读层：只做只读的机器候选证据整理，供人工排序参考，
            # 绝不写入 is_indexed / status / review_status（人工确认门禁保持独立）。
            ensure_column(connection, "indexing_checks", "ai_recommendation", "TEXT NOT NULL DEFAULT ''")
            ensure_column(connection, "indexing_checks", "ai_confidence", "REAL NOT NULL DEFAULT 0.0")
            ensure_column(connection, "indexing_checks", "ai_reasoning", "TEXT NOT NULL DEFAULT ''")
            ensure_column(connection, "indexing_checks", "ai_analysis_mode", "TEXT NOT NULL DEFAULT ''")
            ensure_column(connection, "indexing_checks", "ai_flag_priority", "INTEGER NOT NULL DEFAULT 0")
            ensure_column(connection, "indexing_checks", "ai_reviewed_at", "TEXT NOT NULL DEFAULT ''")
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (21, utc_now(), "Add AI structured-read layer columns for indexing_checks (advisory only)"),
            )
            connection.commit()


        if 22 not in applied:
            connection.execute("BEGIN IMMEDIATE")
            ensure_column(connection, "jobs", "superseded_by_job_id", "INTEGER DEFAULT NULL")
            backfill_superseded_by_job_ids(connection)
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (22, utc_now(), "Add superseded_by_job_id to jobs and backfill retry links"),
            )
            connection.commit()

        if 23 not in applied:
            connection.execute("BEGIN IMMEDIATE")
            # 存储层门禁：`is_indexed = 1` 只能与 `review_status = 'approved'` 同时存在。
            #
            # 起因（2026-09-19 复核生产库）：全库唯一一条 is_indexed=1 的记录
            # （check#2）review_status 却是 pending、machine_status 是 unprobed、
            # target_url 指向今日头条创作者后台而非作品页，evidence_note 自己写着
            # 「不可能/未被收录」——它从未经过 review_indexing_check（走过就会是
            # approved）。而 reports.py 的大盘按 `status='completed' AND is_indexed=1`
            # 统计，于是对外显示「已收录 1 条」，是假的。
            #
            # 代码层门禁（机器层/AI 层都不准写 is_indexed）本来就有，但只是约定；
            # 这里把它下沉到存储层，任何绕过 review_indexing_check 的写入直接 ABORT。
            connection.execute(
                """
                UPDATE indexing_checks
                SET is_indexed = 0,
                    review_status = 'pending',
                    status = CASE
                        WHEN machine_status IN ('evidence_found', 'evidence_not_found', 'conflict')
                            THEN 'waiting_human'
                        ELSE 'queued'
                    END,
                    reviewer_notes = '数据修复(migration 23)：该记录 is_indexed=1 但未经人工确权，已退回待确权状态；原 reviewer_notes=' || COALESCE(reviewer_notes, ''),
                    updated_at = ?
                WHERE is_indexed = 1 AND review_status <> 'approved'
                """,
                (utc_now(),),
            )
            connection.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_indexing_checks_indexed_requires_approval_insert
                BEFORE INSERT ON indexing_checks
                FOR EACH ROW WHEN NEW.is_indexed = 1 AND NEW.review_status <> 'approved'
                BEGIN
                    SELECT RAISE(ABORT, 'is_indexed=1 只能由人工确权写入（review_status 必须为 approved）');
                END
                """
            )
            connection.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_indexing_checks_indexed_requires_approval_update
                BEFORE UPDATE ON indexing_checks
                FOR EACH ROW WHEN NEW.is_indexed = 1 AND NEW.review_status <> 'approved'
                BEGIN
                    SELECT RAISE(ABORT, 'is_indexed=1 只能由人工确权写入（review_status 必须为 approved）');
                END
                """
            )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (23, utc_now(), "Gate is_indexed=1 behind human approval and repair unreviewed indexed rows"),
            )
            connection.commit()

        if 24 not in applied:
            connection.execute("BEGIN IMMEDIATE")
            # ① 证据必须自带「问的是什么」。
            # 此前 attempts 只存结论与截图，**查询词一个字都没落库** —— 图上看得见、
            # 库里查不到，做时间序列或对外报告时无法复现当时问的是哪一句。
            ensure_column(connection, "indexing_attempts", "query_text", "TEXT NOT NULL DEFAULT ''")
            # title_exact = 拿文章标题原文搜（现有「收录」口径）
            # decision_intent = 拿真实决策问句搜（客户会怎么问）
            ensure_column(connection, "indexing_attempts", "query_kind", "TEXT NOT NULL DEFAULT ''")

            # ② 决策问句可见性：与「收录」是两件事，单独存，绝不参与 is_indexed 合成。
            #    `evidence_found` 的真实含义只是「用标题原文能搜到」，这是很低的门槛；
            #    客户真正关心的是「他按自己的问法搜，能不能搜到你」。
            ensure_column(connection, "indexing_checks", "intent_query", "TEXT NOT NULL DEFAULT ''")
            ensure_column(connection, "indexing_checks", "intent_query_source", "TEXT NOT NULL DEFAULT ''")
            ensure_column(connection, "indexing_checks", "intent_status", "TEXT NOT NULL DEFAULT ''")
            ensure_column(connection, "indexing_checks", "intent_rank", "INTEGER NOT NULL DEFAULT 0")
            ensure_column(connection, "indexing_checks", "intent_probed_at", "TEXT NOT NULL DEFAULT ''")

            # ③ 确权者身份：对外报告必须能说清「这条是谁确认的」。
            #    取值形如 human / ai:<model>@<version>；空串表示历史记录未记录。
            ensure_column(connection, "indexing_checks", "reviewed_by", "TEXT NOT NULL DEFAULT ''")
            connection.execute(
                """
                UPDATE indexing_checks
                SET reviewed_by = 'legacy_unknown'
                WHERE review_status IN ('approved', 'rejected') AND reviewed_by = ''
                """
            )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (
                    24,
                    utc_now(),
                    "Record probe query provenance, add decision-intent visibility probe fields and reviewer identity",
                ),
            )
            connection.commit()

        if 25 not in applied:
            connection.execute("BEGIN IMMEDIATE")
            # 零点击与 AI 摘要度量字段：
            # 1. 搜索引擎顶部 AI 摘要是否出现、声称参考篇数、实际被采信篇数
            # 2. 首条自然结果 top 偏移度（零点击挤压度）
            # 3. 我方作品是否进入 AI 摘要来源池（ai_source_adopted）
            # 4. AI 摘要正文是否直接提及我方品牌（ai_brand_mentioned）
            ensure_column(connection, "indexing_checks", "ai_answer_present", "INTEGER NOT NULL DEFAULT 0")
            ensure_column(connection, "indexing_checks", "ai_claimed_sources_count", "INTEGER NOT NULL DEFAULT 0")
            ensure_column(connection, "indexing_checks", "ai_first_organic_top", "INTEGER NOT NULL DEFAULT 0")
            ensure_column(connection, "indexing_checks", "ai_source_adopted", "INTEGER NOT NULL DEFAULT 0")
            ensure_column(connection, "indexing_checks", "ai_brand_mentioned", "INTEGER NOT NULL DEFAULT 0")
            ensure_column(connection, "indexing_checks", "ai_answer_snippet", "TEXT NOT NULL DEFAULT ''")

            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (
                    25,
                    utc_now(),
                    "Add SERP AI summary metrics, zero-click displacement and source adoption tracking",
                ),
            )
            connection.commit()

        if 26 not in applied:
            connection.execute("BEGIN IMMEDIATE")
            # 采纳语义补判（影子层）。
            #
            # 为什么需要：现有采纳矩阵靠 work_identity 的 URL 正则匹配
            # (reports.py -> matcher.first_match)，三类情况必然判漏：
            #   1. 大模型引用的是第三方转载（搜狐/新浪/网易号），域名与 ID 全变；
            #   2. 短链与移动端变体（m.toutiao.com、v.douyin.com）路径对不上；
            #   3. 回答正文复述了我方观点但根本没给来源链接 —— 库里 39 条长回答
            #      sources 为空，801 条记录 brand_mentioned 命中 0 条。
            #
            # 这张表只存机器判断，**不参与任何既有指标的分子分母**。
            # 影子期由人工比对后再决定是否让它进正式口径。
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS citation_semantic_judgments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    diagnostic_record_id INTEGER NOT NULL,
                    model_name TEXT NOT NULL DEFAULT '',
                    judge_model TEXT NOT NULL DEFAULT '',
                    prompt_revision TEXT NOT NULL DEFAULT '',
                    regex_cited INTEGER NOT NULL DEFAULT 0,
                    brand_mentioned_p REAL NOT NULL DEFAULT 0,
                    substantive_p REAL NOT NULL DEFAULT 0,
                    refusal_p REAL NOT NULL DEFAULT 0,
                    repost_p REAL NOT NULL DEFAULT 0,
                    stance TEXT NOT NULL DEFAULT '',
                    stance_confidence REAL NOT NULL DEFAULT 0,
                    semantic_adopted INTEGER NOT NULL DEFAULT 0,
                    recovered INTEGER NOT NULL DEFAULT 0,
                    answer_chars INTEGER NOT NULL DEFAULT 0,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    latency_ms REAL NOT NULL DEFAULT 0,
                    evidence TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    UNIQUE (diagnostic_record_id, prompt_revision)
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_citation_semantic_project
                ON citation_semantic_judgments (project_id, semantic_adopted)
                """
            )

            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (
                    26,
                    utc_now(),
                    "Add shadow-mode semantic adoption judgments for citations missed by URL regex",
                ),
            )
            connection.commit()

        if 27 not in applied:
            connection.execute("BEGIN IMMEDIATE")
            # 选题缺口分析。
            #
            # 真机核对后的口径修正：库里 1894 条大模型引用信源中，指向我方作品
            # 的只有 1 条。搜狐/移动端头条那些第三方引用经核实是竞品文章（12年
            # 财税老会计、中税盈科、项秦律师等），正则判否是对的，并不存在大规模
            # 「转载漏判」。
            #
            # 也就是说真问题不是「采纳被少算了」，而是「几乎没有被采纳」。所以
            # 这批字段回答的是更有行动价值的问题：这道题我方有没有对口作品？
            # 没有就该写，有就该加推收录与权威度。
            ensure_column(connection, "citation_semantic_judgments", "our_work_covers_p", "REAL NOT NULL DEFAULT 0")
            ensure_column(connection, "citation_semantic_judgments", "gap_action", "TEXT NOT NULL DEFAULT ''")
            ensure_column(connection, "citation_semantic_judgments", "gap_confidence", "REAL NOT NULL DEFAULT 0")
            ensure_column(connection, "citation_semantic_judgments", "cited_source_count", "INTEGER NOT NULL DEFAULT 0")
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_citation_semantic_gap
                ON citation_semantic_judgments (project_id, gap_action)
                """
            )

            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (
                    27,
                    utc_now(),
                    "Add selection-gap analysis columns to semantic judgments",
                ),
            )
            connection.commit()



        if 32 not in applied:
            from app.db.industry_baseline_migration import migrate_industry_baselines
            connection.execute('BEGIN IMMEDIATE')
            migrate_industry_baselines(connection)
            connection.execute(
                'INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)',
                (32, utc_now(), 'Isolated industry profiles, sampling slots and immutable evidence'),
            )
            connection.commit()

        if 33 not in applied:
            from app.db.industry_baseline_migration import migrate_industry_review_corrections
            connection.execute("BEGIN IMMEDIATE")
            migrate_industry_review_corrections(connection)
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (33, utc_now(), "Append-only industry review correction chains"),
            )
            connection.commit()

        if 34 not in applied:
            from app.db.citation_article_migration import migrate_citation_article_snapshots
            connection.execute("BEGIN IMMEDIATE")
            migrate_citation_article_snapshots(connection)
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (34, utc_now(), "Isolated citation bodies and explicitly enabled incremental fetch queue"),
            )
            connection.commit()
        if 35 not in applied:
            from app.db.citation_article_migration import migrate_citation_toutiao_support
            fk_was_on = connection.execute("PRAGMA foreign_keys").fetchone()[0]
            if fk_was_on:
                connection.commit()
                connection.execute("PRAGMA foreign_keys=OFF")
            try:
                connection.execute("BEGIN IMMEDIATE")
                migrate_citation_toutiao_support(connection)
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                    (35, utc_now(), "Additive toutiao support for citation bodies and isolated per-platform control"),
                )
                connection.commit()
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise
            finally:
                if fk_was_on:
                    connection.execute("PRAGMA foreign_keys=ON")

        if 36 not in applied:
            connection.execute("BEGIN IMMEDIATE")
            for name, definition in (
                ("topic_hit_platform", "TEXT NOT NULL DEFAULT ''"),
                ("topic_hit_url", "TEXT NOT NULL DEFAULT ''"),
                ("topic_hit_rank", "INTEGER NOT NULL DEFAULT 0"),
                ("auto_review_rule", "TEXT NOT NULL DEFAULT ''"),
                ("audit_state", "TEXT NOT NULL DEFAULT ''"),
                ("consensus_json", "TEXT NOT NULL DEFAULT ''"),
                ("reopen_history", "TEXT NOT NULL DEFAULT '[]'"),
            ):
                ensure_column(connection, "indexing_checks", name, definition)
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (36, utc_now(), "Enterprise indexing review lanes, topic hits and append-only reopen history"),
            )
            connection.commit()

        if 37 not in applied:
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS execution_holds (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        model_name TEXT NOT NULL,
                        account_id INTEGER,
                        profile_key TEXT NOT NULL DEFAULT '',
                        scope_key TEXT NOT NULL,
                        source TEXT NOT NULL CHECK(source IN ('manual','platform')),
                        reason TEXT NOT NULL,
                        actor TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        released_at TEXT,
                        released_by TEXT,
                        release_reason TEXT
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS execution_holds_active
                    ON execution_holds(model_name, scope_key, source)
                    WHERE released_at IS NULL
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS execution_hold_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        hold_id INTEGER NOT NULL,
                        event TEXT NOT NULL,
                        actor TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        FOREIGN KEY(hold_id) REFERENCES execution_holds(id)
                    )
                    """
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                    (37, utc_now(), "Persist durable execution_holds tables in baseline schema"),
                )
                connection.commit()
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise

        if 38 not in applied:
            from app.services.core_retest_sampling import create_core_retest_schema

            try:
                connection.execute("BEGIN IMMEDIATE")
                if connection.execute("SELECT 1 FROM schema_migrations WHERE version=38").fetchone() is None:
                    create_core_retest_schema(connection)
                    connection.execute(
                        "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                        (38, utc_now(), "Add independently measured core retest series and bounded trial slots"),
                    )
                connection.commit()
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise




def initialize_database(database_file: Path) -> None:
    apply_migrations(database_file)


def backfill_superseded_by_job_ids(connection: sqlite3.Connection) -> int:
    """一次性回填：凡 payload 含有 retry_of_job_id 的 job（记为 Y），且原 job X 的 superseded_by_job_id 为 NULL 时，回填为 Y。
    
    幂等执行，只在 NULL 时写，payload 解析失败或原 job 不存在时跳过。
    返回成功回填的记录数。
    """
    candidate_rows = connection.execute(
        "SELECT id, payload FROM jobs WHERE payload LIKE '%retry_of_job_id%'"
    ).fetchall()
    updated_count = 0
    for row in candidate_rows:
        try:
            raw_payload = row["payload"]
            if not raw_payload:
                continue
            payload_dict = json.loads(raw_payload)
            if not isinstance(payload_dict, dict):
                continue
            original_job_id = payload_dict.get("retry_of_job_id")
            if isinstance(original_job_id, int):
                new_job_id = row["id"]
                cur = connection.execute(
                    """
                    UPDATE jobs
                    SET superseded_by_job_id = ?
                    WHERE id = ? AND superseded_by_job_id IS NULL
                    """,
                    (new_job_id, original_job_id),
                )
                if cur.rowcount > 0:
                    updated_count += cur.rowcount
        except Exception:
            continue
    return updated_count
