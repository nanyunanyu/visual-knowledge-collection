from __future__ import annotations

import base64
import io
import json
import re
import time
from typing import Any, Literal
from uuid import uuid4
from PIL import Image
from ..errors import BusinessError
from .. import constants, prompts, workers
from ..infrastructure import fetch, provider
from ..records import service as records
from .. import db as storage
from .. import config as config_store
from ..jobs import repository as jobs
from ..repositories import vision as vision_store

class _DraftProblem(Exception):
    def __init__(self, reason: str, han: int, draft: dict | None):
        super().__init__(reason)
        self.reason = reason
        self.han = han
        self.draft = draft

def _same_major(left: str, right: str) -> bool:
    if not left or not right:
        return False
    if left == right:
        return True
    group = constants.VISION_CATEGORIES.get(left)
    return bool(group) and group == constants.VISION_CATEGORIES.get(right)

def _han_count(value: str) -> int:
    return len(re.findall(r"[\u4e00-\u9fff]", value))


def _annotation_hash(discipline: str, subfield: str, image_type: str, knowledge_point: str, description: str) -> str:
    return vision_store.annotation_hash(discipline, subfield, image_type, knowledge_point, description)


def _decode_issues(raw: str) -> list[dict[str, str]]:
    return vision_store.decode_issues(raw)


def _accept_generation(parsed: dict, vision) -> dict:
    if parsed.get("supported") is False:
        reason = str(parsed.get("reason") or parsed.get("image_issue") or "").strip()[:300]
        if reason and reason.lower() not in {"无", "none", "null"}:
            raise BusinessError(502, f"图片可见依据不足或存在错误：{reason}")
        raise BusinessError(502, "图片可见依据不足，无法生成有解析深度的知识点")
    if parsed.get("supported") is not True:
        raise _DraftProblem("模型未返回可解析的知识点 JSON", 0, None)

    def text(key: str, minimum: int, maximum: int) -> str:
        value = parsed.get(key)
        if not isinstance(value, str) or not minimum <= len(value.strip()) <= maximum:
            raise ValueError(key)
        return value.strip()

    try:
        knowledge_point = text("knowledge_point", 4, 300)
        evidence = text("image_evidence", 45, 4000)
        explanation = text("explanation", 1, 5000)
    except ValueError as exc:
        raise _DraftProblem("模型未返回可解析的知识点 JSON", 0, parsed) from exc
    raw_issue = parsed.get("image_issue")
    image_issue = ""
    if isinstance(raw_issue, str):
        cleaned_issue = raw_issue.strip()
        if cleaned_issue and cleaned_issue.lower() not in {"无", "没有", "无明显错误", "未发现错误", "未见错误", "正常", "none", "n/a", "null"}:
            image_issue = cleaned_issue[:1000]
    han = _han_count(explanation)
    draft = {"supported": True, "image_issue": image_issue, "knowledge_point": knowledge_point,
             "image_evidence": evidence, "explanation": explanation, "evidence_anchors": parsed.get("evidence_anchors")}
    if han < 150:
        raise _DraftProblem("解析正文不足 150 个汉字", han, draft)

    def alphanumeric(value: str) -> str:
        return re.sub(r"[\s\W_]", "", value)

    evidence_text, explanation_text = alphanumeric(evidence), alphanumeric(explanation)
    sentences = [alphanumeric(part) for part in re.split(r"[。！？；;\n]", evidence + "\n" + explanation)]
    repeated = [part for part in sentences if len(part) >= 8]
    if len(evidence_text) < 40:
        raise _DraftProblem("图像依据不足", han, draft)
    if len(explanation_text) < 90 or len(set(repeated)) < 3 or len(set(repeated)) < len(repeated) * 0.75:
        raise _DraftProblem("解析正文有重复句子", han, draft)
    if evidence_text in explanation_text or explanation_text in evidence_text:
        raise _DraftProblem("图像依据与解析正文互相整段包含", han, draft)
    if knowledge_point in {*constants.VISION_CATEGORIES, *constants.VISION_SUBJECTS, vision["image_type"], "待生成", "知识点", "图片描述"}:
        raise _DraftProblem("主知识点过宽", han, draft)
    return {"discipline": constants.VISION_CATEGORIES[vision["subject"]], "subfield": vision["subject"],
            "image_type": vision["image_type"], "knowledge_point": knowledge_point,
            "description": f"图像依据：{evidence}\n知识解析：{explanation}", "image_issue": image_issue}


def _accept_audit(parsed: dict) -> dict:
    passed = parsed.get("passed")
    if type(passed) is not bool:
        raise ValueError("passed")
    summary = str(parsed.get("summary") or "").strip()[:1000]
    fix_instruction = str(parsed.get("fix_instruction") or "").strip()[:2000]
    raw_issues = parsed.get("blocking_issues")
    if raw_issues is None:
        raw_issues = []
    if not isinstance(raw_issues, list):
        raise ValueError("blocking_issues")
    issues: list[dict[str, str]] = []
    trivial = {"无", "没有", "无阻断项", "未发现阻断项", "无错误", "none", "n/a", "null"}
    for entry in raw_issues:
        if isinstance(entry, str):
            detail = entry.strip()
            if detail and detail.lower() not in trivial:
                issues.append({"category": "阻断项", "detail": detail[:500]})
        elif isinstance(entry, dict):
            category = str(entry.get("category") or entry.get("type") or "阻断项").strip()[:60] or "阻断项"
            detail = str(entry.get("detail") or entry.get("reason") or entry.get("message") or "").strip()
            if detail and detail.lower() not in trivial:
                issues.append({"category": category, "detail": detail[:500]})
    if passed and issues:
        passed = False
    if not passed and not issues:
        if not summary:
            raise ValueError("blocking_issues")
        issues = [{"category": "阻断项", "detail": summary[:500]}]
    if passed and not summary:
        summary = "模型审核通过，未发现阻断项。"
    if not passed and not summary:
        summary = issues[0]["detail"]
    if not passed and not fix_instruction:
        fix_instruction = "；".join(item["detail"] for item in issues[:3])
    return {"passed": passed, "blocking_issues": issues, "summary": summary, "fix_instruction": fix_instruction}


