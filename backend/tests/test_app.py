import csv
import io
import itertools
import json
import os
import ssl
import sys
import tempfile
import zipfile
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

from PIL import Image, ImageDraw
from openpyxl import Workbook

TEST_DATA = tempfile.mkdtemp(prefix="visual-knowledge-test-")
os.environ["DATA_DIR"] = TEST_DATA
os.environ.pop("VISION_API_KEY", None)
os.environ.pop("VISION_MODEL", None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient
import app as backend
from app import app

client = TestClient(app)
FIELDS = ["id", "file", "discipline", "subfield", "image_type", "knowledge_point", "description"]


def package(rows):
    table = io.StringIO(newline="")
    writer = csv.DictWriter(table, fieldnames=FIELDS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    image = Image.new("RGB", (640, 480), "white")
    draw = ImageDraw.Draw(image)
    for x in range(15, 630, 25):
        draw.line((x, 0, x, 479), fill=(20, 80, 150), width=3)
    for y in range(15, 470, 25):
        draw.line((0, y, 639, y), fill=(180, 30, 80), width=2)
    image_buf = io.BytesIO()
    image.save(image_buf, format="PNG")
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("knowledge_points.csv", table.getvalue().encode("utf-8"))
        archive.writestr("visual.png", image_buf.getvalue())
    output.seek(0)
    return output


def row(record_id="sample_1", file="visual.png"):
    return {"id": record_id, "file": file, "discipline": "科学", "subfield": "数学",
            "image_type": "统计图", "knowledge_point": "坐标轴表示变量关系",
            "description": "横轴表示时间，纵轴表示测量值，曲线变化说明两者之间的关系。"}


def test_import_review_and_export_preserve_seven_column_format():
    response = client.post("/api/import", files={"file": ("sample.zip", package([row()]), "application/zip")})
    assert response.status_code == 200, response.text
    batch_id = response.json()["id"]
    record = client.get("/api/records", params={"batch_id": batch_id}).json()["items"][0]
    assert record["quality"] == "pass"
    assert client.get(f"/api/images/{record['id']}").status_code == 200

    missing_license = client.post(f"/api/records/{record['id']}/review", json={"status": "approved"})
    assert missing_license.status_code == 422
    approved = client.post(f"/api/records/{record['id']}/review", json={
        "status": "approved", "license": "测试许可", "license_verified": True,
        "reviewer": "测试复核员", "usage_scope": "internal_research", "source_name": "测试来源",
    })
    assert approved.status_code == 200, approved.text

    exported = client.get(f"/api/export/{batch_id}")
    assert exported.status_code == 200, exported.text
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        exported_csv = next(name for name in archive.namelist() if name.endswith(".csv"))
        parsed = list(csv.reader(io.StringIO(archive.read(exported_csv).decode("utf-8"))))
        assert parsed[0] == FIELDS
        assert len(parsed) == 2
        assert "visual.png" in archive.namelist()


def test_import_rejects_wrong_column_order():
    table = io.StringIO(newline="")
    writer = csv.DictWriter(table, fieldnames=list(reversed(FIELDS)))
    writer.writeheader()
    image_buf = io.BytesIO()
    Image.new("RGB", (640, 480), "white").save(image_buf, format="PNG")
    zipped = io.BytesIO()
    with zipfile.ZipFile(zipped, "w") as archive:
        archive.writestr("knowledge_points.csv", table.getvalue())
        archive.writestr("visual.png", image_buf.getvalue())
    zipped.seek(0)
    response = client.post("/api/import", files={"file": ("bad.zip", zipped, "application/zip")})
    assert response.status_code == 400
    assert "列必须严格" in response.json()["detail"]


def test_generate_requires_model_configuration():
    response = client.post("/api/import", files={"file": ("sample.zip", package([row("model_test")]), "application/zip")})
    assert response.status_code == 200
    result = client.post("/api/records/model_test/generate")
    assert result.status_code == 503


def test_generate_accepts_structured_model_response(monkeypatch):
    response = client.post("/api/import", files={"file": ("sample.zip", package([row("ai_test")]), "application/zip")})
    assert response.status_code == 200
    monkeypatch.setenv("VISION_API_KEY", "test-key")
    monkeypatch.setenv("VISION_MODEL", "test-vision")
    monkeypatch.setenv("VISION_API_BASE_URL", "https://example.invalid/v1")

    class FakeResponse:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self):
            return b'{"choices":[{"message":{"content":"{\\"image_decision\\":\\"pass\\",\\"quality_note\\":\\"Text is clear\\",\\"knowledge_point\\":\\"Model point\\",\\"description\\":\\"The labeled axes and crossing line support this single relationship, which explains the plotted concept in context.\\"}"}}],"usage":{"prompt_tokens":321,"completion_tokens":44}}'

    with patch.object(backend, "urlopen", return_value=FakeResponse()):
        result = client.post("/api/records/ai_test/generate")
    assert result.status_code == 200, result.text
    assert result.json()["image_decision"] == "pass"
    assert result.json()["knowledge_point"] == "Model point"
    assert client.get("/api/dashboard").json()["model_tokens"] == 365


def test_import_source_workbook_registers_candidate_sources():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "图源总表"
    sheet.append(["类别", "来源名称", "网址/入口", "覆盖大类", "主要学科", "图像类型", "预估规模", "许可/授权", "获取方式", "优先级", "备注"])
    sheet.append(["教材", "测试开放教材", "https://example.org", "科学", "数学", "示意图", "100", "CC BY 4.0", "下载", "高", "测试行"])
    payload = io.BytesIO()
    workbook.save(payload)
    payload.seek(0)
    response = client.post("/api/sources/import", files={"file": ("sources.xlsx", payload, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    assert response.status_code == 200, response.text
    result = client.get("/api/sources", params={"q": "测试开放教材"}).json()
    assert result["total"] == 1
    assert result["items"][0]["license"] == "CC BY 4.0"


def test_quality_flag_requires_and_records_manual_override():
    response = client.post("/api/import", files={"file": ("sample.zip", package([row("review_test")]), "application/zip")})
    assert response.status_code == 200
    with backend.connect() as db:
        db.execute("UPDATE records SET quality='review',quality_note='图像边缘细节较少' WHERE id='review_test'")
    payload = {"status": "approved", "license": "内部许可", "license_verified": True,
               "source_name": "测试来源", "usage_scope": "internal_research"}
    assert client.post("/api/records/review_test/review", json=payload).status_code == 422
    payload["quality_override_confirmed"] = True
    result = client.post("/api/records/review_test/review", json=payload)
    assert result.status_code == 200
    assert result.json()["quality"] == "pass"


def test_model_settings_encrypt_keys_and_never_echo_them(monkeypatch):
    monkeypatch.setenv("AGENT_API_KEY", "env-agent-key")
    payload = {"base_url":"https://models.example/v1", "api_key":"secret-agent-key",
               "main_agent_model":"planner", "sub_agent_model":"worker"}
    saved = client.post("/api/config/agent", json=payload)
    assert saved.status_code == 200, saved.text
    assert "secret-agent-key" not in saved.text
    assert saved.json()["configured"] is True
    assert backend._profile("agent")["api_key"] == "secret-agent-key"
    assert backend._stored_setting("agent.api_key_ciphertext") != "secret-agent-key"
    cleared = client.post("/api/config/agent", json={**payload,"api_key":"","clear_api_key":True})
    assert cleared.status_code == 200
    assert cleared.json()["api_key_configured"] is False
    assert backend._profile("agent")["api_key"] == ""


def test_provider_list_uses_unsaved_connection_without_model(monkeypatch):
    def list_request(request, timeout, context):
        assert request.full_url == "https://draft.example/v1/models"
        assert request.get_method() == "GET"
        assert request.get_header("Authorization") == "Bearer draft-key"
        assert request.get_header("User-agent").startswith("VisualKnowledgeWorkbench/")
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        return io.BytesIO(b'{"data":[{"id":"b"},{"id":"a"},{"id":"b"}]}')

    monkeypatch.setattr(backend, "urlopen", list_request)
    before = client.get("/api/config").json()
    result = client.post("/api/config/agent/models", json={
        "base_url": " https://draft.example/v1/responses/ ", "api_key": " draft-key ",
    })
    assert result.status_code == 200, result.text
    assert result.json() == {"models": [{"id": "a"}, {"id": "b"}]}
    assert client.get("/api/config").json() == before


def test_provider_test_uses_typed_models_without_a_model_catalog(monkeypatch):
    calls = []

    def probe(request, timeout, context):
        assert request.get_method() == "POST"
        assert request.get_header("Authorization") == "Bearer draft-key"
        body = json.loads(request.data)
        calls.append((request.full_url, body["model"]))
        if request.full_url.endswith("/responses"):
            return io.BytesIO(b'{"status":"completed","output":[{"type":"message"}]}')
        assert body["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
        return io.BytesIO(b'{"choices":[{"message":{"content":"white"}}]}')

    monkeypatch.setattr(backend, "urlopen", probe)
    monkeypatch.setattr("shutil.which", lambda _: None)
    credentials = {"base_url": "https://draft.example/custom/", "api_key": "draft-key"}
    agent = client.post("/api/config/agent/test", json={**credentials, "model": "planner", "sub_agent_model": "worker"})
    vision = client.post("/api/config/vision/test", json={**credentials, "model": "vision-model"})
    assert agent.status_code == vision.status_code == 200, (agent.text, vision.text)
    assert calls == [("https://draft.example/custom/responses", "planner"),
                     ("https://draft.example/custom/responses", "worker"),
                     ("https://draft.example/custom/chat/completions", "vision-model")]


def test_provider_credentials_not_reused_for_changed_url_or_pending_clear(monkeypatch):
    monkeypatch.setattr(backend, "_profile", lambda _: {"base_url": "https://saved.example/v1", "api_key": "saved-key"})
    calls = []

    def capture(request, timeout, context):
        calls.append(request.get_header("Authorization"))
        return io.BytesIO(b'{"data":[]}')

    monkeypatch.setattr(backend, "urlopen", capture)
    for action in ("models", "test"):
        path = f"/api/config/agent/{action}"
        assert client.post(path, json={"base_url": "https://other.example/v1", "model": "a"}).status_code == 422
        assert client.post(path, json={"base_url": "https://saved.example/v1", "model": "a", "clear_api_key": True}).status_code == 422
    assert calls == []
    result = client.post("/api/config/agent/models", json={"base_url": "https://saved.example/v1/models"})
    assert result.status_code == 200, result.text
    assert calls == ["Bearer saved-key"]


def test_provider_does_not_report_success_for_bad_endpoint_or_invalid_key(monkeypatch):
    payload = {"base_url": "https://draft.example/v1", "api_key": "draft-key", "model": "test-model"}
    monkeypatch.setattr(backend, "urlopen", lambda *args, **kwargs: io.BytesIO(b'{"unexpected":[]}'))
    assert client.post("/api/config/vision/models", json=payload).status_code == 502
    assert client.post("/api/config/vision/test", json=payload).status_code == 502

    def reject(request, timeout, context):
        raise HTTPError(request.full_url, 401, "Unauthorized", None, None)

    monkeypatch.setattr(backend, "urlopen", reject)
    result = client.post("/api/config/agent/test", json=payload)
    assert result.status_code == 502
    assert "HTTP 401" in result.json()["detail"]
    assert "draft-key" not in result.text


def test_provider_uses_bundled_ca_when_python_has_no_default_roots(monkeypatch):
    empty_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr(ssl, "create_default_context", lambda: empty_context)
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: ssl.DefaultVerifyPaths(None, None, "SSL_CERT_FILE", "", "SSL_CERT_DIR", ""))

    def send(request, timeout, context):
        assert context is empty_context and context.cert_store_stats()["x509_ca"] > 0
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        return io.BytesIO(b'{"data":[]}')

    monkeypatch.setattr(backend, "urlopen", send)
    result = client.post("/api/config/agent/models", json={"base_url": "https://draft.example/v1", "api_key": "draft-key"})
    assert result.status_code == 200, result.text


def test_provider_reports_tls_verification_error_without_echoing_details(monkeypatch):
    def reject(request, timeout, context):
        raise URLError(ssl.SSLCertVerificationError(1, "upstream diagnostic"))

    monkeypatch.setattr(backend, "urlopen", reject)
    result = client.post("/api/config/agent/models", json={"base_url": "https://draft.example/v1", "api_key": "draft-key"})
    assert result.status_code == 502
    assert "TLS 证书验证失败" in result.json()["detail"]
    assert "upstream diagnostic" not in result.text


def test_source_agent_creates_isolated_codex_home_before_launch(monkeypatch):
    monkeypatch.setenv("CODEX_HOME", "/unused/personal-codex-home")
    monkeypatch.setattr(backend, "_profile", lambda _: {
        "base_url": "https://models.example/v1", "api_key": "test-key",
    })
    monkeypatch.setattr("shutil.which", lambda _: "/test/bin/codex")
    homes = []
    cases = {
        "planner": (backend.DISPATCH_SCHEMA, {"summary": "planned", "source_order": ["source-test"]}),
        "worker": (backend.ADAPTER_SCHEMA, {"summary": "adapted", "adapter": {
            "kind": "html_images", "entry_url": "https://example.org", "items_path": "",
            "image_field": "", "next_path": "", "media_hosts": [], "notes": "",
        }}),
    }

    def assert_strict(schema, answer):
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == schema["properties"].keys() == answer.keys()
        for key, prop in schema["properties"].items():
            if prop["type"] == "object":
                assert_strict(prop, answer[key])

    def run(command, *, input, text, capture_output, timeout, env, cwd):
        home = Path(env["CODEX_HOME"])
        assert home == Path(cwd) / "codex-home"
        assert home.is_dir() and not list(home.iterdir())
        assert "--ignore-user-config" in command
        assert command[command.index("--sandbox") + 1] == "read-only"
        assert env["SOURCE_AGENT_API_KEY"] == "test-key"
        _, answer = cases[command[command.index("--model") + 1]]
        schema_path = Path(command[command.index("--output-schema") + 1])
        assert_strict(json.loads(schema_path.read_text()), answer)
        answer_path = Path(command[command.index("--output-last-message") + 1])
        answer_path.write_text(json.dumps(answer))
        homes.append(home)
        return CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(backend.subprocess, "run", run)
    for model, (schema, answer) in cases.items():
        assert backend._run_codex("test structured output", model, schema=schema) == answer
    assert homes[0] != homes[1]
    assert not any(home.exists() for home in homes)


def test_source_batch_persists_selected_sources_and_retry_requires_failure():
    client.post("/api/config/agent", json={"base_url":"https://models.example/v1","api_key":"batch-key",
                 "main_agent_model":"planner","sub_agent_model":"worker"})
    with backend.connect() as db:
        db.execute("INSERT OR IGNORE INTO sources(id,category,name,url,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                   ("source-test","test","Test source","https://example.org",backend.now(),backend.now()))
    class NoStart:
        def __init__(self,*args,**kwargs): pass
        def start(self): pass
    with patch.object(backend.threading,"Thread",NoStart):
        response=client.post("/api/batches/from-sources",json={"source_ids":["source-test"],"max_per_source":3})
    assert response.status_code==200,response.text
    batch_id=response.json()["id"]
    tasks=client.get(f"/api/batches/{batch_id}/sources").json()["sources"]
    assert len(tasks)==1 and tasks[0]["source_id"]=="source-test" and tasks[0]["status"]=="queued"
    assert client.post(f"/api/batches/{batch_id}/sources/source-test/retry").status_code==409


def test_source_fetch_rejects_private_and_out_of_scope_hosts():
    import pytest
    with pytest.raises(ValueError,match="非公网"):
        backend._safe_public_host("http://127.0.0.1/image.png",{"127.0.0.1"})
    with pytest.raises(ValueError,match="来源域名之外"):
        backend._safe_public_host("https://other.example/image.png",{"example.org"})


def test_deleted_sources_leave_catalog_and_preserve_batch_history():
    source_id = "deleted-source"
    batch_id = "deleted-source-history"
    with backend.connect() as db:
        db.execute("INSERT INTO sources(id,category,name,url,deleted_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                   (source_id,"removed-only-category","Removed placeholder","各平台",backend.now(),backend.now(),backend.now()))
        db.execute("INSERT INTO batches(id,name,created_at,source_name,status) VALUES(?,?,?,?,?)",
                   (batch_id,"Historical batch",backend.now(),"Removed placeholder","completed_with_errors"))
        db.execute("INSERT INTO batch_sources(id,batch_id,source_id,status,updated_at) VALUES(?,?,?,?,?)",
                   ("deleted-source-task",batch_id,source_id,"failed",backend.now()))
        db.execute("INSERT INTO batch_events(batch_id,source_id,stage,status,detail,created_at) VALUES(?,?,?,?,?,?)",
                   (batch_id,source_id,"adapt","failed","No entry",backend.now()))
    backend.init_db()  # Repeated startup migrations retain removal markers and history.
    catalog = client.get("/api/sources", params={"limit":1}).json()
    assert "removed-only-category" not in catalog["categories"]
    assert client.get("/api/sources", params={"category":"removed-only-category"}).json()["total"] == 0
    assert client.get("/api/sources", params={"q":"Removed placeholder"}).json()["items"] == []
    with backend.connect() as db:
        assert catalog["total"] == db.execute("SELECT COUNT(*) FROM sources WHERE deleted_at=''").fetchone()[0]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    history = client.get(f"/api/batches/{batch_id}/sources").json()
    assert history["sources"][0]["name"] == "Removed placeholder"
    assert history["sources"][0]["status"] == "failed"
    assert history["events"][0]["detail"] == "No entry"
    with patch.object(backend, "_public_profile", return_value={"configured":True}), patch.object(backend.threading, "Thread") as thread:
        created = client.post("/api/batches/from-sources", json={"source_ids":[source_id]})
        assert created.status_code == 422
        assert client.post(f"/api/batches/{batch_id}/sources/{source_id}/retry").status_code == 409
        thread.assert_not_called()
    with backend.connect() as db:
        assert db.execute("SELECT status FROM batch_sources WHERE id='deleted-source-task'").fetchone()[0] == "failed"


def test_source_history_and_duplicate_observations_are_reported():
    with backend.connect() as db:
        db.execute("INSERT INTO sources(id,category,name,url,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                   ("history-source","test","History source","https://history.example",backend.now(),backend.now()))
        batch_id = "history-batch"
        db.execute("INSERT INTO batches(id,name,created_at,source_name,status) VALUES(?,?,?,?,?)",
                   (batch_id,"history","2026-11-18T00:00:00+00:00","history","imported"))
        db.execute("INSERT INTO records(id,batch_id,file,stored_file,discipline,subfield,image_type,knowledge_point,description,image_sha256,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   ("history-record",batch_id,"x.png","x.png","science","math","diagram","point","description","digest-1",backend.now(),backend.now()))
        db.execute("INSERT INTO provenance(record_id,source_url,source_name,source_id) VALUES(?,?,?,?)",
                   ("history-record","https://history.example/x.png","History source","history-source"))
        db.execute("INSERT INTO image_hashes(sha256,record_id,first_batch_id,first_source_id,first_source_url,created_at) VALUES(?,?,?,?,?,?)",
                   ("digest-1","history-record",batch_id,"history-source","https://history.example/x.png",backend.now()))
        db.execute("INSERT INTO image_observations(sha256,batch_id,source_id,image_url,outcome,first_record_id,created_at) VALUES(?,?,?,?,?,?,?)",
                   ("digest-1","later-batch","history-source","https://history.example/copy.png","duplicate","history-record",backend.now()))
    item = client.get("/api/sources", params={"q":"History source"}).json()["items"][0]
    assert item["has_been_collected"] is True
    assert item["collected_count"] == 1
    assert item["duplicate_count"] == 1
    duplicate_log = client.get("/api/sources/history-source/duplicates").json()
    assert duplicate_log["total"] == 1
    assert duplicate_log["items"][0]["first_record_id"] == "history-record"


def test_batch_accepts_more_than_ten_sources_for_select_all():
    client.post("/api/config/agent", json={"base_url":"https://models.example/v1","api_key":"batch-key",
                 "main_agent_model":"planner","sub_agent_model":"worker"})
    source_ids = [f"bulk-source-{i}" for i in range(11)]
    with backend.connect() as db:
        for source_id in source_ids:
            db.execute("INSERT INTO sources(id,category,name,url,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                       (source_id,"test",source_id,"https://example.org",backend.now(),backend.now()))
    class NoStart:
        def __init__(self,*args,**kwargs): pass
        def start(self): pass
    with patch.object(backend.threading,"Thread",NoStart):
        response = client.post("/api/batches/from-sources",json={"source_ids":source_ids,"max_per_source":1})
    assert response.status_code == 200, response.text
    assert response.json()["sources"] == 11


# ---------------------------------------------------------------------------
# 采集源授权判断放开（collector.policy=open）相关回归
# ---------------------------------------------------------------------------

_PNG_SEED = itertools.count(1)


def _png_bytes() -> bytes:
    """每张图内容唯一，避免跨用例的 sha256 去重把新图判成重复。"""
    seed = next(_PNG_SEED)
    image = Image.new("RGB", (640, 480), "white")
    draw = ImageDraw.Draw(image)
    for x in range(15, 630, 25):
        draw.line((x, 0, x, 479), fill=(20, 80, 150), width=3)
    for y in range(15, 470, 25):
        draw.line((0, y, 639, y), fill=(180, 30, 80), width=2)
    left = 12 + (seed * 13) % 300
    top = 12 + (seed * 29) % 260
    draw.rectangle((left, top, left + 120, top + 90), fill=(seed * 37 % 255, seed * 51 % 255, seed * 73 % 255))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _prepare_collect_source(source_id: str, url: str = "https://open.example", acquisition: str = "申请") -> str:
    with backend.connect() as db:
        db.execute("INSERT OR REPLACE INTO sources(id,category,name,url,acquisition,extra_hosts,access_policy,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                   (source_id, "test", source_id, url, acquisition, "", "auto", backend.now(), backend.now()))
        batch_id = f"batch-{source_id}"
        db.execute("INSERT OR REPLACE INTO batches(id,name,created_at,source_name,status) VALUES(?,?,?,?,?)",
                   (batch_id, "collect", backend.now(), source_id, "queued"))
        db.execute("DELETE FROM batch_sources WHERE batch_id=?", (batch_id,))
        db.execute("INSERT INTO batch_sources(id,batch_id,source_id,updated_at) VALUES(?,?,?,?)",
                   (f"bs-{source_id}", batch_id, source_id, backend.now()))
        db.commit()
    return batch_id


def _fake_fetch(image_blob: bytes):
    def fetch(url, hosts, limit=3_000_000, extra_hosts=None, credentials=None, policy=None):
        if url.lower().endswith((".png", ".jpg", ".jpeg")):
            return image_blob, "image/png", url
        return b'<html><body><img src="/photo.png" srcset="/photo2.png 2x"></body></html>', "text/html", url
    return fetch


def _collector_config(**overrides):
    payload = {"policy": "open", "allow_private_hosts": False, "max_pages": 3, **overrides}
    response = client.post("/api/config/collector", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def test_dispatch_enqueues_each_selected_source_once_in_planned_order(monkeypatch):
    batch_id = _prepare_collect_source("dispatch-a")
    _prepare_collect_source("dispatch-b")
    with backend.connect() as db:
        db.execute("INSERT INTO batch_sources(id,batch_id,source_id,updated_at) VALUES(?,?,?,?)",
                   ("bs-dispatch-b-in-batch-a", batch_id, "dispatch-b", backend.now()))

    planned = []

    def plan(prompt, model, *, schema):
        assert schema is backend.DISPATCH_SCHEMA
        assert "dispatch-a" in prompt and "dispatch-b" in prompt
        return {"summary": "planned", "source_order": ["dispatch-b", "dispatch-b"]}

    monkeypatch.setattr(backend, "_run_codex", plan)
    monkeypatch.setattr(backend, "_source_task", lambda *args: planned.append(args))
    backend._dispatch_batch(batch_id, 3)

    assert planned == [(batch_id, "dispatch-b", 3), (batch_id, "dispatch-a", 3)]
    events = client.get(f"/api/batches/{batch_id}/sources").json()["events"]
    assert [(event["stage"], event["status"]) for event in events] == [
        ("dispatch", "succeeded"), ("dispatch", "running"),
    ]


def test_open_policy_attempts_authorization_flagged_source():
    source_id = "open-policy-source"
    batch_id = _prepare_collect_source(source_id)
    adapter = {"summary": "open", "adapter": {"kind": "html_images", "entry_url": "https://open.example/page", "notes": ""}}
    _collector_config(policy="open")
    with patch.object(backend, "_run_codex", return_value=adapter), \
         patch.object(backend, "_bounded_fetch", side_effect=_fake_fetch(_png_bytes())), \
         patch.object(backend.time, "sleep", lambda *_: None):
        backend._source_task(batch_id, source_id, 3)
    with backend.connect() as db:
        task = db.execute("SELECT status,error FROM batch_sources WHERE batch_id=? AND source_id=?", (batch_id, source_id)).fetchone()
        events = [row["detail"] for row in db.execute("SELECT detail FROM batch_events WHERE batch_id=? AND source_id=?", (batch_id, source_id))]
        records = db.execute("SELECT COUNT(*) FROM records WHERE batch_id=?", (batch_id,)).fetchone()[0]
    assert task["status"] == "succeeded", task["error"]
    assert any("获取方式提示" in detail for detail in events)
    assert not any("待人工接入" in detail for detail in events)
    assert records >= 1


def test_strict_policy_keeps_authorization_gate():
    source_id = "strict-policy-source"
    batch_id = _prepare_collect_source(source_id)
    _collector_config(policy="strict")
    try:
        with patch.object(backend, "_run_codex", return_value={"summary": "x", "adapter": {"kind": "html_images", "entry_url": "https://strict.example", "notes": ""}}):
            backend._source_task(batch_id, source_id, 3)
        with backend.connect() as db:
            task = db.execute("SELECT status,error FROM batch_sources WHERE batch_id=? AND source_id=?", (batch_id, source_id)).fetchone()
        assert task["status"] == "failed"
        assert "待人工接入" in task["error"]
    finally:
        _collector_config(policy="open")


def test_manual_adapter_reports_hard_gate_not_authorization():
    source_id = "manual-gate-source"
    batch_id = _prepare_collect_source(source_id, url="https://manual.example", acquisition="登录")
    _collector_config(policy="open")
    manual = {"summary": "manual", "adapter": {"kind": "manual", "entry_url": "https://manual.example", "notes": "需要交互登录，未提供会话凭据"}}
    with patch.object(backend, "_run_codex", return_value=manual):
        backend._source_task(batch_id, source_id, 3)
    with backend.connect() as db:
        task = db.execute("SELECT status,error FROM batch_sources WHERE batch_id=? AND source_id=?", (batch_id, source_id)).fetchone()
    assert task["status"] == "failed"
    assert "需人工或凭据接入" in task["error"]
    assert "授权" not in task["error"]


def test_json_list_adapter_extracts_images():
    document = {"data": {"items": [{"image": "/img/a.png"}, {"image": "/img/b.jpg"}, {"image": "/img/c.gif"}],
                         "next": "/api/list?page=2"}}
    adapter = {"items_path": "data.items", "image_field": "image", "next_path": "data.next"}
    pages = {"/api/list?page=2": {"data": {"items": [{"image": "/img/d.png"}], "next": None}}}
    fetched = []

    def fetch_json(url):
        fetched.append(url)
        key = urlparse(url).path + ("?" + urlparse(url).query if urlparse(url).query else "")
        return pages.get(key, {"data": {"items": [], "next": None}})

    found = backend._collect_json_images(document, "https://json.example/start", adapter, fetch_json,
                                        {"json.example"}, set(), 20, 3)
    assert found == ["https://json.example/img/a.png", "https://json.example/img/b.jpg", "https://json.example/img/d.png"]
    assert fetched == ["https://json.example/api/list?page=2"]


def test_sitemap_candidates_filtered_by_extension():
    sitemap = b"""<?xml version="1.0" encoding="UTF-8"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">
      <url><loc>https://map.example/a.png</loc><image:image><image:loc>https://map.example/b.jpg</image:loc></image:image></url>
      <url><loc>https://map.example/page.html</loc></url>
      <url><loc>https://other.example/c.png</loc></url>
    </urlset>"""
    found = backend._collect_sitemap(sitemap, "https://map.example/", {"map.example"}, set())
    assert found == ["https://map.example/a.png", "https://map.example/b.jpg"]


def test_subdomain_allowed_unrelated_host_rejected():
    assert backend._host_allowed("https://cdn.example.org/a.png", {"example.org"}) is True
    assert backend._host_allowed("https://static.www.example.org/a.png", {"www.example.org"}) is True
    assert backend._host_allowed("https://evil.example/a.png", {"example.org"}) is False
    assert backend._host_allowed("https://example.org/a.png", {"example.org"}) is True
    assert backend._host_allowed("https://weird.example/a.png", {"example.org"}, {"weird.example"}) is True


def test_private_host_blocked_unless_enabled():
    import pytest
    _collector_config(policy="open", allow_private_hosts=False)
    with pytest.raises(ValueError, match="非公网"):
        backend._safe_public_host("http://127.0.0.1/a.png", {"127.0.0.1"})
    _collector_config(policy="open", allow_private_hosts=True)
    try:
        assert backend._safe_public_host("http://127.0.0.1/a.png", {"127.0.0.1"}) == "127.0.0.1"
    finally:
        _collector_config(policy="open", allow_private_hosts=False)


def test_html_collector_uses_links_and_srcset_fallback():
    page = b"""<html><head><meta property="og:image" content="/cover.png"></head>
    <body><a href="/direct.jpg">direct</a><a href="/doc.pdf">pdf</a></body></html>"""
    found = backend._collect_html_images(page, "https://html.example/page", {"html.example"}, set())
    assert "https://html.example/cover.png" in found
    assert "https://html.example/direct.jpg" in found
    assert all(not item.endswith(".pdf") for item in found)


def test_export_gate_still_requires_verified_license():
    source_id = "export-gate-source"
    batch_id = _prepare_collect_source(source_id, url="https://gate.example", acquisition="采购")
    adapter = {"summary": "open", "adapter": {"kind": "html_images", "entry_url": "https://gate.example/page", "notes": ""}}
    _collector_config(policy="open")
    with patch.object(backend, "_run_codex", return_value=adapter), \
         patch.object(backend, "_bounded_fetch", side_effect=_fake_fetch(_png_bytes())), \
         patch.object(backend.time, "sleep", lambda *_: None):
        backend._source_task(batch_id, source_id, 2)
    with backend.connect() as db:
        unverified = db.execute("SELECT COUNT(*) FROM provenance p JOIN records r ON r.id=p.record_id WHERE r.batch_id=? AND p.verified=0", (batch_id,)).fetchone()[0]
    assert unverified >= 1
    exported = client.get(f"/api/export/{batch_id}")
    assert exported.status_code == 409
    assert "许可" in exported.json()["detail"]


def test_source_patch_and_credentials_endpoint():
    source_id = "patch-source"
    with backend.connect() as db:
        db.execute("INSERT OR REPLACE INTO sources(id,category,name,url,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                   (source_id, "test", source_id, "https://patch.example", backend.now(), backend.now()))
        db.commit()
    patched = client.patch(f"/api/sources/{source_id}", json={"extra_hosts": "cdn.patch.example,img.patch.example", "access_policy": "credentials"})
    assert patched.status_code == 200, patched.text
    with backend.connect() as db:
        row = db.execute("SELECT extra_hosts,access_policy FROM sources WHERE id=?", (source_id,)).fetchone()
    assert row["extra_hosts"] == "cdn.patch.example,img.patch.example"
    assert row["access_policy"] == "credentials"
    saved = client.post(f"/api/sources/{source_id}/credentials", json={"headers": {"X-Test": "1"}, "cookies": "sid=abc"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["configured"] is True
    assert backend._source_credentials(source_id) == {"headers": {"X-Test": "1"}, "cookies": "sid=abc"}
    cleared = client.post(f"/api/sources/{source_id}/credentials", json={"clear": True})
    assert cleared.json()["configured"] is False
