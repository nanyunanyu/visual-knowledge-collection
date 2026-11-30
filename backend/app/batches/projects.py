from __future__ import annotations

from uuid import uuid4

from pydantic import BaseModel, Field

from ..errors import BusinessError
from .. import db as storage

UNGROUPED_PROJECT_ID = "ungrouped"


class ProjectInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class BatchProjectInput(BaseModel):
    project_id: str = Field(min_length=1, max_length=80)


def list_projects():
    with storage.connect() as db:
        rows = db.execute("""SELECT p.id,p.name,p.created_at,p.updated_at,COUNT(b.id) AS batch_count
            FROM projects p LEFT JOIN batches b ON b.project_id=p.id AND b.archived_at=''
            GROUP BY p.id ORDER BY CASE WHEN p.id=? THEN 0 ELSE 1 END,p.name""",
                          (UNGROUPED_PROJECT_ID,)).fetchall()
    return [storage.row_dict(row) for row in rows]


def create_project(payload: ProjectInput):
    name = payload.name.strip()
    if not name:
        raise BusinessError(422, "项目名称不能为空")
    with storage.connect() as db:
        db.lock("project-names")
        if db.execute("SELECT 1 FROM projects WHERE lower(name)=lower(?)", (name,)).fetchone():
            raise BusinessError(409, "项目名称已存在")
        project_id = str(uuid4())
        now = storage.now()
        db.execute("INSERT INTO projects(id,name,created_at,updated_at) VALUES(?,?,?,?)",
                   (project_id, name, now, now))
    return {"id": project_id, "name": name, "batch_count": 0}


def rename_project(project_id: str, payload: ProjectInput):
    name = payload.name.strip()
    if not name:
        raise BusinessError(422, "项目名称不能为空")
    if project_id == UNGROUPED_PROJECT_ID:
        raise BusinessError(409, "“未分组”是系统项目，不能重命名")
    with storage.connect() as db:
        db.lock("project-names")
        if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
            raise BusinessError(404, "项目不存在")
        if db.execute("SELECT 1 FROM projects WHERE lower(name)=lower(?) AND id!=?", (name, project_id)).fetchone():
            raise BusinessError(409, "项目名称已存在")
        db.execute("UPDATE projects SET name=?,updated_at=? WHERE id=?", (name, storage.now(), project_id))
    return {"id": project_id, "name": name}


def delete_project(project_id: str):
    if project_id == UNGROUPED_PROJECT_ID:
        raise BusinessError(409, "“未分组”是系统项目，不能删除")
    with storage.connect() as db:
        db.lock("project-names")
        if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
            raise BusinessError(404, "项目不存在")
        moved = db.execute("SELECT COUNT(*) FROM batches WHERE project_id=?", (project_id,)).fetchone()[0]
        db.execute("UPDATE batches SET project_id=? WHERE project_id=?", (UNGROUPED_PROJECT_ID, project_id))
        db.execute("DELETE FROM projects WHERE id=?", (project_id,))
    return {"ok": True, "moved_batches": moved}


def assign_batch(batch_id: str, payload: BatchProjectInput):
    with storage.connect() as db:
        if not db.execute("SELECT 1 FROM batches WHERE id=?", (batch_id,)).fetchone():
            raise BusinessError(404, "批次不存在")
        if not db.execute("SELECT 1 FROM projects WHERE id=?", (payload.project_id,)).fetchone():
            raise BusinessError(422, "目标项目不存在")
        db.execute("UPDATE batches SET project_id=? WHERE id=?", (payload.project_id, batch_id))
        name = db.execute("SELECT name FROM projects WHERE id=?", (payload.project_id,)).fetchone()[0]
    return {"ok": True, "project_id": payload.project_id, "project_name": name}


def require_project(db: storage.Transaction, project_id: str | None) -> str:
    project_id = project_id or UNGROUPED_PROJECT_ID
    if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
        raise BusinessError(422, "项目不存在")
    return project_id
