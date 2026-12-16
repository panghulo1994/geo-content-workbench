"""
v34 迁移模块：独立正文快照表与双入口来源关联
遵循 GEO 规范：
1. 建立 citation_articles（文章身份表）
2. 建立 citation_article_snapshots（不可变正文快照与尝试表）
3. 建立 citation_source_article_links（多对一双入口关联表：普通来源+行业基线来源）
4. 不修改 geo_citation_sources 任何历史既有数据，不重写 B0 冻结快照
"""

import sqlite3

def migrate_citation_article_snapshots(connection: sqlite3.Connection) -> None:
    # 1. 文章身份表 (以规范化 identity 为准，同一文章多 URL 归一)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS citation_articles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform_tag TEXT NOT NULL CHECK(platform_tag IN ('wechat','toutiao')),
            content_kind TEXT NOT NULL DEFAULT 'article' CHECK(content_kind IN ('article','micro')),
            article_identity TEXT NOT NULL UNIQUE, -- e.g. wechat:biz_mid_idx 或 sha256(canonical_url)
            canonical_url TEXT NOT NULL,
            title TEXT NOT NULL,
            title_source TEXT NOT NULL DEFAULT 'extracted' CHECK(title_source IN ('extracted','source_citation','none')),
            author_name TEXT,
            published_at TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_citation_articles_identity
        ON citation_articles (platform_tag, article_identity)
        """
    )

    # 2. 独立正文快照表 (追加式、不可变，每次采集尝试一条记录)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS citation_article_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            article_id INTEGER NOT NULL,
            attempt_seq INTEGER NOT NULL DEFAULT 1 CHECK(attempt_seq>=1),
            fetch_url TEXT NOT NULL,
            final_url TEXT NOT NULL,
            status_code INTEGER,
            charset TEXT NOT NULL DEFAULT 'utf-8',
            raw_html_sha256 TEXT,
            raw_archive_path TEXT,
            full_text TEXT,
            full_text_sha256 TEXT,
            char_count INTEGER,
            chinese_char_count INTEGER,
            paragraph_count INTEGER,
            image_count INTEGER,
            completeness TEXT NOT NULL CHECK(completeness IN ('full','blocked','empty','missing','truncated_container_warning','unclosed_container_warning','structural_warning','image_heavy_article','short_snippet_or_notice','unknown')),
            fetch_status TEXT NOT NULL CHECK(fetch_status IN ('extracted','blocked_or_invalid','empty_html','no_article_container','http_error','fetch_error')),
            error_reason TEXT,             -- expired_link, anti_bot_challenge_captcha_redirect, param_error, client_only_required, etc.
            is_truncated INTEGER NOT NULL DEFAULT 0 CHECK(is_truncated IN (0,1)),
            fetched_at TEXT NOT NULL,
            raw_format TEXT NOT NULL DEFAULT 'html' CHECK(raw_format IN ('html','json')),
            FOREIGN KEY (article_id) REFERENCES citation_articles (id),
            UNIQUE(article_id,attempt_seq)
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_citation_article_snapshots_art_seq
        ON citation_article_snapshots (article_id, attempt_seq)
        """
    )

    # 3. 双入口多对一关联表 (普通来源 ID 或 B0 槽位/快照关联文章)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS citation_source_article_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_type TEXT NOT NULL CHECK(source_type IN ('ordinary','baseline')),
            ordinary_source_id INTEGER,         -- 关联 geo_citation_sources.id (可空)
            baseline_snapshot_id TEXT,          -- 关联 industry_baseline_snapshots.snapshot_id (可空)
            baseline_source_index INTEGER,      -- 关联 sources 数组索引 (可空)
            article_id INTEGER NOT NULL,
            linked_at TEXT NOT NULL,
            FOREIGN KEY (article_id) REFERENCES citation_articles (id),
            FOREIGN KEY (ordinary_source_id) REFERENCES geo_citation_sources(id),
            FOREIGN KEY (baseline_snapshot_id) REFERENCES industry_baseline_snapshots(snapshot_id),
            CHECK((source_type='ordinary' AND ordinary_source_id IS NOT NULL AND baseline_snapshot_id IS NULL AND baseline_source_index IS NULL)
                OR (source_type='baseline' AND ordinary_source_id IS NULL AND baseline_snapshot_id IS NOT NULL AND baseline_source_index IS NOT NULL AND typeof(baseline_source_index)='integer' AND baseline_source_index>=0))
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_source_article_links_ord
        ON citation_source_article_links (ordinary_source_id)
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_source_article_links_base
        ON citation_source_article_links (baseline_snapshot_id, baseline_source_index)
        """
    )
    connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_citation_link_ordinary ON citation_source_article_links(ordinary_source_id,article_id) WHERE source_type="ordinary"')
    connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_citation_link_baseline ON citation_source_article_links(baseline_snapshot_id,baseline_source_index,article_id) WHERE source_type="baseline"')
    # An earlier sandbox/boot may have pre-created these tables without CHECK/FK.
    # Add guards without rebuilding tables or mutating any frozen evidence rows.
    connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_citation_snapshot_attempt ON citation_article_snapshots(article_id,attempt_seq)')
    for action in ('INSERT','UPDATE'):
        connection.execute(f'''CREATE TRIGGER IF NOT EXISTS citation_links_validate_{action.lower()}
            BEFORE {action} ON citation_source_article_links BEGIN
            SELECT CASE WHEN COALESCE(
                (NEW.source_type='ordinary' AND typeof(NEW.ordinary_source_id)='integer' AND NEW.ordinary_source_id>0
                    AND NEW.baseline_snapshot_id IS NULL AND NEW.baseline_source_index IS NULL)
                OR (NEW.source_type='baseline' AND NEW.ordinary_source_id IS NULL
                    AND typeof(NEW.baseline_snapshot_id)='text' AND length(NEW.baseline_snapshot_id)>0
                    AND typeof(NEW.baseline_source_index)='integer' AND NEW.baseline_source_index>=0),0)=0
                THEN RAISE(ABORT,'invalid citation source shape') END;
            SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM citation_articles WHERE id=NEW.article_id)
                THEN RAISE(ABORT,'citation article missing') END;
            SELECT CASE WHEN NEW.source_type='ordinary' AND NOT EXISTS(
                SELECT 1 FROM geo_citation_sources WHERE id=NEW.ordinary_source_id)
                THEN RAISE(ABORT,'ordinary citation source missing') END;
            SELECT CASE WHEN NEW.source_type='baseline' AND NOT EXISTS(
                SELECT 1 FROM industry_baseline_snapshots b
                JOIN industry_baseline_attempts a ON a.attempt_id=b.attempt_id
                JOIN industry_baseline_slots s ON s.slot_id=a.slot_id
                WHERE b.snapshot_id=NEW.baseline_snapshot_id AND s.selected_snapshot_id=b.snapshot_id AND s.status='valid'
                AND json_extract(CASE WHEN json_valid(b.snapshot_json) THEN b.snapshot_json ELSE '{{}}' END,'$.quality_accepted')=1
                AND json_type(CASE WHEN json_valid(b.snapshot_json) THEN b.snapshot_json ELSE '{{}}' END,'$.sources')='array'
                AND json_type(CASE WHEN json_valid(b.snapshot_json) THEN b.snapshot_json ELSE '{{}}' END,
                    '$.sources[' || NEW.baseline_source_index || '].url')='text')
                THEN RAISE(ABORT,'selected valid baseline source missing') END;
            END''')
    for action in ('UPDATE','DELETE'):
        connection.execute(f'''CREATE TRIGGER IF NOT EXISTS citation_article_snapshots_no_{action.lower()}
            BEFORE {action} ON citation_article_snapshots BEGIN SELECT RAISE(ABORT,'citation snapshots are immutable'); END''')

    # 4. 异步正文补采候选队列表 (支持暂停、重试、限流，遇验证码熔断)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS citation_body_fetch_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform_tag TEXT NOT NULL,
            raw_url TEXT NOT NULL,
            title TEXT,
            source_type TEXT NOT NULL,
            ordinary_source_id INTEGER,
            baseline_snapshot_id TEXT,
            baseline_source_index INTEGER,
            status TEXT NOT NULL DEFAULT 'pending', -- pending, running, completed, failed, paused_blocked
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 1,
            last_error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
            ,article_identity TEXT
            ,source_refs_json TEXT NOT NULL DEFAULT '[]'
            ,lease_token TEXT
            ,lease_expires_at REAL
        )
        """
    )
    # The first sandbox prototype may already have v34 tables; extend only the queue.
    columns = {r[1] for r in connection.execute('PRAGMA table_info(citation_body_fetch_jobs)')}
    for name,definition in {'article_identity':'TEXT','source_refs_json':"TEXT NOT NULL DEFAULT '[]'",
                            'lease_token':'TEXT','lease_expires_at':'REAL'}.items():
        if name not in columns:
            connection.execute(f'ALTER TABLE citation_body_fetch_jobs ADD COLUMN {name} {definition}')
    connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_citation_body_job_identity ON citation_body_fetch_jobs(article_identity) WHERE article_identity IS NOT NULL')
    connection.execute('''CREATE TABLE IF NOT EXISTS citation_body_fetch_control (
        id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
        ordinary_cursor INTEGER NOT NULL DEFAULT 0, baseline_floor INTEGER NOT NULL DEFAULT 0,
        archive_root TEXT, paused_reason TEXT, max_new_fetches INTEGER NOT NULL DEFAULT 20 CHECK(max_new_fetches>=1),
        processed INTEGER NOT NULL DEFAULT 0 CHECK(processed>=0), min_request_interval REAL NOT NULL DEFAULT 1 CHECK(min_request_interval>=1),
        last_request_at REAL NOT NULL DEFAULT 0, lease_token TEXT, lease_expires_at REAL NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL DEFAULT '')''')
    connection.execute('INSERT OR IGNORE INTO citation_body_fetch_control(id) VALUES(1)')
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_citation_body_jobs_status
        ON citation_body_fetch_jobs (status, id)
        """
    )


def migrate_citation_toutiao_support(connection: sqlite3.Connection) -> None:
    """
    v35 增量迁移：
    1. 扩展 citation_articles 的 platform_tag CHECK 约束以支持 ('wechat', 'toutiao')，并补充 content_kind, title_source, published_at 列
    2. 为 citation_article_snapshots 补充 raw_format 列
    3. 为 citation_body_fetch_jobs 补充 content_kind 列
    4. 建立 citation_body_fetch_platform_control 按平台独立管理增量起点、配额（默认20）、频控与暂停熔断，并无损继承单例控制表中的 wechat 状态
    """
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='citation_articles'"
    ).fetchone()
    table_sql = (row[0] if row else "") or ""
    existing_cols = {
        r[1] for r in connection.execute("PRAGMA table_info(citation_articles)")
    }
    if "toutiao" not in table_sql:
        title_source_expr = "title_source" if "title_source" in existing_cols else "'extracted'"
        content_kind_expr = "content_kind" if "content_kind" in existing_cols else "'article'"
        published_at_expr = "published_at" if "published_at" in existing_cols else "NULL"
        started_own_tx = False
        fk_enabled = connection.execute("PRAGMA foreign_keys").fetchone()[0]
        if fk_enabled and not connection.in_transaction:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("BEGIN IMMEDIATE")
            started_own_tx = True
        elif fk_enabled:
            connection.execute("PRAGMA foreign_keys=OFF")
        try:
            connection.execute("DROP TRIGGER IF EXISTS citation_links_validate_insert")
            connection.execute("DROP TRIGGER IF EXISTS citation_links_validate_update")
            connection.execute(
                """
                CREATE TABLE citation_articles__v35 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform_tag TEXT NOT NULL CHECK(platform_tag IN ('wechat','toutiao')),
                    content_kind TEXT NOT NULL DEFAULT 'article' CHECK(content_kind IN ('article','micro')),
                    article_identity TEXT NOT NULL UNIQUE,
                    canonical_url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    title_source TEXT NOT NULL DEFAULT 'extracted' CHECK(title_source IN ('extracted','source_citation','none')),
                    author_name TEXT,
                    published_at TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                f"""
                INSERT INTO citation_articles__v35 (
                    id, platform_tag, content_kind, article_identity, canonical_url,
                    title, title_source, author_name, published_at, created_at
                )
                SELECT
                    id, platform_tag, {content_kind_expr}, article_identity, canonical_url,
                    title, {title_source_expr}, author_name, {published_at_expr}, created_at
                FROM citation_articles
                """
            )
            seq_row = connection.execute(
                "SELECT MAX(seq) FROM sqlite_sequence WHERE name='citation_articles'"
            ).fetchone()
            max_id_row = connection.execute(
                "SELECT COALESCE(MAX(id), 0) FROM citation_articles__v35"
            ).fetchone()
            target_seq = max(
                int(seq_row[0]) if (seq_row and seq_row[0] is not None) else 0,
                int(max_id_row[0]) if (max_id_row and max_id_row[0] is not None) else 0,
            )
            connection.execute("DROP TABLE citation_articles")
            connection.execute("ALTER TABLE citation_articles__v35 RENAME TO citation_articles")
            if target_seq > 0:
                connection.execute(
                    "DELETE FROM sqlite_sequence WHERE name='citation_articles'"
                )
                connection.execute(
                    "INSERT INTO sqlite_sequence(name, seq) VALUES('citation_articles', ?)",
                    (target_seq,),
                )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_citation_articles_identity
                ON citation_articles (platform_tag, article_identity)
                """
            )
            fk_check = connection.execute("PRAGMA foreign_key_check").fetchall()
            if fk_check:
                raise sqlite3.IntegrityError(f"foreign key check failed after citation_articles migration: {fk_check}")
            for action in ('INSERT','UPDATE'):
                connection.execute(f'''CREATE TRIGGER IF NOT EXISTS citation_links_validate_{action.lower()}
                    BEFORE {action} ON citation_source_article_links BEGIN
                    SELECT CASE WHEN COALESCE(
                        (NEW.source_type='ordinary' AND typeof(NEW.ordinary_source_id)='integer' AND NEW.ordinary_source_id>0
                            AND NEW.baseline_snapshot_id IS NULL AND NEW.baseline_source_index IS NULL)
                        OR (NEW.source_type='baseline' AND NEW.ordinary_source_id IS NULL
                            AND typeof(NEW.baseline_snapshot_id)='text' AND length(NEW.baseline_snapshot_id)>0
                            AND typeof(NEW.baseline_source_index)='integer' AND NEW.baseline_source_index>=0),0)=0
                        THEN RAISE(ABORT,'invalid citation source shape') END;
                    SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM citation_articles WHERE id=NEW.article_id)
                        THEN RAISE(ABORT,'citation article missing') END;
                    SELECT CASE WHEN NEW.source_type='ordinary' AND NOT EXISTS(
                        SELECT 1 FROM geo_citation_sources WHERE id=NEW.ordinary_source_id)
                        THEN RAISE(ABORT,'ordinary citation source missing') END;
                    SELECT CASE WHEN NEW.source_type='baseline' AND NOT EXISTS(
                        SELECT 1 FROM industry_baseline_snapshots b
                        JOIN industry_baseline_attempts a ON a.attempt_id=b.attempt_id
                        JOIN industry_baseline_slots s ON s.slot_id=a.slot_id
                        WHERE b.snapshot_id=NEW.baseline_snapshot_id AND s.selected_snapshot_id=b.snapshot_id AND s.status='valid'
                        AND json_extract(CASE WHEN json_valid(b.snapshot_json) THEN b.snapshot_json ELSE '{{}}' END,'$.quality_accepted')=1
                        AND json_type(CASE WHEN json_valid(b.snapshot_json) THEN b.snapshot_json ELSE '{{}}' END,'$.sources')='array'
                        AND json_type(CASE WHEN json_valid(b.snapshot_json) THEN b.snapshot_json ELSE '{{}}' END,
                            '$.sources[' || NEW.baseline_source_index || '].url')='text')
                        THEN RAISE(ABORT,'selected valid baseline source missing') END;
                    END''')

            snap_cols = {
                r[1] for r in connection.execute("PRAGMA table_info(citation_article_snapshots)")
            }
            if "raw_format" not in snap_cols:
                connection.execute(
                    "ALTER TABLE citation_article_snapshots ADD COLUMN raw_format TEXT NOT NULL DEFAULT 'html' CHECK(raw_format IN ('html','json'))"
                )

            job_cols = {
                r[1] for r in connection.execute("PRAGMA table_info(citation_body_fetch_jobs)")
            }
            if "content_kind" not in job_cols:
                connection.execute(
                    "ALTER TABLE citation_body_fetch_jobs ADD COLUMN content_kind TEXT NOT NULL DEFAULT 'article'"
                )

            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS citation_body_fetch_platform_control (
                    platform_tag TEXT PRIMARY KEY CHECK(platform_tag IN ('wechat','toutiao')),
                    enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
                    ordinary_cursor INTEGER NOT NULL DEFAULT 0,
                    baseline_floor INTEGER NOT NULL DEFAULT 0,
                    archive_root TEXT,
                    paused_reason TEXT,
                    max_new_fetches INTEGER NOT NULL DEFAULT 20 CHECK(max_new_fetches>=1),
                    processed INTEGER NOT NULL DEFAULT 0 CHECK(processed>=0),
                    min_request_interval REAL NOT NULL DEFAULT 1 CHECK(min_request_interval>=1),
                    last_request_at REAL NOT NULL DEFAULT 0,
                    lease_token TEXT,
                    lease_expires_at REAL NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO citation_body_fetch_platform_control (
                    platform_tag, enabled, ordinary_cursor, baseline_floor, archive_root,
                    paused_reason, max_new_fetches, processed, min_request_interval,
                    last_request_at, lease_token, lease_expires_at, updated_at
                )
                SELECT
                    'wechat', enabled, ordinary_cursor, baseline_floor, archive_root,
                    paused_reason, max_new_fetches, processed, min_request_interval,
                    last_request_at, lease_token, lease_expires_at, updated_at
                FROM citation_body_fetch_control
                WHERE id = 1
                """
            )
            connection.execute(
                "INSERT OR IGNORE INTO citation_body_fetch_platform_control(platform_tag) VALUES('wechat')"
            )
            connection.execute(
                "INSERT OR IGNORE INTO citation_body_fetch_platform_control(platform_tag) VALUES('toutiao')"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_citation_body_jobs_platform_status ON citation_body_fetch_jobs (platform_tag, status, id)"
            )
            if started_own_tx:
                connection.commit()
        except BaseException:
            if started_own_tx and connection.in_transaction:
                connection.rollback()
            raise
        finally:
            if fk_enabled and not connection.in_transaction:
                connection.execute("PRAGMA foreign_keys=ON")
        return

    snap_cols = {
        r[1] for r in connection.execute("PRAGMA table_info(citation_article_snapshots)")
    }
    if "raw_format" not in snap_cols:
        connection.execute(
            "ALTER TABLE citation_article_snapshots ADD COLUMN raw_format TEXT NOT NULL DEFAULT 'html' CHECK(raw_format IN ('html','json'))"
        )

    job_cols = {
        r[1] for r in connection.execute("PRAGMA table_info(citation_body_fetch_jobs)")
    }
    if "content_kind" not in job_cols:
        connection.execute(
            "ALTER TABLE citation_body_fetch_jobs ADD COLUMN content_kind TEXT NOT NULL DEFAULT 'article'"
        )

    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS citation_body_fetch_platform_control (
            platform_tag TEXT PRIMARY KEY CHECK(platform_tag IN ('wechat','toutiao')),
            enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
            ordinary_cursor INTEGER NOT NULL DEFAULT 0,
            baseline_floor INTEGER NOT NULL DEFAULT 0,
            archive_root TEXT,
            paused_reason TEXT,
            max_new_fetches INTEGER NOT NULL DEFAULT 20 CHECK(max_new_fetches>=1),
            processed INTEGER NOT NULL DEFAULT 0 CHECK(processed>=0),
            min_request_interval REAL NOT NULL DEFAULT 1 CHECK(min_request_interval>=1),
            last_request_at REAL NOT NULL DEFAULT 0,
            lease_token TEXT,
            lease_expires_at REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    connection.execute(
        """
        INSERT OR IGNORE INTO citation_body_fetch_platform_control (
            platform_tag, enabled, ordinary_cursor, baseline_floor, archive_root,
            paused_reason, max_new_fetches, processed, min_request_interval,
            last_request_at, lease_token, lease_expires_at, updated_at
        )
        SELECT
            'wechat', enabled, ordinary_cursor, baseline_floor, archive_root,
            paused_reason, max_new_fetches, processed, min_request_interval,
            last_request_at, lease_token, lease_expires_at, updated_at
        FROM citation_body_fetch_control
        WHERE id = 1
        """
    )
    connection.execute(
        "INSERT OR IGNORE INTO citation_body_fetch_platform_control(platform_tag) VALUES('wechat')"
    )
    connection.execute(
        "INSERT OR IGNORE INTO citation_body_fetch_platform_control(platform_tag) VALUES('toutiao')"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_citation_body_jobs_platform_status ON citation_body_fetch_jobs (platform_tag, status, id)"
    )
