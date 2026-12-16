import json
from pathlib import Path

from app.db.connection import connect, utc_now


def propagate_fact_change_staleness(
    database_file: Path,
    fact_record_id: int,
) -> int:
    """将事实变化传播到内容包、平台版本和内容关联诊断。"""
    with connect(database_file) as connection:
        content_rows = connection.execute(
            """
            SELECT id FROM workspace_records
            WHERE kind = 'content'
              AND json_type(relations) = 'array'
              AND EXISTS (
                  SELECT 1 FROM json_each(relations) AS je WHERE je.value = ?
              )
            """,
            (fact_record_id,),
        ).fetchall()
        content_ids = [row["id"] for row in content_rows]
        if not content_ids:
            return 0

        placeholders = ",".join("?" * len(content_ids))
        now = utc_now()
        connection.execute(
            f"""
            UPDATE content_packages SET review_status = 'stale', updated_at = ?
            WHERE content_id IN ({placeholders}) AND review_status != 'stale'
            """,
            [now, *content_ids],
        )
        affected_packages = connection.execute("SELECT changes()").fetchone()[0]

        connection.execute(
            f"""
            UPDATE platform_variants SET status = 'stale', updated_at = ?
            WHERE content_package_id IN (
                SELECT id FROM content_packages WHERE content_id IN ({placeholders})
            ) AND status != 'stale'
            """,
            [now, *content_ids],
        )

        for content_id in content_ids:
            diagnostic_rows = connection.execute(
                """
                SELECT id, metadata FROM workspace_records
                WHERE kind = 'diagnostic'
                  AND json_type(relations) = 'array'
                  AND EXISTS (
                      SELECT 1 FROM json_each(relations) AS je WHERE je.value = ?
                  )
                """,
                (content_id,),
            ).fetchall()
            for diagnostic_row in diagnostic_rows:
                metadata = json.loads(diagnostic_row["metadata"])
                if metadata.get("is_stale"):
                    continue
                metadata["is_stale"] = True
                connection.execute(
                    "UPDATE workspace_records SET metadata = ? WHERE id = ?",
                    (
                        json.dumps(metadata, ensure_ascii=False),
                        diagnostic_row["id"],
                    ),
                )

    return affected_packages
