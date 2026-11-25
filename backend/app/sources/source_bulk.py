"""Preview and execute source operations against the same selection snapshot."""
import ipaddress
import json
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .. import config as settings, db as storage
from ..batches import projects, service as batches
from ..collection import runs
from ..errors import BusinessError
from . import sources

Id = Annotated[str, Field(min_length=1, max_length=100)]
JsonModel = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Filters(BaseModel):
    model_config = JsonModel
    q: str = Field(default="", max_length=500)
    category: str = Field(default="", max_length=1000)
    gallery: str = Field(default="", max_length=40)
    collected: str = Field(default="", max_length=10)


class Selection(BaseModel):
    model_config = JsonModel
    ids: list[Id] | None = None
    filters: Filters | None = None
    excluded: list[Id] = Field(default_factory=list)

    @model_validator(mode="after")
    def valid_scope(self):
        if self.filters is None and not self.ids:
            raise ValueError("请选择来源")
        if self.ids is not None and (self.filters is not None or self.excluded):
            raise ValueError("不能同时使用筛选和手动勾选")
        return self


class BulkRequest(BaseModel):
    model_config = JsonModel
    action: Literal["create_batch", "run_now", "pause", "resume", "set_policy"]
    selection: Selection
    name: str = Field(default="", max_length=200)
    target_images: int = Field(default=0, ge=0, le=1_000_000)
    project_id: str = Field(default=projects.UNGROUPED_PROJECT_ID, min_length=1, max_length=80)
    access_policy: Literal["auto", "credentials", "manual"] | None = None
    hosts_mode: Literal["keep", "replace", "clear"] = "keep"
    extra_hosts: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def valid_policy(self):
        if self.action != "set_policy":
            return self
        if not self.access_policy and self.hosts_mode == "keep":
            raise ValueError("请选择要修改的策略字段")
        if self.hosts_mode == "replace":
            hosts = []
            for value in re.split(r"[,，]", self.extra_hosts):
                host = value.strip().lower().rstrip(".")
                try:
                    address = ipaddress.ip_address(host)
                except ValueError:
                    host = host.encode("idna").decode()
                    labels = host.split(".")
                    if (len(labels) < 2 or not labels[-1].isalpha() and not labels[-1].startswith("xn--") or
                            host.endswith((".localhost", ".local", ".internal")) or
                            any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)):
                        raise ValueError("请输入以逗号分隔的公网媒体域名") from None
                else:
                    if not address.is_global or address.version != 4:
                        raise ValueError("请输入以逗号分隔的公网媒体域名")
                hosts.append(host)
            self.extra_hosts = ",".join(dict.fromkeys(hosts))
            if len(self.extra_hosts) > 1000:
                raise ValueError("媒体域过长")
        else:
            self.extra_hosts = ""
        return self


_ROWS = """SELECT s.id,s.name,s.url,s.access_policy,s.extra_hosts,g.state,g.paused,g.adapter_version,
    EXISTS (SELECT 1 FROM batch_sources bs WHERE bs.source_id=s.id AND bs.status IN ('queued','running')) AS active
    FROM sources s LEFT JOIN gallery_sources g ON g.source_id=s.id"""


def _reason(row, payload):
    if not row:
        return "来源不存在或已停用"
    action = payload.action
    if action == "set_policy":
        changed = (payload.access_policy is not None and payload.access_policy != row["access_policy"] or
                   payload.hosts_mode != "keep" and payload.extra_hosts != row["extra_hosts"])
        return "" if changed else "策略已是目标值"
    if action in {"create_batch", "run_now"}:
        if row["access_policy"] == "manual":
            return "来源仅允许人工接入"
        if row["active"]:
            return "来源已有采集任务"
    if action == "create_batch":
        if row["state"] not in {None, "legacy", "failed"}:
            return "已登记图库，请使用续采或重新验证"
        try:
            parts = urlsplit(row["url"].strip())
            if parts.scheme in {"http", "https"} and parts.hostname and not any(char.isspace() for char in row["url"].strip()):
                return ""
        except ValueError:
            pass
        return "来源没有可用于采集的单一网址"
    if row["state"] not in {"ready", "validated"} or not row["adapter_version"]:
        return "图库需要先验证"
    if action in {"pause", "resume"} and bool(row["paused"]) == (action == "pause"):
        return "定期续采已暂停" if action == "pause" else "定期续采已启用"
    return ""