def _expansion_prompt(prompt: str, problem: _DraftProblem) -> str:
    shown = json.dumps(problem.draft, ensure_ascii=False) if problem.draft else ""
    overrides = prompts._stored_overrides()
    template = prompts.raw_template("vision_expansion", overrides=overrides)
    suffix = "" if "{{draft}}" in template else f"\n上一稿：{shown}"
    body = prompts.render_prompt(
        "vision_expansion",
        {"reason": problem.reason, "han_count": str(problem.han), "draft": shown},
        suffix=suffix,
        overrides=overrides,
    )
    return f"{prompt}\n\n{body}"


def _audit_fix_prompt(base_prompt: str, fix_context: dict[str, Any]) -> str:
    shown = json.dumps(fix_context.get("draft") or {}, ensure_ascii=False)
    issues_lines = [
        f"- [{item.get('category', '阻断项')}] {item.get('detail', '')}"
        for item in (fix_context.get("blocking_issues") or [])
        if item.get("detail")
    ]
    blocking_text = "\n".join(issues_lines) or str(fix_context.get("summary") or "模型审核发现阻断项")
    instruction = str(fix_context.get("fix_instruction") or fix_context.get("summary") or "请对照原图消除上述阻断项。")
    overrides = prompts._stored_overrides()
    template = prompts.raw_template("vision_audit_fix", overrides=overrides)
    suffix = "" if "{{draft}}" in template else f"\n上一稿：{shown}"
    body = prompts.render_prompt(
        "vision_audit_fix",
        {"blocking_issues": blocking_text, "fix_instruction": instruction, "draft": shown},
        suffix=suffix,
        overrides=overrides,
    )
    return f"{base_prompt}\n\n{body}"


def model_settings() -> tuple[str, str, str]:
    profile = config_store._profile("vision")
    api_key, model = profile["api_key"], profile["model"]
    if not api_key or not model:
        raise BusinessError(503, "尚未配置视觉模型，请前往设置页填写视觉模型连接。")
    return config_store._provider_base_url(profile["base_url"]), api_key, model


def audit_model_settings() -> tuple[str, str, str, str]:
    profile = config_store._effective_audit_profile()
    api_key, model = profile["_api_key"], profile["effective_model"]
    if not api_key or not model:
        raise BusinessError(503, "尚未配置审核模型或视觉模型，请前往设置页填写模型连接。")
    return (
        config_store._provider_base_url(profile["effective_base_url"]),
        api_key,
        model,
        profile["effective_reasoning_effort"],
    )


def _encode_image(stored_file: str, image_bytes: bytes | None, *, edge: int, quality: int) -> str:
    try:
        with Image.open(io.BytesIO(image_bytes) if image_bytes is not None else storage.IMAGE_DIR / stored_file) as image:
            image.thumbnail((edge, edge))
            out = io.BytesIO()
            image.convert("RGB").save(out, format="JPEG", quality=quality)
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise BusinessError(409, "本地图片缺失或无法读取") from exc
    return base64.b64encode(out.getvalue()).decode("ascii")


def _call_responses(
    base: str,
    api_key: str,
    model: str,
    effort: str,
    action: str,
    prompt: str,
    encoded: str,
    max_output_tokens: int,
    usage: dict,
) -> dict:
    body = {
        # This gateway returns an empty event stream when streaming is off, and only
        # generates text when the request asks for a stream.
        "model": model, "stream": True, "store": False,
        # The gateway bills reasoning and the JSON answer against the same limit.
        "max_output_tokens": max_output_tokens,
        "reasoning": {"effort": effort},
        "input": [{"role": "user", "content": [
            {"type": "input_text", "text": prompt},
            {"type": "input_image", "image_url": f"data:image/jpeg;base64,{encoded}"},
        ]}],
    }
    usage["requested"] = True
    result = None
    for attempt in range(2):
        try:
            result = provider._provider_request(base + "/responses", api_key, action, body, timeout=180)
            break
        except BusinessError as exc:
            transient = fetch.is_transient_error(exc.__cause__ or exc)
            if attempt or not (transient or "事件流没有可用内容" in str(exc.detail)):
                raise
            if transient:
                time.sleep(1)
    if result is None:
        raise BusinessError(502, f"{action}失败：模型返回的事件流没有可用内容")
    reported = provider.normalized_usage(result.get("usage"))
    for field in ("prompt_tokens", "completion_tokens"):
        value = reported.get(field)
        if type(value) is int and 0 <= value <= 2**31:
            usage[field] = usage.get(field, 0) + value
        else:
            usage.setdefault(field, 0)
    return result


def _parse_json_dict(result: dict) -> dict:
    content = provider.response_answer(result)
    if not content:
        raise ValueError
    parsed = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.I))
    if not isinstance(parsed, dict):
        raise ValueError
    return parsed


