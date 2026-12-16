import json
import uuid
from pathlib import Path
from typing import Any
from fastapi import HTTPException

from app.db.connection import connect, utc_now
from app.services.records import get_project, get_template, serialize_project, serialize_template


def create_template(database_file: Path, name: str, fact_fields: list[dict], compliance_rules: list[str], test_policy: dict) -> dict:
    if len({field["key"] for field in fact_fields}) != len(fact_fields):
        raise HTTPException(status_code=422, detail="字段键不能重复")
    template_id = uuid.uuid4().hex
    template = {
        "id": template_id,
        "name": name.strip(),
        "fact_fields": fact_fields,
        "compliance_rules": [rule.strip() for rule in compliance_rules if rule.strip()],
        "test_policy": test_policy,
        "status": "active",
        "version": 1,
    }
    now = utc_now()
    with connect(database_file) as connection:
        connection.execute(
            """
            INSERT INTO templates (id, name, fact_fields, compliance_rules, test_policy, status, version, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'active', 1, ?, ?)
            """,
            (
                template["id"],
                template["name"],
                json.dumps(template["fact_fields"], ensure_ascii=False),
                json.dumps(template["compliance_rules"], ensure_ascii=False),
                json.dumps(template["test_policy"], ensure_ascii=False),
                now,
                now,
            ),
        )
        connection.commit()
    return template


def update_template(
    database_file: Path,
    template_id: str,
    name: str | None = None,
    fact_fields: list[dict] | None = None,
    compliance_rules: list[str] | None = None,
    test_policy: dict | None = None,
    status: str | None = None,
) -> dict:
    template = get_template(database_file, template_id)
    new_name = name.strip() if name is not None else template["name"]
    new_fields = fact_fields if fact_fields is not None else template["fact_fields"]
    if len({field["key"] for field in new_fields}) != len(new_fields):
        raise HTTPException(status_code=422, detail="字段键不能重复")
    new_rules = [rule.strip() for rule in compliance_rules if rule.strip()] if compliance_rules is not None else template["compliance_rules"]
    new_policy = test_policy if test_policy is not None else template["test_policy"]
    new_status = status.strip() if status is not None else template.get("status", "active")
    now = utc_now()

    with connect(database_file) as connection:
        connection.execute(
            """
            UPDATE templates
            SET name = ?, fact_fields = ?, compliance_rules = ?, test_policy = ?, status = ?, version = version + 1, updated_at = ?
            WHERE id = ?
            """,
            (
                new_name,
                json.dumps(new_fields, ensure_ascii=False),
                json.dumps(new_rules, ensure_ascii=False),
                json.dumps(new_policy, ensure_ascii=False),
                new_status,
                now,
                template_id,
            ),
        )
        connection.commit()
    return get_template(database_file, template_id)


def delete_template(database_file: Path, template_id: str) -> None:
    get_template(database_file, template_id)
    with connect(database_file) as connection:
        count = connection.execute(
            "SELECT COUNT(*) AS total FROM projects WHERE template_id = ?", (template_id,)
        ).fetchone()["total"]
        if count > 0:
            raise HTTPException(status_code=422, detail="该模板正在被项目使用，不能删除")

        connection.execute("DELETE FROM templates WHERE id = ?", (template_id,))
        connection.commit()


def create_project(database_file: Path, name: str, template_id: str, objective: str, audience: str) -> dict:
    template = get_template(database_file, template_id)
    now = utc_now()
    with connect(database_file) as connection:
        cursor = connection.execute(
            """
            INSERT INTO projects (
                name, template_id, objective, audience, fact_fields, compliance_rules, status, version, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'active', 1, ?)
            """,
            (
                name.strip(),
                template["id"],
                objective.strip(),
                audience.strip(),
                json.dumps(template["fact_fields"], ensure_ascii=False),
                json.dumps(template["compliance_rules"], ensure_ascii=False),
                now,
            ),
        )
        connection.commit()
        project_id = cursor.lastrowid
    return get_project(database_file, project_id)


def update_project(
    database_file: Path,
    project_id: int,
    name: str | None = None,
    objective: str | None = None,
    audience: str | None = None,
    status: str | None = None,
) -> dict:
    project = get_project(database_file, project_id)
    new_name = name.strip() if name is not None else project["name"]
    new_objective = objective.strip() if objective is not None else project["objective"]
    new_audience = audience.strip() if audience is not None else project["audience"]
    new_status = status.strip() if status is not None else project.get("status", "active")
    now = utc_now()

    with connect(database_file) as connection:
        connection.execute(
            """
            UPDATE projects
            SET name = ?, objective = ?, audience = ?, status = ?, version = version + 1, updated_at = ?
            WHERE id = ?
            """,
            (new_name, new_objective, new_audience, new_status, now, project_id),
        )
        connection.commit()
    return get_project(database_file, project_id)


def delete_project(database_file: Path, project_id: int) -> None:
    get_project(database_file, project_id)
    with connect(database_file) as connection:
        record_count = connection.execute(
            "SELECT COUNT(*) AS total FROM workspace_records WHERE project_id = ?", (project_id,)
        ).fetchone()["total"]
        if record_count > 0:
            raise HTTPException(status_code=422, detail="项目下存在工作区记录，不能直接删除")

        connection.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        connection.commit()