def _matches(db, selection):
    if selection.filters is not None:
        where, args = sources.source_filters(**selection.filters.model_dump())
        return [(row["id"], row) for row in db.execute(_ROWS + where + " AND NOT (s.id=ANY(CAST(? AS text[]))) ORDER BY s.category,s.name,s.id",
                                                       (*args, selection.excluded))]
    ids = list(dict.fromkeys(selection.ids or []))
    rows = _by_id(db, ids)
    return [(source_id, rows.get(source_id)) for source_id in ids]


def _by_id(db, ids):
    return {row["id"]: row for row in db.execute(_ROWS + " WHERE s.deleted_at='' AND s.id=ANY(CAST(? AS text[]))", (ids,))}


def preview(payload: BulkRequest):
    with storage.connect() as db:
        if payload.action == "create_batch":
            projects.require_project(db, payload.project_id)
        items = [{"id": source_id, "name": row["name"] if row else source_id, "reason": _reason(row, payload)}
                 for source_id, row in _matches(db, payload.selection)]
        if not items:
            raise BusinessError(422, "当前没有匹配的来源")
        preview_id = str(uuid4())
        db.execute("DELETE FROM source_bulk_previews WHERE expires_at <= now()")
        db.execute("INSERT INTO source_bulk_previews(id,request_json,items_json) VALUES(?,CAST(? AS jsonb),CAST(? AS jsonb))",
                   (preview_id, payload.model_dump_json(exclude={"selection"}), json.dumps(items)))
    skipped = [item for item in items if item["reason"]]
    return {"id": preview_id, "selected": len(items), "eligible": len(items) - len(skipped), "skipped": skipped}


def execute(preview_id: str):
    with storage.connect() as db:
        snapshot = db.execute("""SELECT request_json,items_json,result_json FROM source_bulk_previews
            WHERE id=? AND expires_at > now() FOR UPDATE""", (preview_id,)).fetchone()
        if not snapshot:
            raise BusinessError(404, "批量预览已过期，请重新预览")
        if snapshot["result_json"] is not None:
            return snapshot["result_json"]
        items = snapshot["items_json"]
        ids = [item["id"] for item in items if not item["reason"]]
        payload = BulkRequest.model_validate(snapshot["request_json"] | {"selection": {"ids": [item["id"] for item in items]}})
        if payload.action in {"create_batch", "run_now", "pause", "resume"}:
            db.lock("gallery-schedule")
        db.lock(*(f"source:{source_id}" for source_id in ids))
        rows = _by_id(db, ids)
        result = {"selected": len(items), "applied": 0, "skipped": [], "batch_ids": []}
        eligible = []
        for item in items:
            source_id = item["id"]
            reason = item["reason"] or _reason(rows.get(source_id), payload)
            if reason:
                result["skipped"].append(item | {"reason": reason})
                continue
            eligible.append(item)
        if payload.action == "create_batch" and eligible:
            if not settings._public_profile("agent")["configured"]:
                raise BusinessError(503, "请先在设置页配置主 Agent 和子 Agent 模型")
            batch = batches.enqueue_manual_batch(db, payload, [item["id"] for item in eligible])
            result["batch_ids"].append(batch["id"])
            result["applied"] = len(eligible)
        elif payload.action == "set_policy" and eligible:
            changed = [item["id"] for item in eligible]
            db.execute("""UPDATE sources SET access_policy=COALESCE(?,access_policy),
                extra_hosts=COALESCE(?,extra_hosts),updated_at=? WHERE id=ANY(CAST(? AS text[]))""",
                       (payload.access_policy, None if payload.hosts_mode == "keep" else payload.extra_hosts, storage.now(), changed))
            result["applied"] = len(changed)
        else:
            for item in eligible:
                source_id = item["id"]
                if payload.action == "run_now":
                    try:
                        result["batch_ids"].append(runs._enqueue_source(db, source_id, revalidate=False))
                    except BusinessError as exc:
                        result["skipped"].append(item | {"reason": exc.detail})
                        continue
                elif not db.execute("""UPDATE gallery_sources SET paused=? WHERE source_id=?
                    AND state IN ('ready','validated') AND adapter_version>0""", (int(payload.action == "pause"), source_id)).rowcount:
                    result["skipped"].append(item | {"reason": "图库状态已变化"})
                    continue
                result["applied"] += 1
        db.execute("UPDATE source_bulk_previews SET result_json=CAST(? AS jsonb) WHERE id=?", (json.dumps(result), preview_id))
    return result