def _vision_call(vision, stage: str, settings: tuple[str, str, str], usage: dict, *,
                 image_bytes: bytes | None = None, fix_context: dict[str, Any] | None = None) -> dict:
    base, api_key, model = settings
    recognition = stage == "recognition"
    encoded = _encode_image(
        dict(vision).get("stored_file", ""),
        image_bytes,
        edge=1024 if recognition else 1600,
        quality=78 if recognition else 88,
    )
    context = json.loads(dict(vision).get("target_context") or "{}")
    context_label = json.dumps(context, ensure_ascii=False)
    gen_suffix = '\n只返回 JSON：{"supported":true,"image_issue":"无或具体图片错误说明","knowledge_point":"...","image_evidence":"...","explanation":"...","reason":""}'
    if recognition:
        subjects = "、".join(constants.VISION_CATEGORIES)
        prompt = prompts.render_prompt(
            "vision_recognition",
            {"subjects": subjects, "context_label": context_label},
            suffix='\n只返回 JSON：{"relevance":"related|unrelated|uncertain","reason":"...","subject":"...","image_type":"..."}',
        )
    else:
        classification = json.dumps({"学科": vision["subject"], "图像类型": vision["image_type"]}, ensure_ascii=False)
        base_prompt = prompts.render_prompt(
            "vision_generation",
            {"classification": classification, "context_label": context_label},
            suffix=gen_suffix,
        )
        prompt = _audit_fix_prompt(base_prompt, fix_context) if (stage == "audit_fix" and fix_context) else base_prompt

    action = "视觉识别" if recognition else ("知识点修正" if stage == "audit_fix" else "知识点生成")
    effort = config_store._vision_reasoning_effort()
    max_tokens = 16384 if recognition else 32768
    active_prompt = prompt
    problem: _DraftProblem | None = None
    for index in range(1 if recognition else 2):
        result = _call_responses(base, api_key, model, effort, action, active_prompt, encoded, max_tokens, usage)
        try:
            parsed = _parse_json_dict(result)

            def text(key: str, minimum: int, maximum: int) -> str:
                value = parsed.get(key)
                if not isinstance(value, str) or not minimum <= len(value.strip()) <= maximum:
                    raise ValueError
                return value.strip()

            if recognition:
                relevance = text("relevance", 1, 20)
                if relevance not in {"related", "unrelated", "uncertain"}:
                    raise ValueError
                reason = text("reason", 1, 500)
                subject = text("subject", 1, 100) if relevance == "related" else ""
                image_type = text("image_type", 1, 100) if relevance == "related" else ""
                if relevance == "related":
                    if subject not in constants.VISION_CATEGORIES or len(reason) < 12:
                        raise ValueError
                    target = context.get("subject") or ""
                    if target and subject != target and not _same_major(subject, target):
                        return {"relevance": "unrelated", "reason": f"与目标学科不符：{reason}", "subject": "", "image_type": ""}
                return {"relevance": relevance, "reason": reason, "subject": subject, "image_type": image_type}
            return _accept_generation(parsed, vision)
        except BusinessError:
            raise
        except _DraftProblem as exc:
            problem = exc
        except (KeyError, IndexError, TypeError, ValueError):
            problem = _DraftProblem("模型未返回符合要求的结构化识别结果" if recognition else "模型未返回可解析的知识点 JSON", 0, None)
        if recognition or index == 1 or problem is None:
            break
        active_prompt = _expansion_prompt(prompt, problem)
    if recognition:
        raise BusinessError(502, "模型未返回符合要求的结构化识别结果")
    if problem is None:
        raise BusinessError(502, f"{action}失败：模型返回的事件流没有可用内容")
    raise BusinessError(502, f"{problem.reason}（实测 {problem.han} 个汉字）")


def _audit_call(vision, annotation: dict[str, Any], settings: tuple[str, str, str, str], usage: dict, *,
                image_bytes: bytes | None = None) -> dict:
    base, api_key, model, effort = settings
    encoded = _encode_image(dict(vision).get("stored_file", ""), image_bytes, edge=1600, quality=88)
    context = json.loads(dict(vision).get("target_context") or "{}")
    classification = json.dumps({
        "大类": annotation["discipline"],
        "学科": annotation["subfield"],
        "图像类型": annotation["image_type"],
    }, ensure_ascii=False)
    annotation_payload = {
        "knowledge_point": annotation["knowledge_point"],
        "description": annotation["description"],
    }
    if annotation.get("image_issue"):
        annotation_payload["image_issue"] = annotation["image_issue"]
    prompt = prompts.render_prompt(
        "vision_audit",
        {
            "classification": classification,
            "annotation": json.dumps(annotation_payload, ensure_ascii=False),
            "context_label": json.dumps(context, ensure_ascii=False),
        },
        suffix='\n只返回 JSON：{"passed":true,"blocking_issues":[{"category":"图片有误未指出|知识点错误|过度推理|图文不符|图像不可用","detail":"..."}],"summary":"...","fix_instruction":"..."}',
    )
    result = _call_responses(base, api_key, model, effort, "模型审核", prompt, encoded, 16384, usage)
    try:
        parsed = _parse_json_dict(result)
        return _accept_audit(parsed)
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise BusinessError(502, "模型审核失败：未返回符合要求的结构化审核结果") from exc

def _screen_image(blob: bytes, context: dict, settings: tuple[str, str, str], *, stage: str) -> dict:
    usage: dict = {}
    status = "failed"
    try:
        result = _vision_call({"target_context": json.dumps(context, ensure_ascii=False)}, "recognition", settings, usage,
                              image_bytes=blob)
        status = "succeeded"
        return result
    finally:
        if usage.get("requested"):
            with storage.connect() as db:
                db.execute("""INSERT INTO model_usage(record_id,model,input_tokens,output_tokens,status,created_at,stage)
                    VALUES('',?,?,?,?,?,?)""", (settings[2], usage.get("prompt_tokens", 0),
                                               usage.get("completion_tokens", 0), status, storage.now(), stage))

def _suggestion_from_vision(vision) -> dict[str, Any]:
    raw = json.loads(vision["suggestion_json"]) if vision["suggestion_json"] else None
    if isinstance(raw, dict):
        return {
            "discipline": raw.get("discipline") or vision["discipline"],
            "subfield": raw.get("subfield") or vision["subfield"],
            "image_type": raw.get("image_type") or vision["image_type"] or vision["record_image_type"],
            "knowledge_point": raw.get("knowledge_point") or vision["knowledge_point"],
            "description": raw.get("description") or vision["description"],
            "image_issue": vision["image_issue"],
        }
    return {
        "discipline": vision["discipline"],
        "subfield": vision["subfield"],
        "image_type": vision["record_image_type"] or vision["image_type"],
        "knowledge_point": vision["knowledge_point"],
        "description": vision["description"],
        "image_issue": vision["image_issue"],
    }


def _draft_from_annotation(annotation: dict[str, Any]) -> dict[str, Any]:
    return {
        "knowledge_point": annotation["knowledge_point"],
        "description": annotation["description"],
        "image_issue": annotation.get("image_issue", ""),
    }


def _vision_result(vision, *, applied: bool = False) -> dict:
    raw = json.loads(vision["suggestion_json"]) if vision["suggestion_json"] else None
    suggestion = (
        {key: raw[key] for key in ("discipline", "subfield", "image_type", "knowledge_point", "description") if key in raw}
        if isinstance(raw, dict)
        else None
    )
    audit_status = vision["effective_audit_status"] if "effective_audit_status" in vision.keys() else vision["audit_status"]
    return {
        "vision_state": vision["vision_state"],
        "vision_note": vision["reason"],
        "vision_error": vision["error"],
        "suggestion": suggestion,
        "applied": applied,
        "image_issue": vision["image_issue"],
        "audit_status": audit_status,
        "suggestion_audit_status": vision["audit_status"],
        "audit_summary": vision["audit_summary"],
        "audit_issues": _decode_issues(vision["audit_issues_json"]),
        "audit_fix_instruction": vision["audit_fix_instruction"],
        "audit_model": vision["audit_model"],
        "audit_attempts": vision["audit_attempts"],
        "audited_at": vision["audited_at"],
    }


def _record_audit_outcome(vision_row) -> dict[str, Any]:
    base = _vision_result(vision_row)
    return {
        "audit_status": base["audit_status"],
        "audit_summary": base["audit_summary"],
        "audit_issues": base["audit_issues"],
        "audit_fix_instruction": base["audit_fix_instruction"],
        "audit_model": base["audit_model"],
        "audit_attempts": base["audit_attempts"],
        "audited_at": base["audited_at"],
        "vision_state": base["vision_state"],
        "vision_error": base["vision_error"],
    }


def _process_vision(record_id: str, settings: tuple[str, str, str], *, mode: Literal["inline", "retry", "single", "recheck"]):
    recheck = mode == "recheck"
    with storage.connect() as db:
        db.lock(f"record:{record_id}", "vision-review")
        if mode == "single":
            record = records.get_record(db, record_id)
            if record["quality"] == "reject":
                raise BusinessError(409, "图片无法通过本地检查，不能提交 AI")
            db.execute("INSERT INTO record_vision(record_id) VALUES(?) ON CONFLICT DO NOTHING", (record_id,))
        if recheck:
            db.execute("""INSERT INTO record_vision(record_id,automatic) VALUES(?,1) ON CONFLICT DO NOTHING""", (record_id,))
        vision = vision_store.get(db, record_id)
        eligibility = "recheck_eligible" if recheck else "eligible"
        if not vision or (mode != "single" and not vision[eligibility]):
            return None
        if vision["active_stage"]:
            if mode == "single":
                raise BusinessError(409, "该图片正在进行 AI 处理")
            return None
        if mode == "single" and db.execute("""SELECT 1 FROM batch_vision_jobs
                WHERE batch_id=? AND status='running' AND (kind='recheck' OR ?)""", (vision["batch_id"], vision["eligible"])).fetchone():
            raise BusinessError(409, "该批次正在执行 AI 任务")
        single_regenerate = mode == "single" and vision["generation"] == "succeeded" and vision["audit_status"] == "blocked"
        if not recheck and not single_regenerate and (
            vision["relevance"] in ("unrelated", "uncertain")
            or (vision["generation"] == "succeeded" and vision["audit_status"] == "passed")
            or (mode != "single" and vision["generation"] == "succeeded" and vision["audit_status"] == "blocked")
        ):
            return _vision_result(vision)
        if mode == "inline":
            if vision["relevance"] not in {"pending", "related"} or vision["generation"] == "failed" or vision["audit_status"] == "failed":
                return None
            if db.execute("SELECT 1 FROM batches WHERE id=? AND status='cancelled'", (vision["batch_id"],)).fetchone():
                return None
            if db.execute("SELECT 1 FROM batch_vision_jobs WHERE batch_id=? AND status='running'", (vision["batch_id"],)).fetchone():
                return None
            if db.execute("SELECT 1 FROM review_vision_queue WHERE record_id=?", (record_id,)).fetchone():
                return None
        if mode == "single" and db.execute("SELECT 1 FROM review_vision_queue WHERE record_id=?", (record_id,)).fetchone():
            raise BusinessError(409, "该图片已在图文审核的 AI 批量任务中")
        if recheck:
            stage = "recognition"
            db.execute("""UPDATE record_vision SET relevance='pending',generation='pending',
                audit_status='pending',audit_target='record',audit_summary='',audit_issues_json='[]',
                audit_fix_instruction='',audit_model='',audit_attempts=0,audited_at='',audited_content_hash='',
                image_issue='',suggestion_json='',reason='',subject='',image_type='' WHERE record_id=?""", (record_id,))
        elif single_regenerate or (vision["relevance"] == "related" and vision["generation"] != "succeeded"):
            stage = "generation"
            if single_regenerate:
                db.execute("""UPDATE record_vision SET generation='pending',audit_status='pending',
                    audit_summary='',audit_issues_json='[]',audit_fix_instruction='',audit_attempts=0
                    WHERE record_id=?""", (record_id,))
        elif vision["relevance"] == "related" and vision["generation"] == "succeeded":
            stage = "audit"
        else:
            stage = "recognition"
        attempt = jobs.current_attempt.get()
        db.execute("UPDATE record_vision SET active_stage=?,active_job_id=?,error='' WHERE record_id=?",
                   (stage, attempt[0] if attempt else None, record_id))
        vision = vision_store.get(db, record_id)
    revision, apply_annotation = vision["revision"], bool(vision[eligibility])
    candidate: dict[str, Any] | None = _suggestion_from_vision(vision) if stage == "audit" else None
    pending_fix: dict[str, Any] | None = None

    while True:
        usage: dict = {}
        problem = None
        result: dict = {}
        used_model = settings[2]
        try:
            if stage == "audit":
                audit_settings = audit_model_settings()
                used_model = audit_settings[2]
                assert candidate is not None
                result = _audit_call(vision, candidate, audit_settings, usage)
            else:
                result = _vision_call(vision, stage, settings, usage, fix_context=pending_fix)
        except BusinessError as exc:
            problem = exc
        except Exception:
            problem = BusinessError(502, "视觉处理意外失败，请稍后补跑")

        # Serialize with human saves but never hold a database write lock during the model request.
        with storage.connect() as db:
            db.lock(f"record:{record_id}")
            current = vision_store.get(db, record_id)
            if usage.get("requested"):
                db.execute("""INSERT INTO model_usage(record_id,model,input_tokens,output_tokens,status,created_at,stage)
                    VALUES(?,?,?,?,?,?,?)""", (record_id, used_model, usage.get("prompt_tokens", 0),
                    usage.get("completion_tokens", 0), "failed" if problem else "succeeded", storage.now(), stage))
            if not current:
                return None
            if current["revision"] != revision or (apply_annotation and not current[eligibility]):
                db.execute("UPDATE record_vision SET active_stage='',active_job_id=NULL WHERE record_id=?", (record_id,))
                return {**_vision_result(vision_store.get(db, record_id)), "discarded": True}
            if problem:
                detail = config_store._redact_secrets(str(problem.detail))[:1000]
                if stage == "recognition":
                    db.execute("UPDATE record_vision SET relevance='failed',active_stage='',active_job_id=NULL,error=? WHERE record_id=?",
                               (detail, record_id))
                elif stage in ("generation", "audit_fix"):
                    db.execute("UPDATE record_vision SET generation='failed',active_stage='',active_job_id=NULL,error=? WHERE record_id=?",
                               (detail, record_id))
                else:
                    db.execute("UPDATE record_vision SET audit_status='failed',active_stage='',active_job_id=NULL,error=? WHERE record_id=?",
                               (detail, record_id))
                records.log_event(db, record_id, f"vision_{stage}_failed", detail)
                return _vision_result(vision_store.get(db, record_id))
            if stage == "recognition":
                active = "generation" if result["relevance"] == "related" else ""
                if mode == "inline" and db.execute("SELECT status FROM batches WHERE id=?", (current["batch_id"],)).fetchone()[0] == "cancelled":
                    active = ""
                db.execute("""UPDATE record_vision SET relevance=:relevance,reason=:reason,subject=:subject,
                    image_type=:image_type,active_stage=:active,
                    active_job_id=CASE WHEN :active='' THEN NULL ELSE active_job_id END,standard_version=GREATEST(standard_version,:standard) WHERE record_id=:id""",
                           {**result, "active": active, "id": record_id,
                            "standard": constants.VISION_STANDARD if result["relevance"] != "related" else 0})
                vision = vision_store.get(db, record_id)
                if not active:
                    return _vision_result(vision)
                stage = "generation"
            elif stage in ("generation", "audit_fix"):
                candidate = result
                suggestion_payload = {
                    key: result[key] for key in ("discipline", "subfield", "image_type", "knowledge_point", "description")
                }
                if stage == "generation":
                    db.execute("""UPDATE record_vision SET generation='succeeded',active_stage='audit',
                        suggestion_json=?,image_issue=?,audit_status='pending',audit_attempts=0,error='' WHERE record_id=?""",
                        (json.dumps(suggestion_payload, ensure_ascii=False), result.get("image_issue", ""), record_id))
                else:
                    db.execute("""UPDATE record_vision SET generation='succeeded',active_stage='audit',
                        suggestion_json=?,image_issue=?,audit_status='pending',error='' WHERE record_id=?""",
                        (json.dumps(suggestion_payload, ensure_ascii=False), result.get("image_issue", ""), record_id))
                vision = vision_store.get(db, record_id)
                pending_fix = None
                stage = "audit"
            else:
                assert candidate is not None
                next_attempts = int(current["audit_attempts"] or 0) + 1
                issues_json = json.dumps(result["blocking_issues"], ensure_ascii=False)
                if not result["passed"] and next_attempts == 1:
                    db.execute("""UPDATE record_vision SET audit_status='pending',audit_summary=?,audit_issues_json=?,
                        audit_fix_instruction=?,audit_model=?,audit_attempts=1,active_stage='generation',error='' WHERE record_id=?""",
                        (result["summary"], issues_json, result["fix_instruction"], used_model, record_id))
                    records.log_event(db, record_id, "vision_audit_retry", result["summary"])
                    vision = vision_store.get(db, record_id)
                    pending_fix = {
                        "draft": _draft_from_annotation(candidate),
                        "blocking_issues": result["blocking_issues"],
                        "fix_instruction": result["fix_instruction"],
                        "summary": result["summary"],
                    }
                    stage = "audit_fix"
                    continue
                final_status = "passed" if result["passed"] else "blocked"
                audit_target = "record" if apply_annotation else "suggestion"
                content_hash = _annotation_hash(
                    candidate["discipline"], candidate["subfield"], candidate["image_type"],
                    candidate["knowledge_point"], candidate["description"],
                )
                now_stamp = storage.now()
                if apply_annotation:
                    db.execute("""UPDATE records SET discipline=:discipline,subfield=:subfield,image_type=:image_type,
                        knowledge_point=:knowledge_point,description=:description,updated_at=:now WHERE id=:id""",
                        {**candidate, "now": now_stamp, "id": record_id})
                    records.log_event(db, record_id, "model_generated", settings[2])
                db.execute("""UPDATE record_vision SET standard_version=?,audit_status=?,audit_target=?,audit_summary=?,
                    audit_issues_json=?,audit_fix_instruction=?,audit_model=?,audit_attempts=?,audited_at=?,
                    audited_content_hash=?,active_stage='',active_job_id=NULL,error='' WHERE record_id=?""",
                    (constants.VISION_STANDARD, final_status, audit_target, result["summary"], issues_json,
                     result["fix_instruction"] if final_status == "blocked" else "", used_model, next_attempts,
                     now_stamp, content_hash, record_id))
                records.log_event(db, record_id, f"vision_audit_{final_status}", result["summary"])
                return _vision_result(vision_store.get(db, record_id), applied=apply_annotation)


def _process_audit(record_id: str, settings: tuple[str, str, str, str], *, mode: Literal["single", "review"] = "single"):
    with storage.connect() as db:
        db.lock(f"record:{record_id}", "vision-review")
        record = records.get_record(db, record_id)
        if record["quality"] == "reject":
            if mode == "single":
                raise BusinessError(409, "图片无法通过本地检查，不能提交 AI")
            return None
        if not record["knowledge_point"].strip() or record["knowledge_point"].strip() == "待生成" or not record["description"].strip():
            if mode == "single":
                raise BusinessError(409, "该记录尚未生成或填写知识点，请先生成或填写后再审核")
            return None
        db.execute("INSERT INTO record_vision(record_id,automatic) VALUES(?,0) ON CONFLICT DO NOTHING", (record_id,))
        vision = vision_store.get(db, record_id)
        if not vision:
            return None
        if vision["active_stage"]:
            if mode == "single":
                raise BusinessError(409, "该图片正在进行 AI 处理")
            return None
        if mode == "single" and db.execute("""SELECT 1 FROM batch_vision_jobs
                WHERE batch_id=? AND status='running' AND (kind='recheck' OR ?)""", (vision["batch_id"], vision["eligible"])).fetchone():
            raise BusinessError(409, "该批次正在执行 AI 任务")
        if mode == "single" and db.execute("SELECT 1 FROM review_vision_queue WHERE record_id=?", (record_id,)).fetchone():
            raise BusinessError(409, "该图片已在图文审核的 AI 批量任务中")
        attempt = jobs.current_attempt.get()
        db.execute("UPDATE record_vision SET active_stage='audit',active_job_id=?,error='' WHERE record_id=?",
                   (attempt[0] if attempt else None, record_id))
        vision = vision_store.get(db, record_id)
    revision = vision["revision"]
    annotation = {
        "discipline": vision["discipline"],
        "subfield": vision["subfield"],
        "image_type": vision["record_image_type"] or vision["image_type"],
        "knowledge_point": vision["knowledge_point"],
        "description": vision["description"],
        "image_issue": vision["image_issue"],
    }
    content_hash = _annotation_hash(
        annotation["discipline"], annotation["subfield"], annotation["image_type"],
        annotation["knowledge_point"], annotation["description"],
    )
    usage: dict = {}
    problem = None
    result: dict = {}
    try:
        result = _audit_call(vision, annotation, settings, usage)
    except BusinessError as exc:
        problem = exc
    except Exception:
        problem = BusinessError(502, "模型审核意外失败，请稍后重试")

    with storage.connect() as db:
        db.lock(f"record:{record_id}")
        current = vision_store.get(db, record_id)
        if usage.get("requested"):
            db.execute("""INSERT INTO model_usage(record_id,model,input_tokens,output_tokens,status,created_at,stage)
                VALUES(?,?,?,?,?,?,?)""", (record_id, settings[2], usage.get("prompt_tokens", 0),
                usage.get("completion_tokens", 0), "failed" if problem else "succeeded", storage.now(), "audit"))
        if not current:
            return None
        current_hash = _annotation_hash(
            current["discipline"], current["subfield"], current["record_image_type"] or current["image_type"],
            current["knowledge_point"], current["description"],
        )
        if current["revision"] != revision or current_hash != content_hash:
            db.execute("UPDATE record_vision SET active_stage='',active_job_id=NULL WHERE record_id=?", (record_id,))
            return {**_record_audit_outcome(vision_store.get(db, record_id)), "discarded": True}
        if problem:
            detail = config_store._redact_secrets(str(problem.detail))[:1000]
            db.execute("UPDATE record_vision SET audit_status='failed',active_stage='',active_job_id=NULL,error=? WHERE record_id=?",
                       (detail, record_id))
            records.log_event(db, record_id, "vision_audit_failed", detail)
            return _record_audit_outcome(vision_store.get(db, record_id))
        final_status = "passed" if result["passed"] else "blocked"
        issues_json = json.dumps(result["blocking_issues"], ensure_ascii=False)
        now_stamp = storage.now()
        db.execute("""UPDATE record_vision SET audit_status=?,audit_target='record',audit_summary=?,
            audit_issues_json=?,audit_fix_instruction=?,audit_model=?,audit_attempts=audit_attempts+1,
            audited_at=?,audited_content_hash=?,active_stage='',active_job_id=NULL,error='' WHERE record_id=?""",
            (final_status, result["summary"], issues_json,
             result["fix_instruction"] if final_status == "blocked" else "",
             settings[2], now_stamp, content_hash, record_id))
        records.log_event(db, record_id, f"vision_audit_{final_status}", result["summary"])
        return _record_audit_outcome(vision_store.get(db, record_id))


def generate_record(record_id: str):
    with storage.connect() as db:
        records.get_record(db, record_id)
    job_id = submit_single_vision(record_id)
    from ..jobs.service import wait_for_job

    return wait_for_job(job_id)


def audit_record(record_id: str):
    with storage.connect() as db:
        records.get_record(db, record_id)
    job_id = submit_single_audit(record_id)
    from ..jobs.service import wait_for_job

    return wait_for_job(job_id)


def submit_single_vision(record_id):
    model_settings()
    audit_model_settings()
    with storage.connect() as db:
        db.lock(f"record:{record_id}", "vision-review")
        record = records.get_record(db, record_id)
        if record["quality"] == "reject":
            raise BusinessError(409, "图片无法通过本地检查，不能提交 AI")
        return workers.submit(db, "vision_single", scope=f"record:{record_id}",
                              record_id=record_id, batch_id=record["batch_id"], total=1)


def submit_single_audit(record_id):
    audit_model_settings()
    with storage.connect() as db:
        db.lock(f"record:{record_id}", "vision-review")
        record = records.get_record(db, record_id)
        if record["quality"] == "reject":
            raise BusinessError(409, "图片无法通过本地检查，不能提交 AI")
        if not record["knowledge_point"].strip() or record["knowledge_point"].strip() == "待生成" or not record["description"].strip():
            raise BusinessError(409, "该记录尚未生成或填写知识点，请先生成或填写后再审核")
        return workers.submit(db, "vision_audit_single", scope=f"record:{record_id}",
                              record_id=record_id, batch_id=record["batch_id"], total=1)


def _finish_review_vision(job_id: str, error: str = ""):
    with storage.connect() as db:
        updated = db.execute("UPDATE review_vision_job SET status=?,error=? WHERE id=? AND status='running'",
                             ("failed" if error else "completed", error, job_id))
        if updated.rowcount:
            db.execute("DELETE FROM review_vision_queue")

def _review_job_running(job_id: str) -> bool:
    with storage.connect() as db:
        row = db.execute("SELECT status FROM review_vision_job WHERE id=?", (job_id,)).fetchone()
    return bool(row and row[0] == "running")

def _run_review_vision(job_id: str, record_ids: list[str], mode: Literal["generate", "audit"] = "generate"):
    gen_outcomes = {
        "generated": "generated", "audit_blocked": "audit_blocked",
        "unrelated": "unrelated", "uncertain": "uncertain",
        "recognition_failed": "failed", "generation_failed": "failed", "audit_failed": "failed",
    }
    audit_outcomes = {"passed": "audit_passed", "blocked": "audit_blocked", "failed": "failed"}
    try:
        settings = None if mode == "audit" else model_settings()
        audit_settings = audit_model_settings() if mode == "audit" else None
        for index, record_id in enumerate(record_ids, 1):
            if not _review_job_running(job_id):
                return
            if mode == "audit":
                assert audit_settings is not None
                result = _process_audit(record_id, audit_settings, mode="review")
                col = audit_outcomes.get(result["audit_status"], "skipped") if result and not result.get("discarded") else "skipped"
                extra = ""
            else:
                assert settings is not None
                result = _process_vision(record_id, settings, mode="retry")
                col = gen_outcomes.get(result["vision_state"], "skipped") if result and not result.get("discarded") else "skipped"
                extra = ",audit_passed=audit_passed+1" if col == "generated" and result and result.get("audit_status") == "passed" else ""
            with storage.connect() as db:
                db.execute(f"UPDATE review_vision_job SET processed=processed+1,{col}={col}+1{extra} WHERE id=?", (job_id,))
            jobs.progress(index)
        _finish_review_vision(job_id)
    except Exception:
        _finish_review_vision(job_id, "批量 AI 处理中断，请重新筛选并提交未完成的记录")

def review_vision_status():
    with storage.connect() as db:
        job = db.execute("""SELECT id,kind,status,total,processed,generated,unrelated,uncertain,
            audit_passed,audit_blocked,failed,skipped,error FROM review_vision_job WHERE slot=1""").fetchone()
    return {"job": storage.row_dict(job) if job else None}

def start_review_vision(payload: records.ReviewVisionInput):
    if (payload.record_ids is None) == (payload.filters is None) or (payload.filters is not None and payload.max_count is None):
        raise BusinessError(422, "请选择图片或确认按筛选结果批量处理")
    audit_mode = payload.mode == "audit"
    where, args = records._record_filters(payload.filters or records.RecordFilters())
    if payload.record_ids is not None:
        args = list(dict.fromkeys(payload.record_ids))
        where.append(f"r.id IN ({','.join('?' for _ in args)})")
    where.append(constants.REVIEW_AUDIT_ELIGIBLE if audit_mode else constants.REVIEW_VISION_ELIGIBLE)
    if audit_mode:
        audit_model_settings()
    else:
        model_settings()
        audit_model_settings()
    job_id = str(uuid4())
    join = "LEFT JOIN record_vision v ON v.record_id=r.id" if audit_mode else "JOIN record_vision v ON v.record_id=r.id"
    with storage.connect() as db:
        db.lock("vision-review")
        if db.execute("SELECT 1 FROM review_vision_job WHERE status='running'").fetchone():
            raise BusinessError(409, "图文审核已有 AI 批量任务正在运行")
        rows = db.execute(f"SELECT r.id,r.batch_id FROM records r {join} WHERE "
                          + " AND ".join(where) + " ORDER BY r.id", args).fetchall()
        if not rows:
            raise BusinessError(409, "没有可批量审核的记录，请刷新筛选结果" if audit_mode else "没有可批量处理的图片，请刷新筛选结果")
        if payload.filters is not None and len(rows) > payload.max_count:
            raise BusinessError(409, "可处理数量已增加，请刷新后重新确认")
        db.execute("DELETE FROM review_vision_job WHERE slot=1")
        db.execute("INSERT INTO review_vision_job(slot,id,kind,status,total) VALUES(1,?,?,'running',?)",
                   (job_id, payload.mode, len(rows)))
        db.executemany("INSERT INTO review_vision_queue(record_id,batch_id) VALUES(?,?)", rows)
        workers.submit(db, "vision_review", job_id=job_id, scope="vision-review", total=len(rows),
                       payload={"record_ids": [row[0] for row in rows], "mode": payload.mode})
    return {"id": job_id, "kind": payload.mode, "total": len(rows), "skipped": len(args) - len(rows) if payload.record_ids else 0}

def cancel_review_vision():
    with storage.connect() as db:
        db.lock("vision-review")
        job = db.execute("SELECT id,status FROM review_vision_job WHERE slot=1").fetchone()
        if not job or job["status"] != "running":
            raise BusinessError(409, "没有正在运行的识别任务")
        db.execute("UPDATE review_vision_job SET status='cancelled',error='已停止识别' WHERE id=?", (job["id"],))
        db.execute("DELETE FROM review_vision_queue")
        jobs.cancel(db, job["id"])
    return {"status": "cancelled"}

def _vision_miss(recognition: dict | None, subject: str) -> bool:
    """True when vision rejects the image. Download and quality failures are not vision results."""
    if not recognition or recognition.get("relevance") != "related":
        return True
    found = recognition.get("subject") or ""
    return bool(subject) and found != subject and not _same_major(found, subject)

def _empty_stream(exc: Exception) -> bool:
    detail = getattr(exc, "detail", exc)
    return "事件流没有可用内容" in str(detail)

def _connection_dropped(exc: Exception) -> bool:
    detail = getattr(exc, "detail", exc)
    return "模型连接中断" in str(detail)

def _batch_vision_running(batch_id: str) -> bool:
    with storage.connect() as db:
        row = db.execute("SELECT status FROM batch_vision_jobs WHERE batch_id=?", (batch_id,)).fetchone()
    return bool(row and row[0] == "running")

def _run_batch_vision_retry(batch_id: str, record_ids: list[str], settings: tuple[str, str, str],
                            kind: Literal["retry", "recheck"] = "retry"):
    try:
        for index, record_id in enumerate(record_ids, 1):
            if not _batch_vision_running(batch_id):
                return
            _process_vision(record_id, settings, mode=kind)
            with storage.connect() as db:
                db.execute("UPDATE batch_vision_jobs SET processed=processed+1 WHERE batch_id=? AND status='running'", (batch_id,))
            jobs.progress(index)
        with storage.connect() as db:
            db.execute("UPDATE batch_vision_jobs SET status='completed' WHERE batch_id=? AND status='running'", (batch_id,))
    except Exception:
        _fail_batch_vision_retry(batch_id, "补跑意外中断，请再次尝试")

def _fail_batch_vision_retry(batch_id: str, detail: str):
    with storage.connect() as db:
        db.execute("UPDATE batch_vision_jobs SET status='failed',error=? WHERE batch_id=? AND status='running'", (detail, batch_id))

def retry_batch_vision(batch_id: str):
    return _start_batch_vision(batch_id, "retry")

def recheck_batch_vision(batch_id: str):
    return _start_batch_vision(batch_id, "recheck")

def cancel_batch_vision(batch_id: str):
    with storage.connect() as db:
        db.lock(f"batch:{batch_id}", "vision-review")
        job = db.execute("SELECT status FROM batch_vision_jobs WHERE batch_id=?", (batch_id,)).fetchone()
        if not job or job["status"] != "running":
            raise BusinessError(409, "没有正在运行的识别任务")
        db.execute("UPDATE batch_vision_jobs SET status='cancelled',error='已停止识别' WHERE batch_id=?", (batch_id,))
        jobs.set_batch_cancelled(db, batch_id, ("vision_retry", "vision_recheck"))
    return {"status": "cancelled"}

def _start_batch_vision(batch_id: str, kind: Literal["retry", "recheck"]):
    with storage.connect() as db:
        batch = db.execute("SELECT status FROM batches WHERE id=?", (batch_id,)).fetchone()
        if not batch:
            raise BusinessError(404, "未找到该批次")
    model_settings()
    audit_model_settings()
    with storage.connect() as db:
        db.lock(f"batch:{batch_id}", "vision-review")
        batch = db.execute("SELECT status FROM batches WHERE id=?", (batch_id,)).fetchone()
        if batch["status"] not in ("completed", "completed_with_errors", "cancelled") or db.execute("""
            SELECT 1 FROM batch_sources WHERE batch_id=? AND status IN ('running','queued')""", (batch_id,)).fetchone():
            raise BusinessError(409, "请等待批次采集结束后再补跑 AI")
        if db.execute("SELECT 1 FROM batch_vision_jobs WHERE batch_id=? AND status='running'", (batch_id,)).fetchone():
            raise BusinessError(409, "该批次正在补跑 AI")
        if db.execute("SELECT 1 FROM review_vision_queue WHERE batch_id=? LIMIT 1", (batch_id,)).fetchone():
            raise BusinessError(409, "该批次的图片正在图文审核中批量处理")
        if db.execute("""SELECT 1 FROM record_vision v JOIN records r ON r.id=v.record_id
            WHERE r.batch_id=? AND v.active_stage!='' AND (v.automatic=1 OR ?)""", (batch_id, kind == 'recheck')).fetchone():
            raise BusinessError(409, "请等待当前图片的 AI 处理结束")
        criteria = constants.LEGACY_RECHECK_ELIGIBLE if kind == "recheck" else f"""{constants.VISION_AUTO_ELIGIBLE}
            AND ((v.relevance IN ('pending','failed','related') AND v.generation!='succeeded')
                 OR (v.relevance='related' AND v.generation='succeeded' AND v.audit_status IN ('pending','failed')))"""
        ids = [row[0] for row in db.execute(f"""SELECT r.id FROM records r LEFT JOIN record_vision v ON v.record_id=r.id
            WHERE r.batch_id=? AND ({criteria}) ORDER BY r.id""", (batch_id,))]
        if not ids:
            raise BusinessError(409, "没有符合当前操作条件的图片")
        db.execute("""INSERT INTO batch_vision_jobs(batch_id,status,total,kind) VALUES(?,'running',?,?)
            ON CONFLICT(batch_id) DO UPDATE SET status='running',total=excluded.total,kind=excluded.kind,processed=0,error=''""",
                   (batch_id, len(ids), kind))
        workers.submit(db, f"vision_{kind}", scope=f"vision-batch:{batch_id}", batch_id=batch_id,
                       total=len(ids), payload={"record_ids": ids})
    return {"status": "running", "total": len(ids)}


def _job_terminal(state):
    if not state or state[0] == "cancelled":
        return "cancelled", "", None
    if state[0] == "failed":
        return "failed", state[1], None
    return "completed", "", None


def _handle_vision_item(job):
    mode = "single" if job["kind"] == "vision_single" else "inline"
    result = _process_vision(job["record_id"], model_settings(), mode=mode)
    jobs.progress(1)
    return "completed", "", result


def _handle_vision_audit_item(job):
    result = _process_audit(job["record_id"], audit_model_settings(), mode="single")
    jobs.progress(1)
    return "completed", "", result


def _handle_vision_review(job):
    _run_review_vision(job["id"], job["payload"]["record_ids"], mode=job["payload"].get("mode", "generate"))
    with storage.connect() as connection:
        state = connection.execute("SELECT status,error FROM review_vision_job WHERE id=?", (job["id"],)).fetchone()
    return _job_terminal(state)


def _handle_vision_batch(job):
    _run_batch_vision_retry(job["batch_id"], job["payload"]["record_ids"], model_settings(),
                            job["kind"].removeprefix("vision_"))
    with storage.connect() as connection:
        state = connection.execute("SELECT status,error FROM batch_vision_jobs WHERE batch_id=?", (job["batch_id"],)).fetchone()
    return _job_terminal(state)


def register_jobs():
    from ..jobs.service import register

    register("vision_single", _handle_vision_item)
    register("vision_auto", _handle_vision_item)
    register("vision_audit_single", _handle_vision_audit_item)
    register("vision_review", _handle_vision_review)
    register("vision_retry", _handle_vision_batch)
    register("vision_recheck", _handle_vision_batch)
