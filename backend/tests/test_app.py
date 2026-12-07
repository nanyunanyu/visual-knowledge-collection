import csv
import io
import itertools
import json
import os
import ssl
import sys
import tempfile
import threading
import zipfile
from email.message import Message
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

import pytest
from PIL import Image, ImageDraw
from openpyxl import Workbook

TEST_DATA = tempfile.mkdtemp(prefix="visual-knowledge-test-")
os.environ["DATA_DIR"] = TEST_DATA
os.environ.pop("VISION_API_KEY", None)
os.environ.pop("VISION_MODEL", None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.errors import BusinessError as HTTPException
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

    missing_source = client.post(f"/api/records/{record['id']}/review", json={"status": "approved"})
    assert missing_source.status_code == 422
    approved = client.post(f"/api/records/{record['id']}/review", json={
        "status": "approved", "reviewer": "测试复核员", "source_name": "测试来源",
    })
    assert approved.status_code == 200, approved.text
    assert approved.json()["license"] == ""
    assert approved.json()["attribution"] == ""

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

    with patch.object(backend.infrastructure.provider, "urlopen", side_effect=[
        _vision_response(VISION_RELATED, 100, 20),
        _vision_response(VISION_ANNOTATION, 201, 44),
        _vision_response(VISION_AUDIT_PASS, 50, 15),
    ]):
        result = client.post("/api/records/ai_test/generate")
    assert result.status_code == 200, result.text
    assert result.json()["vision_state"] == "generated"
    assert result.json()["suggestion_audit_status"] == "passed"
    assert result.json()["audit_status"] == "pending"
    assert result.json()["suggestion"]["knowledge_point"] == VISION_ANNOTATION["knowledge_point"]
    assert not result.json()["applied"]
    assert client.get("/api/records/ai_test").json()["knowledge_point"] == row()["knowledge_point"]
    assert client.get("/api/dashboard").json()["model_tokens"] == 430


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
    with backend.db.connect() as db:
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
    assert backend.config._profile("agent")["api_key"] == "secret-agent-key"
    assert backend.config._stored_setting("agent.api_key_ciphertext") != "secret-agent-key"
    cleared = client.post("/api/config/agent", json={**payload,"api_key":"","clear_api_key":True})
    assert cleared.status_code == 200
    assert cleared.json()["api_key_configured"] is False
    assert backend.config._profile("agent")["api_key"] == ""


def test_provider_list_uses_unsaved_connection_without_model(monkeypatch):
    def list_request(request, timeout, context):
        assert request.full_url == "https://draft.example/v1/models"
        assert request.get_method() == "GET"
        assert request.get_header("Authorization") == "Bearer draft-key"
        assert request.get_header("User-agent").startswith("VisualKnowledgeWorkbench/")
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        return io.BytesIO(b'{"data":[{"id":"b"},{"id":"a"},{"id":"b"}]}')

    monkeypatch.setattr(backend.infrastructure.provider, "urlopen", list_request)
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
        assert request.full_url.endswith("/responses")
        if body["model"] == "vision-model":
            content = body["input"][0]["content"]
            assert content[1]["type"] == "input_image" and content[1]["image_url"].startswith("data:image/png;base64,")
            assert body["reasoning"] == {"effort": "high"}
        return io.BytesIO(b'{"status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"white"}]}]}')

    monkeypatch.setattr(backend.infrastructure.provider, "urlopen", probe)
    monkeypatch.setattr("shutil.which", lambda _: None)
    credentials = {"base_url": "https://draft.example/custom/", "api_key": "draft-key"}
    agent = client.post("/api/config/agent/test", json={**credentials, "model": "planner", "sub_agent_model": "worker"})
    vision = client.post("/api/config/vision/test", json={**credentials, "model": "vision-model"})
    assert agent.status_code == vision.status_code == 200, (agent.text, vision.text)
    assert calls == [("https://draft.example/custom/responses", "planner"),
                     ("https://draft.example/custom/responses", "worker"),
                     ("https://draft.example/custom/responses", "vision-model")]


def test_provider_credentials_not_reused_for_changed_url_or_pending_clear(monkeypatch):
    monkeypatch.setattr(backend.config, "_profile", lambda _: {"base_url": "https://saved.example/v1", "api_key": "saved-key"})
    calls = []

    def capture(request, timeout, context):
        calls.append(request.get_header("Authorization"))
        return io.BytesIO(b'{"data":[]}')

    monkeypatch.setattr(backend.infrastructure.provider, "urlopen", capture)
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
    monkeypatch.setattr(backend.infrastructure.provider, "urlopen", lambda *args, **kwargs: io.BytesIO(b'{"unexpected":[]}'))
    assert client.post("/api/config/vision/models", json=payload).status_code == 502
    assert client.post("/api/config/vision/test", json=payload).status_code == 502

    def reject(request, timeout, context):
        raise HTTPError(request.full_url, 401, "Unauthorized", None, None)

    monkeypatch.setattr(backend.infrastructure.provider, "urlopen", reject)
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

    monkeypatch.setattr(backend.infrastructure.provider, "urlopen", send)
    result = client.post("/api/config/agent/models", json={"base_url": "https://draft.example/v1", "api_key": "draft-key"})
    assert result.status_code == 200, result.text


def test_provider_reports_tls_verification_error_without_echoing_details(monkeypatch):
    def reject(request, timeout, context):
        raise URLError(ssl.SSLCertVerificationError(1, "upstream diagnostic"))

    monkeypatch.setattr(backend.infrastructure.provider, "urlopen", reject)
    result = client.post("/api/config/agent/models", json={"base_url": "https://draft.example/v1", "api_key": "draft-key"})
    assert result.status_code == 502
    assert "TLS 证书验证失败" in result.json()["detail"]
    assert "upstream diagnostic" not in result.text


def test_source_agent_creates_isolated_codex_home_before_launch(monkeypatch):
    monkeypatch.setenv("CODEX_HOME", "/unused/personal-codex-home")
    monkeypatch.setattr(backend.config, "_profile", lambda _: {
        "base_url": "https://models.example/v1", "api_key": "test-key",
    })
    monkeypatch.setattr("shutil.which", lambda _: "/test/bin/codex")
    homes = []
    cases = {
        "planner": (backend.infrastructure.agent.DISPATCH_SCHEMA, {"summary": "planned", "source_order": ["source-test"]}),
        "worker": (backend.infrastructure.agent.ADAPTER_SCHEMA, {"summary": "adapted", "adapter": {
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

    monkeypatch.setattr(backend.infrastructure.agent.subprocess, "run", run)
    for model, (schema, answer) in cases.items():
        assert backend.infrastructure.agent._run_codex("test structured output", model, schema=schema) == answer
    assert homes[0] != homes[1]
    assert not any(home.exists() for home in homes)


def test_delete_batch_removes_its_records_and_keeps_the_source(isolated_collector_db):
    source_id = "kept-source"
    batch_id = _prepare_collect_source(source_id)
    stored = backend.db.IMAGE_DIR / "kept.png"
    stored.write_bytes(_png_bytes())
    with backend.db.connect() as db:
        db.execute("UPDATE batches SET status='completed' WHERE id=?", (batch_id,))
        db.execute("""INSERT INTO records(id,batch_id,file,stored_file,discipline,subfield,image_type,knowledge_point,description,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                   ("kept-record", batch_id, "kept.png", "kept.png", "科学", "数学", "统计图", "点", "说明", backend.db.now(), backend.db.now()))
        db.execute("INSERT INTO batch_events(batch_id,source_id,stage,status,detail,created_at) VALUES(?,?,?,?,?,?)",
                   (batch_id, source_id, "collect", "succeeded", "完成", backend.db.now()))
        db.commit()
    running = _prepare_collect_source("running-source")
    assert client.delete(f"/api/batches/{running}").status_code == 409
    deleted = client.delete(f"/api/batches/{batch_id}")
    assert deleted.status_code == 200, deleted.text
    assert not stored.exists()
    assert client.get(f"/api/batches/{batch_id}/sources").status_code == 404
    with backend.db.connect() as db:
        assert db.execute("SELECT 1 FROM sources WHERE id=?", (source_id,)).fetchone()
        assert db.execute("SELECT 1 FROM records WHERE batch_id=?", (batch_id,)).fetchone() is None
        assert db.execute("SELECT 1 FROM batch_events WHERE batch_id=?", (batch_id,)).fetchone() is None
    assert any(item["id"] == running for item in client.get("/api/batches").json())


def test_source_batch_persists_selected_sources_and_retry_requires_failure():
    client.post("/api/config/agent", json={"base_url":"https://models.example/v1","api_key":"batch-key",
                 "main_agent_model":"planner","sub_agent_model":"worker"})
    with backend.db.connect() as db:
        db.execute("INSERT INTO sources(id,category,name,url,created_at,updated_at) VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                   ("source-test","test","Test source","https://example.org",backend.db.now(),backend.db.now()))
    class NoStart:
        def __init__(self,*args,**kwargs): pass
        def start(self): pass
    with patch.object(backend.workers.threading,"Thread",NoStart):
        response=client.post("/api/batches/from-sources",json={"source_ids":["source-test"]})
    assert response.status_code==200,response.text
    batch_id=response.json()["id"]
    tasks=client.get(f"/api/batches/{batch_id}/sources").json()["sources"]
    assert len(tasks)==1 and tasks[0]["source_id"]=="source-test" and tasks[0]["status"]=="queued"
    assert client.post(f"/api/batches/{batch_id}/sources/source-test/retry").status_code==409


def test_source_fetch_rejects_private_and_out_of_scope_hosts(monkeypatch):
    with pytest.raises(ValueError,match="非公网"):
        backend.infrastructure.fetch._safe_public_host("http://127.0.0.1/image.png",{"127.0.0.1"})
    with pytest.raises(ValueError,match="来源域名之外"):
        backend.infrastructure.fetch._safe_public_host("https://other.example/image.png",{"example.org"})
    monkeypatch.setattr(backend.infrastructure.fetch.socket, "getaddrinfo", lambda *args, **kwargs: [
        (0, 0, 0, "", ("199.16.158.12", 443)), (0, 0, 0, "", ("2001::1", 443)),
    ])
    host, addresses = backend.infrastructure.fetch._source_destination(
        "https://sites.google.com/a/umich.edu/bluelink", {"sites.google.com"}, public_only=True)
    assert host == "sites.google.com" and addresses == ("199.16.158.12",)


def test_source_fetch_falls_back_to_bundled_ca_and_keeps_tls_verification(monkeypatch):
    empty_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr(ssl, "create_default_context", lambda: empty_context)
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: ssl.DefaultVerifyPaths(None, None, "SSL_CERT_FILE", "", "SSL_CERT_DIR", ""))
    monkeypatch.setattr(backend.infrastructure.fetch.socket, "getaddrinfo", lambda *args, **kwargs: [(0, 0, 0, "", ("1.1.1.1", 443))])
    url = "https://source.example/"

    def open_request(self, request, timeout):
        assert request.full_url == url
        response = io.BytesIO(b"<html></html>")
        response.geturl = lambda: url
        response.headers = Message()
        response.headers["Content-Type"] = "text/html"
        return response

    monkeypatch.setattr("urllib.request.OpenerDirector.open", open_request)
    with patch.object(backend.infrastructure.fetch, "HTTPSHandler", wraps=backend.infrastructure.fetch.HTTPSHandler) as handler:
        assert backend.infrastructure.fetch._bounded_fetch(url, {"source.example"}, policy="open") == (b"<html></html>", "text/html", url)
    handler.assert_called_once_with(context=empty_context)
    assert empty_context.cert_store_stats()["x509_ca"] > 0
    assert empty_context.verify_mode == ssl.CERT_REQUIRED and empty_context.check_hostname


@pytest.mark.parametrize("credentials", [None, {"headers": {"Authorization": "Bearer test-key"}, "cookies": "session=test"}])
def test_source_entry_fetch_skips_tls_verification_only_without_credentials(monkeypatch, credentials):
    url = "https://source.example/"
    final_url = url + "gallery"
    requests = []
    monkeypatch.setattr(backend.infrastructure.fetch, "getproxies", lambda: {"https": "http://127.0.0.1:7890"})

    def open_request(self, request, timeout):
        handler = next(handler for handler in self.handlers if isinstance(handler, backend.infrastructure.fetch.HTTPSHandler))
        context = handler._context
        if credentials:
            assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
            assert request.get_header("Authorization") == "Bearer test-key"
            assert request.get_header("Cookie") == "session=test"
        else:
            assert context.verify_mode == ssl.CERT_NONE and not context.check_hostname
            assert request.get_header("Authorization") is None
            assert request.get_header("Cookie") is None
        requests.append(request.full_url)
        if request.full_url == url:
            raise HTTPError(url, 302, "Found", {"Location": "/gallery"}, None)
        response = io.BytesIO(b"entry")
        response.geturl = lambda: request.full_url
        response.headers = Message()
        return response

    monkeypatch.setattr("urllib.request.OpenerDirector.open", open_request)
    assert backend.infrastructure.fetch._bounded_fetch(url, {"source.example"}, credentials=credentials,
                                        policy="open", verify_tls=False) == (b"entry", "text/plain", final_url)
    assert requests == [url, final_url]


def test_source_fetch_does_not_follow_cross_domain_redirect(monkeypatch):
    url = "https://source.example/"
    requests = []
    monkeypatch.setattr(backend.infrastructure.fetch.socket, "getaddrinfo", lambda *args, **kwargs: [(0, 0, 0, "", ("1.1.1.1", 443))])

    def redirect(self, request, timeout):
        requests.append(request.full_url)
        raise HTTPError(url, 302, "Found", {"Location": "https://other.example/"}, None)

    monkeypatch.setattr("urllib.request.OpenerDirector.open", redirect)
    with pytest.raises(ValueError, match="来源域名之外"):
        backend.infrastructure.fetch._bounded_fetch(url, {"source.example"}, policy="open", verify_tls=False)
    assert requests == [url]


def test_source_fetch_reports_untrusted_certificate_without_retrying(monkeypatch):
    requests = []
    monkeypatch.setattr(backend.infrastructure.fetch.socket, "getaddrinfo", lambda *args, **kwargs: [(0, 0, 0, "", ("1.1.1.1", 443))])

    def reject(self, request, timeout):
        requests.append(request.full_url)
        raise URLError(ssl.SSLCertVerificationError(1, "upstream diagnostic"))

    monkeypatch.setattr("urllib.request.OpenerDirector.open", reject)
    url = "https://source.example/"
    with pytest.raises(ValueError, match="source.example 的 HTTPS 证书验证失败") as failure:
        backend.infrastructure.fetch._bounded_fetch(url, {"source.example"}, policy="open")
    assert "upstream diagnostic" not in str(failure.value)
    assert requests == [url]


def test_deleted_sources_leave_catalog_and_preserve_batch_history():
    source_id = "deleted-source"
    batch_id = "deleted-source-history"
    with backend.db.connect() as db:
        db.execute("INSERT INTO sources(id,category,name,url,deleted_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                   (source_id,"removed-only-category","Removed placeholder","各平台",backend.db.now(),backend.db.now(),backend.db.now()))
        db.execute("INSERT INTO batches(id,name,created_at,source_name,status) VALUES(?,?,?,?,?)",
                   (batch_id,"Historical batch",backend.db.now(),"Removed placeholder","completed_with_errors"))
        db.execute("INSERT INTO batch_sources(id,batch_id,source_id,status,updated_at) VALUES(?,?,?,?,?)",
                   ("deleted-source-task",batch_id,source_id,"failed",backend.db.now()))
        db.execute("INSERT INTO batch_events(batch_id,source_id,stage,status,detail,created_at) VALUES(?,?,?,?,?,?)",
                   (batch_id,source_id,"adapt","failed","No entry",backend.db.now()))
    backend.db.init_db()  # Repeated startup migrations retain removal markers and history.
    catalog = client.get("/api/sources", params={"limit":1}).json()
    assert "removed-only-category" not in catalog["categories"]
    assert client.get("/api/sources", params={"category":"removed-only-category"}).json()["total"] == 0
    assert client.get("/api/sources", params={"q":"Removed placeholder"}).json()["items"] == []
    with backend.db.connect() as db:
        assert catalog["total"] == db.execute("SELECT COUNT(*) FROM sources WHERE deleted_at=''").fetchone()[0]
        assert db.execute("SELECT COUNT(*) FROM batches WHERE id=?", (batch_id,)).fetchone()[0] == 1
    history = client.get(f"/api/batches/{batch_id}/sources").json()
    assert history["sources"][0]["name"] == "Removed placeholder"
    assert history["sources"][0]["status"] == "failed"
    assert history["events"][0]["detail"] == "No entry"
    assert history["events"][0]["source_name"] == "Removed placeholder"
    with patch.object(backend.config, "_public_profile", return_value={"configured":True}), patch.object(backend.workers.threading, "Thread") as thread:
        created = client.post("/api/batches/from-sources", json={"source_ids":[source_id]})
        assert created.status_code == 422
        assert client.post(f"/api/batches/{batch_id}/sources/{source_id}/retry").status_code == 409
        thread.assert_not_called()
    with backend.db.connect() as db:
        assert db.execute("SELECT status FROM batch_sources WHERE id='deleted-source-task'").fetchone()[0] == "failed"


def test_source_ledger_filters_and_resumes_idle_galleries(isolated_collector_db):
    now = backend.db.now()
    with backend.db.connect() as db:
        for source_id, name, state, adapter in (
            ("ready-open", "Ready open", "ready", 1),
            ("ready-busy", "Ready busy", "ready", 1),
            ("needs-check", "Needs check", "failed", 0),
            ("catalog-only", "Catalog only", None, 0),
        ):
            db.execute("INSERT INTO sources(id,category,name,url,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                       (source_id, "test", name, f"https://{source_id}.example", now, now))
            if state:
                db.execute("""INSERT INTO gallery_sources(source_id,canonical_url,state,adapter_version)
                    VALUES(?,?,?,?)""", (source_id, f"https://{source_id}.example", state, adapter))
        db.execute("INSERT INTO batches(id,name,created_at,source_name,status) VALUES(?,?,?,?,?)",
                   ("busy-batch", "busy", now, "Ready busy", "running"))
        db.execute("""INSERT INTO batch_sources(id,batch_id,source_id,status,stage,updated_at)
            VALUES(?,?,?,?,?,?)""", ("busy-task", "busy-batch", "ready-busy", "running", "collect", now))
        db.execute("""INSERT INTO records(id,batch_id,file,stored_file,discipline,subfield,image_type,knowledge_point,description,image_sha256,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                   ("ready-record", "busy-batch", "x.png", "x.png", "science", "math", "diagram", "point", "description", "digest-ready", now, now))
        db.execute("INSERT INTO provenance(record_id,source_url,source_name,source_id) VALUES(?,?,?,?)",
                   ("ready-record", "https://ready-open.example/x.png", "Ready open", "ready-open"))
    ready = client.get("/api/sources", params={"gallery": "ready"}).json()
    assert {item["name"] for item in ready["items"]} == {"Ready open", "Ready busy"}
    catalog = client.get("/api/sources", params={"gallery": "none"}).json()
    assert [item["name"] for item in catalog["items"]] == ["Catalog only"]
    collected = client.get("/api/sources", params={"collected": "yes"}).json()
    assert [item["name"] for item in collected["items"]] == ["Ready open"]
    assert client.get("/api/sources", params={"gallery": "elsewhere"}).status_code == 422
    queued = client.post("/api/sources/resume-ready")
    assert queued.status_code == 202 and queued.json()["count"] == 1
    with backend.db.connect() as db:
        job = db.execute("SELECT source_id FROM gallery_jobs WHERE kind='incremental'").fetchone()
    assert job["source_id"] == "ready-open"
    assert client.post("/api/sources/resume-ready").json()["count"] == 0


def test_source_history_and_duplicate_observations_are_reported():
    with backend.db.connect() as db:
        db.execute("INSERT INTO sources(id,category,name,url,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                   ("history-source","test","History source","https://history.example",backend.db.now(),backend.db.now()))
        batch_id = "history-batch"
        db.execute("INSERT INTO batches(id,name,created_at,source_name,status) VALUES(?,?,?,?,?)",
                   (batch_id,"history","2026-11-18T00:00:00+00:00","history","imported"))
        db.execute("INSERT INTO records(id,batch_id,file,stored_file,discipline,subfield,image_type,knowledge_point,description,image_sha256,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   ("history-record",batch_id,"x.png","x.png","science","math","diagram","point","description","digest-1",backend.db.now(),backend.db.now()))
        db.execute("INSERT INTO provenance(record_id,source_url,source_name,source_id) VALUES(?,?,?,?)",
                   ("history-record","https://history.example/x.png","History source","history-source"))
        db.execute("INSERT INTO image_hashes(sha256,record_id,first_batch_id,first_source_id,first_source_url,created_at) VALUES(?,?,?,?,?,?)",
                   ("digest-1","history-record",batch_id,"history-source","https://history.example/x.png",backend.db.now()))
        db.execute("INSERT INTO image_observations(sha256,batch_id,source_id,image_url,outcome,first_record_id,created_at) VALUES(?,?,?,?,?,?,?)",
                   ("digest-1","later-batch","history-source","https://history.example/copy.png","duplicate","history-record",backend.db.now()))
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
    with backend.db.connect() as db:
        for source_id in source_ids:
            db.execute("INSERT INTO sources(id,category,name,url,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                       (source_id,"test",source_id,"https://example.org",backend.db.now(),backend.db.now()))
    class NoStart:
        def __init__(self,*args,**kwargs): pass
        def start(self): pass
    with patch.object(backend.workers.threading,"Thread",NoStart):
        response = client.post("/api/batches/from-sources",json={"source_ids":source_ids})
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
    with backend.db.connect() as db:
        db.execute("INSERT INTO sources(id,category,name,url,acquisition,extra_hosts,access_policy,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT (id) DO UPDATE SET category=excluded.category,name=excluded.name,url=excluded.url,acquisition=excluded.acquisition,extra_hosts=excluded.extra_hosts,access_policy=excluded.access_policy,created_at=excluded.created_at,updated_at=excluded.updated_at",
                   (source_id, "test", source_id, url, acquisition, "", "auto", backend.db.now(), backend.db.now()))
        batch_id = f"batch-{source_id}"
        db.execute("INSERT INTO batches(id,name,created_at,source_name,status) VALUES(?,?,?,?,?) ON CONFLICT (id) DO UPDATE SET name=excluded.name,created_at=excluded.created_at,source_name=excluded.source_name,status=excluded.status",
                   (batch_id, "collect", backend.db.now(), source_id, "queued"))
        db.execute("DELETE FROM batch_sources WHERE batch_id=?", (batch_id,))
        db.execute("INSERT INTO batch_sources(id,batch_id,source_id,updated_at) VALUES(?,?,?,?)",
                   (f"bs-{source_id}", batch_id, source_id, backend.db.now()))
        db.commit()
    return batch_id


def _fake_fetch(image_blob: bytes):
    def fetch(url, hosts, limit=3_000_000, extra_hosts=None, credentials=None, policy=None, *, verify_tls=True):
        if url.lower().endswith((".png", ".jpg", ".jpeg")):
            return image_blob, "image/png", url
        return b'<html><body><img src="/photo.png" srcset="/photo2.png 2x"></body></html>', "text/html", url
    return fetch


_TEST_MANUAL_SCRIPT = """
from collections import deque
import json
from urllib.parse import urldefrag, urlparse
from app.collection import page as parsing
from app.infrastructure import fetch

def collect(ctx):
    entry = ctx["entry_url"]
    cursor = ctx.get("cursor") or ""
    state = json.loads(cursor) if cursor.startswith("{") else {"pending": [cursor or entry], "visited": []}
    pending = deque(state["pending"])
    visited = set(state["visited"])
    max_pages = int(ctx.get("max_pages") or 120)
    pages = 0
    scope = {urlparse(entry).hostname or ""}
    while pending and pages < max_pages:
        url = pending.popleft()
        if url in visited:
            continue
        pages += 1
        blob, mime, final = fetch._bounded_fetch(url, scope, 3_000_000)
        visited.update((url, urldefrag(final).url))
        remaining = [u for u in pending if u not in visited]
        yield {"event": "page", "url": final, "cursor": json.dumps({"pending": [url, *remaining], "visited": sorted(visited - {url})})}
        links = parsing._Links()
        links.feed(blob.decode("utf-8", "replace"))
        for cand in parsing.select_html_candidates(links, final, hosts=scope):
            yield {"event": "item", "image_url": cand["url"], "page_url": final}
        nxt = parsing.next_page_urls(links.page_links, links.next, final, scope)
        secs = parsing.select_section_pages(links.page_links, final, scope, skip=visited | set(pending), use_agent=False)
        for child in [*nxt, *secs]:
            if child not in visited and child not in pending:
                pending.append(child)
    rem = [u for u in pending if u not in visited]
    yield {"event": "done", "next_cursor": json.dumps({"pending": rem, "visited": sorted(visited)}) if rem else "", "exhausted": not rem}
"""


def _run_manual_test_script(script_code, *, entry_url, cursor="", max_pages=2, max_items=10, **_kwargs):
    ns = {"__builtins__": __builtins__}
    exec(script_code, ns)
    ctx = {"entry_url": entry_url, "cursor": cursor, "max_pages": max_pages, "max_items": max_items,
           "mode": _kwargs.get("mode", "collect"), "headers": _kwargs.get("headers") or {},
           "cookies": _kwargs.get("cookies") or "", "artifacts_dir": ""}
    events, errors, gates, done, count = [], [], [], None, 0
    try:
        for ev in ns["collect"](ctx) or []:
            if not isinstance(ev, dict):
                continue
            events.append(ev)
            if ev.get("event") == "error":
                errors.append(ev)
            elif ev.get("event") == "gate":
                gates.append(ev)
            elif ev.get("event") == "done":
                done = ev
            elif ev.get("event") == "item":
                count += 1
                if max_items and count >= max_items:
                    break
        ok = not any(ev.get("fatal") for ev in errors)
    except Exception as exc:
        errors.append({"event": "error", "fatal": True, "message": str(exc)})
        ok = False
    return {"ok": ok, "timed_out": False, "returncode": 0 if ok else 1, "events": events, "item_count": count,
            "page_count": sum(1 for ev in events if ev.get("event") == "page"), "errors": errors, "gates": gates,
            "done": done, "trial_checks": [], "stdout": "", "stderr": errors[0]["message"] if errors else ""}


def _patch_manual_script_env(monkeypatch, *, script_code: str = _TEST_MANUAL_SCRIPT, author_fn=None):
    from urllib.parse import urlsplit
    from app.collection import sandbox

    monkeypatch.setenv("AGENT_API_KEY", "agent-test-key")
    monkeypatch.setenv("AGENT_MAIN_MODEL", "main-test")
    monkeypatch.setenv("AGENT_SUB_MODEL", "sub-test")

    def probe_http(url, *, verify_tls=False, **_kwargs):
        blob, mime, final = backend.infrastructure.fetch._bounded_fetch(
            url, {urlsplit(url).hostname or ""}, 3_000_000, verify_tls=verify_tls
        )
        return {"url": url, "final_url": final, "status": 200, "content_type": mime, "links": [],
                "html_digest": blob.decode("utf-8", "replace") if mime in {"text/html", "application/xhtml+xml"} else ""}

    def fetch_media(url, *, max_bytes=20 * 1024 * 1024, verify_tls=True, **_kwargs):
        return backend.infrastructure.fetch._bounded_fetch(
            url, {urlsplit(url).hostname or ""}, max_bytes, verify_tls=verify_tls
        )

    def default_author(prompt, model, *, entry_url, credentials=None, timeout_seconds=300):
        return (
            {"status": "ready", "strategy_summary": "测试嗅探脚本", "script_code": script_code,
             "media_hosts": [urlsplit(entry_url).hostname or ""], "notes": ""},
            {"probe_calls": 1, "test_calls": 1},
        )

    monkeypatch.setattr(sandbox, "probe_http", probe_http)
    monkeypatch.setattr(sandbox, "fetch_media", fetch_media)
    monkeypatch.setattr(sandbox, "run_script", _run_manual_test_script)
    monkeypatch.setattr(backend.infrastructure.agent, "run_authoring_agent", author_fn or default_author)


def _collector_config(**overrides):
    payload = {"policy": "open", "allow_private_hosts": False, **overrides}
    response = client.post("/api/config/collector", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


from conftest import isolated_collector_db


VISION_RELATED = {"relevance": "related", "reason": "图中央的横纵坐标轴及其交点可用于解释坐标原点。", "subject": "数学", "image_type": "统计图"}
VISION_ANNOTATION = {
    "supported": True, "knowledge_point": "坐标平面的原点",
    "image_evidence": "图中横纵轴的交点标为零，横轴刻度沿水平方向依次排列。纵轴的刻度沿竖直方向排列，竖直网格线和水平网格线在轴上分别对应各自的刻度。",
    "explanation": "横纵轴的交点同时处在两条轴的零刻度处，因此只有这个位置的横坐标和纵坐标都为零。对图中其他网格交点，可以沿竖直网格线投影到横轴读取横坐标，沿水平网格线投影到纵轴读取纵坐标。这样读到的两个值按先横后纵的约定组成有序数对，它们分别描述点沿两条垂直方向相对原点的位移。同一竖直网格线上的点具有相同横坐标，若位于不同的水平网格线则具有不同纵坐标，因此只看其中一次投影不足以确定点的位置。",
    "evidence_anchors": ["横纵轴的交点", "竖直网格线"],
}
VISION_AUDIT_PASS = {"passed": True, "blocking_issues": [], "summary": "知识点严谨且可从图中直接推出，无阻断项。", "fix_instruction": ""}
VISION_AUDIT_BLOCK = {
    "passed": False,
    "blocking_issues": [{"category": "过度推理", "detail": "文中声称了图中未标注的背景信息"}],
    "summary": "存在脱离图像的过度推理",
    "fix_instruction": "删去图中未标注的背景推断，仅保留由坐标轴和网格线可直接推出的内容。",
}


@pytest.fixture
def collector_vision(monkeypatch):
    monkeypatch.setattr(backend.vision.service, "model_settings", lambda: ("https://vision.example", "test-key", "test-model"))
    monkeypatch.setattr(backend.vision.service, "_screen_image", lambda *args, **kwargs: VISION_RELATED)
    monkeypatch.setattr(backend.vision.service, "_process_vision", lambda *args, **kwargs: None)


def _responses_result(output, prompt_tokens=1, completion_tokens=1):
    text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
    return {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
            "usage": {"input_tokens": prompt_tokens, "output_tokens": completion_tokens}}


def _vision_response(output, prompt_tokens=10, completion_tokens=2):
    return io.BytesIO(json.dumps(_responses_result(output, prompt_tokens, completion_tokens)).encode())


@pytest.fixture
def vision_provider(monkeypatch):
    monkeypatch.setenv("VISION_API_KEY", "test-key")
    monkeypatch.setenv("VISION_MODEL", "test-vision")
    monkeypatch.setenv("VISION_API_BASE_URL", "https://example.invalid/v1")


def _collected_vision_record(record_id="vision-image", *, batch_id="vision-batch", queued=True):
    (backend.db.IMAGE_DIR / f"{record_id}.png").write_bytes(_png_with_dimensions(2000, 1700))
    with backend.db.connect() as db:
        db.execute("INSERT INTO batches(id,name,created_at,status) VALUES(?,?,?,'completed') ON CONFLICT DO NOTHING",
                   (batch_id, batch_id, backend.db.now()))
        db.execute("""INSERT INTO records(id,batch_id,file,stored_file,discipline,subfield,image_type,
            knowledge_point,description,quality,created_at,updated_at)
            VALUES(?,?,?,?,'临床医学','待分类','医学影像','待生成','采集图片','pass',?,?)""",
            (record_id, batch_id, f"{record_id}.png", f"{record_id}.png", backend.db.now(), backend.db.now()))
        backend.records.service.log_event(db, record_id, "collected", "测试来源")
        if queued:
            db.execute("INSERT INTO record_vision(record_id,automatic) VALUES(?,1)", (record_id,))


class RunVisionNow:
    def __init__(self, *, target, args, daemon):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


@pytest.mark.parametrize("relevance", ["unrelated", "uncertain", "related"])
def test_vision_gates_generation_and_preserves_local_check(isolated_collector_db, vision_provider, monkeypatch, relevance):
    _collected_vision_record()
    calls = []

    def respond(request, **kwargs):
        import base64
        payload = json.loads(request.data)
        content = payload["input"][0]["content"]
        image = base64.b64decode(content[1]["image_url"].split(",", 1)[1])
        with Image.open(io.BytesIO(image)) as preview:
            calls.append((payload, max(preview.size)))
        if len(calls) == 1:
            return _vision_response({**VISION_RELATED, "relevance": relevance})
        if len(calls) == 2:
            return _vision_response(VISION_ANNOTATION)
        return _vision_response(VISION_AUDIT_PASS)

    monkeypatch.setattr(backend.infrastructure.provider, "urlopen", respond)
    with patch.object(backend.workers.threading, "Thread", RunVisionNow):
        assert client.post("/api/batches/vision-batch/vision/retry").status_code == 202
    vision = client.get("/api/batches/vision-batch/sources").json()["vision"]
    record = client.get("/api/records", params={"batch_id": "vision-batch"}).json()["items"][0]
    assert record["quality"] == "pass" and record["status"] == "pending"
    assert not vision["can_retry"] and vision["failures"] == []
    assert vision["job"]["processed"] == vision["job"]["total"] == 1
    assert calls[0][1] == 1024 and calls[0][0]["max_output_tokens"] == 16384 and calls[0][0]["reasoning"] == {"effort": "high"}
    if relevance == "related":
        assert len(calls) == 3 and calls[1][1] == 1600 and calls[2][1] == 1600
        assert vision["counts"] == {"generated": 1}
        assert (record["discipline"], record["subfield"], record["image_type"]) == ("科学", "数学", "统计图")
        assert record["knowledge_point"] == VISION_ANNOTATION["knowledge_point"]
        assert record["audit_status"] == "passed"
    else:
        assert len(calls) == 1 and vision["counts"] == {relevance: 1}
        assert record["knowledge_point"] == "待生成"
    assert (backend.db.IMAGE_DIR / "vision-image.png").is_file()


@pytest.mark.parametrize("stage", ["recognition", "generation", "audit"])
def test_vision_retry_only_repeats_failed_stage(isolated_collector_db, vision_provider, stage, monkeypatch):
    monkeypatch.setattr(backend.vision.service.time, "sleep", lambda *_: None)
    _collected_vision_record()
    failure = HTTPError("https://example.invalid/v1/chat/completions", 429, "limited", {}, None)
    prefix = ([] if stage == "recognition" else [_vision_response(VISION_RELATED)]) + (
        [_vision_response(VISION_ANNOTATION)] if stage == "audit" else []
    )
    responses = prefix + [failure, failure]
    with patch.object(backend.infrastructure.provider, "urlopen", side_effect=responses) as model, \
         patch.object(backend.workers.threading, "Thread", RunVisionNow):
        assert client.post("/api/batches/vision-batch/vision/retry").status_code == 202
    assert model.call_count == len(responses)
    result = client.get("/api/batches/vision-batch/sources").json()
    assert result["status"] == "completed"
    assert result["vision"]["counts"] == {f"{stage}_failed": 1}
    assert "HTTP 429" in result["vision"]["failures"][0]["error"]
    if stage == "recognition":
        retry_responses = [_vision_response(VISION_RELATED), _vision_response(VISION_ANNOTATION), _vision_response(VISION_AUDIT_PASS)]
    elif stage == "generation":
        retry_responses = [_vision_response(VISION_ANNOTATION), _vision_response(VISION_AUDIT_PASS)]
    else:
        retry_responses = [_vision_response(VISION_AUDIT_PASS)]
    with patch.object(backend.infrastructure.provider, "urlopen", side_effect=retry_responses) as model, \
         patch.object(backend.workers.threading, "Thread", RunVisionNow), \
         patch.object(backend.infrastructure.fetch, "_bounded_fetch", side_effect=AssertionError("retry must not download")):
        assert client.post("/api/batches/vision-batch/vision/retry").status_code == 202
    assert model.call_count == len(retry_responses)
    with backend.db.connect() as db:
        attempts = [tuple(attempt) for attempt in db.execute("SELECT stage,status FROM model_usage ORDER BY id")]
    expected = [("recognition", "succeeded"), ("generation", "succeeded"), ("audit", "succeeded")]
    expected.insert({"recognition": 0, "generation": 1, "audit": 2}[stage], (stage, "failed"))
    assert attempts == expected
    assert client.post("/api/batches/vision-batch/vision/retry").status_code == 409


def test_invalid_vision_result_is_retryable_without_generation(isolated_collector_db, vision_provider):
    _collected_vision_record()
    with patch.object(backend.infrastructure.provider, "urlopen", return_value=_vision_response({**VISION_RELATED, "subject": "超出学科表"})) as model:
        result = client.post("/api/records/vision-image/generate").json()
    assert result["vision_state"] == "recognition_failed" and model.call_count == 1
    assert client.get("/api/dashboard").json()["model_tokens"] == 12  # Billed even though the classification was invalid.


@pytest.mark.parametrize("operation", ["edit", "review"])
def test_vision_preserves_human_changes_during_generation(isolated_collector_db, vision_provider, operation):
    _collected_vision_record()

    def respond(request, **kwargs):
        if json.loads(request.data).get("max_output_tokens") == 16384:
            return _vision_response(VISION_RELATED)
        if operation == "edit":
            manual = {key: value for key, value in row().items() if key not in ("id", "file")}
            manual["description"] += "补充说明横轴与纵轴的量纲和对应关系。"
            assert client.patch("/api/records/vision-image", json=manual).status_code == 200
        else:
            assert client.post("/api/records/vision-image/review", json={"status": "rejected"}).status_code == 200
        return _vision_response(VISION_ANNOTATION)

    with patch.object(backend.infrastructure.provider, "urlopen", side_effect=respond):
        result = client.post("/api/records/vision-image/generate").json()
    assert result["discarded"] and result["suggestion"] is None
    record = client.get("/api/records/vision-image").json()
    assert record["knowledge_point"] == (row()["knowledge_point"] if operation == "edit" else "待生成")
    assert record["status"] == ("pending" if operation == "edit" else "rejected")
    assert client.get("/api/batches/vision-batch/sources").json()["vision"]["can_retry"] is False


def test_vision_batch_and_single_runs_do_not_overlap(isolated_collector_db, vision_provider):
    _collected_vision_record()
    entered, release = threading.Event(), threading.Event()

    def respond(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return _vision_response({**VISION_RELATED, "relevance": "unrelated"})

    threads = []
    real_thread = threading.Thread

    def start_thread(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        threads.append(thread)
        return thread

    with patch.object(backend.infrastructure.provider, "urlopen", side_effect=respond) as model:
        with patch.object(backend.workers, "threading", type("WorkerThreads", (), {"Thread": staticmethod(start_thread)})):
            try:
                assert client.post("/api/batches/vision-batch/vision/retry").status_code == 202
                assert entered.wait(5)
                assert client.get("/api/batches/vision-batch/sources").json()["vision"]["counts"] == {"recognition_running": 1}
                assert client.post("/api/batches/vision-batch/vision/retry").status_code == 409
                assert client.post("/api/records/vision-image/generate").status_code == 409
            finally:
                release.set()
                for thread in threads:
                    thread.join(5)
    assert model.call_count == 1
    assert client.get("/api/batches/vision-batch/sources").json()["vision"]["job"]["status"] == "completed"


def test_vision_migration_and_restart_preserve_retryable_stages(isolated_collector_db, vision_provider):
    _collected_vision_record("legacy", queued=False)
    _collected_vision_record("legacy-edited", queued=False)
    _collected_vision_record("legacy-reviewed", queued=False)
    _collected_vision_record("recognizing")
    _collected_vision_record("generating")
    assert client.post("/api/import", files={"file": ("sample.zip", package([{**row("zip-legacy"), "knowledge_point": "待生成"}]), "application/zip")}).status_code == 200
    with backend.db.connect() as db:
        backend.records.service.log_event(db, "legacy-edited", "edited")
        backend.records.service.log_event(db, "legacy-reviewed", "reviewed")
        db.execute("UPDATE record_vision SET active_stage='recognition' WHERE record_id='recognizing'")
        db.execute("UPDATE record_vision SET relevance='related',subject='数学',active_stage='generation' WHERE record_id='generating'")
        db.execute("INSERT INTO batch_vision_jobs(batch_id,status,total) VALUES('vision-batch','running',3)")
    with patch.object(backend.infrastructure.provider, "urlopen") as model:
        backend.db.init_db()
    model.assert_not_called()
    summary = client.get("/api/batches/vision-batch/sources").json()["vision"]
    assert summary["counts"] == {"recognition_pending": 1, "recognition_failed": 1, "generation_failed": 1}
    assert summary["can_retry"] and summary["job"]["status"] == "failed"
    with backend.db.connect() as db:
        assert {row[0] for row in db.execute("SELECT record_id FROM record_vision")} == {"legacy", "recognizing", "generating"}


def test_batch_vision_requires_configuration_and_finished_collection(isolated_collector_db, monkeypatch):
    _collected_vision_record()
    monkeypatch.delenv("VISION_API_KEY", raising=False)
    monkeypatch.delenv("VISION_MODEL", raising=False)
    assert client.post("/api/batches/vision-batch/vision/retry").status_code == 503
    assert client.get("/api/batches/vision-batch/sources").json()["vision"]["counts"] == {"recognition_pending": 1}
    monkeypatch.setenv("VISION_API_KEY", "test-key")
    monkeypatch.setenv("VISION_MODEL", "test-vision")
    with backend.db.connect() as db:
        db.execute("UPDATE batches SET status='running' WHERE id='vision-batch'")
    assert client.post("/api/batches/vision-batch/vision/retry").status_code == 409


def test_collector_keeps_screened_image_when_generation_fails(isolated_collector_db, vision_provider, monkeypatch):
    source_id = "vision-source"
    batch_id = _prepare_collect_source(source_id)
    _patch_manual_script_env(monkeypatch)
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda *_: None)
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", _fake_fetch(_png_bytes()))
    responses = [_vision_response(VISION_RELATED), URLError(TimeoutError()), URLError(TimeoutError())]
    with patch.object(backend.infrastructure.provider, "urlopen", side_effect=responses) as model:
        from app.jobs import repository, service
        backend.collection.manual._source_task(batch_id, source_id)
        queued = repository.list_jobs(limit=10, offset=0, batch_id=batch_id, kind="vision_auto")["items"]
        assert len(queued) == 1 and queued[0]["status"] == "queued"
        assert model.call_count == 1
        service.execute(queued[0]["id"], heartbeat=False)
    summary = client.get(f"/api/batches/{batch_id}/sources").json()
    assert model.call_count == len(responses)
    assert summary["status"] == "completed" and summary["sources"][0]["status"] == "succeeded"
    assert summary["vision"]["counts"] == {"generation_failed": 1}
    assert "超时" in summary["vision"]["failures"][0]["error"]


def test_record_vision_filter_and_bulk_process_across_pages(isolated_collector_db, vision_provider):
    _collected_vision_record("a-recognition")
    _collected_vision_record("b-generation", batch_id="other-batch")
    _collected_vision_record("c-unrelated")
    _collected_vision_record("d-pending")
    _collected_vision_record("e-edited")
    with backend.db.connect() as db:
        db.execute("UPDATE record_vision SET relevance='failed' WHERE record_id IN ('a-recognition','e-edited')")
        db.execute("UPDATE record_vision SET relevance='related',generation='failed',subject='数学',image_type='统计图' WHERE record_id='b-generation'")
        db.execute("UPDATE record_vision SET relevance='unrelated' WHERE record_id='c-unrelated'")
        backend.records.service.log_event(db, "e-edited", "edited")
    filtered = client.get("/api/records", params={"vision_state": "failed", "limit": 1}).json()
    assert len(filtered["items"]) == 1 and filtered["total"] == filtered["vision_eligible"] == 2
    batch_filtered = client.get("/api/records", params={"vision_state": "failed", "batch_id": "vision-batch", "q": "a-recognition"}).json()
    assert [row["id"] for row in batch_filtered["items"]] == ["a-recognition"]
    assert client.get("/api/records", params={"vision_state": "unrelated"}).json()["vision_eligible"] == 0
    assert client.get("/api/records", params={"vision_state": "bad-state"}).status_code == 422
    with patch.object(backend.infrastructure.provider, "urlopen") as provider:
        assert client.post("/api/records/vision/jobs", json={"filters": {"vision_state": "failed"}, "max_count": 1}).status_code == 409
    provider.assert_not_called()
    with patch.object(backend.infrastructure.provider, "urlopen", side_effect=[
        _vision_response(VISION_RELATED),
        _vision_response(VISION_ANNOTATION),
        _vision_response(VISION_AUDIT_PASS),
        _vision_response(VISION_ANNOTATION),
        _vision_response(VISION_AUDIT_PASS),
    ]) as provider, \
         patch.object(backend.workers.threading, "Thread", RunVisionNow):
        response = client.post("/api/records/vision/jobs", json={"filters": {"vision_state": "failed"}, "max_count": 2})
    assert response.status_code == 202 and response.json()["total"] == 2
    assert provider.call_count == 5
    job = client.get("/api/records/vision/job").json()["job"]
    assert job["id"] == response.json()["id"] and job["status"] == "completed"
    assert job["generated"] == job["processed"] == job["audit_passed"] == 2
    assert client.get("/api/records", params={"vision_state": "failed"}).json()["total"] == 0
    assert client.get("/api/records/d-pending").json()["vision_state"] == "recognition_pending"


def test_record_vision_bulk_skips_protected_records_and_rejects_overlap(isolated_collector_db, vision_provider):
    for record_id in ("a-selected", "b-selected", "c-protected", "d-not-selected"):
        _collected_vision_record(record_id)
    with backend.db.connect() as db:
        backend.records.service.log_event(db, "c-protected", "reviewed")
    started = []

    class DeferredThread(RunVisionNow):
        def start(self):
            started.append(self)

    with patch.object(backend.workers.threading, "Thread", DeferredThread):
        response = client.post("/api/records/vision/jobs", json={"record_ids": ["a-selected", "a-selected", "b-selected", "c-protected"]})
    assert response.status_code == 202 and response.json()["total"] == 2 and response.json()["skipped"] == 1
    assert client.post("/api/records/vision/jobs", json={"record_ids": ["a-selected"]}).status_code == 409
    assert client.post("/api/records/a-selected/generate").status_code == 409
    assert client.post("/api/batches/vision-batch/vision/retry").status_code == 409
    assert client.get("/api/batches/vision-batch/sources").json()["vision"]["review_running"]
    assert client.post("/api/records/b-selected/review", json={"status": "rejected"}).status_code == 200
    with patch.object(backend.infrastructure.provider, "urlopen", return_value=_vision_response({**VISION_RELATED, "relevance": "unrelated"})) as provider:
        started[0].target(*started[0].args)
    assert provider.call_count == 1
    job = client.get("/api/records/vision/job").json()["job"]
    assert job["status"] == "completed" and job["unrelated"] == 1 and job["skipped"] == 1
    assert client.get("/api/records/d-not-selected").json()["vision_state"] == "recognition_pending"
    assert client.get("/api/batches/vision-batch/sources").json()["vision"]["can_retry"]


def test_record_vision_bulk_reservation_is_released_after_restart(isolated_collector_db, vision_provider):
    _collected_vision_record()

    class DeferredThread(RunVisionNow):
        def start(self):
            pass

    with patch.object(backend.workers.threading, "Thread", DeferredThread):
        assert client.post("/api/records/vision/jobs", json={"record_ids": ["vision-image"]}).status_code == 202
    backend.db.init_db()
    job = client.get("/api/records/vision/job").json()["job"]
    assert job["status"] == "failed" and "重启" in job["error"]
    assert client.get("/api/records").json()["vision_eligible"] == 1
    assert client.get("/api/batches/vision-batch/sources").json()["vision"]["can_retry"]


def _png_with_dimensions(width, height):
    buffer = io.BytesIO()
    with Image.new("RGB", (width, height), "black") as image:
        image.save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.parametrize(("mode", "dimensions", "expected"), [
    ("720p", (1280, 720), "review"),
    ("720p", (720, 1280), "review"),
    ("720p", (1279, 720), "below_resolution"),
    ("1080p", (1920, 1080), "review"),
    ("1080p", (1920, 1079), "below_resolution"),
])
def test_resolution_preset_uses_both_edges_in_either_orientation(mode, dimensions, expected):
    # Blank images meet the size gate at the boundary but still need clarity review.
    _, quality, _ = backend.records.service.image_quality(_png_with_dimensions(*dimensions), minimum_resolution=backend.constants.RESOLUTION_PRESETS[mode])
    assert quality == expected


def test_collector_configuration_validates_and_persists_limits(isolated_collector_db):
    path = "/api/config/collector"
    defaults = client.get(path).json()
    assert (defaults["max_image_mib"], defaults["resolution_mode"]) == (20, "any")
    assert "max_batch_sources" not in defaults
    saved = _collector_config(max_image_mib=12, max_batch_sources=7, resolution_mode="custom",
                              custom_long_edge=1100, custom_short_edge=600)
    assert client.get(path).json() == saved
    assert (saved["max_image_mib"], saved["resolution_mode"],
            saved["custom_long_edge"], saved["custom_short_edge"]) == (12, "custom", 1100, 600)
    for invalid in ({"max_image_mib": 0}, {"max_image_mib": 101},
                    {"resolution_mode": "invalid"}, {"custom_long_edge": 500}):
        assert client.post(path, json={**saved, **invalid}).status_code == 422
    assert client.get(path).json() == saved


def test_batch_accepts_and_paginates_over_one_thousand_sources(isolated_collector_db, monkeypatch):
    ids = [f"source-{index:04}" for index in range(1001)]
    with backend.db.connect() as db:
        db.execute("INSERT INTO app_settings VALUES('collector.max_batch_sources','1')")
        db.executemany("INSERT INTO sources(id,name,created_at,updated_at) VALUES(?,?,?,?)",
                       ((source_id, source_id, backend.db.now(), backend.db.now()) for source_id in ids))
    monkeypatch.setattr(backend.config, "_public_profile", lambda _: {"configured": True})
    dispatched = []

    class NoStart:
        def __init__(self, *, target, args, daemon):
            dispatched.append(args)

        def start(self):
            pass

    with patch.object(backend.workers.threading, "Thread", NoStart):
        refused = client.post("/api/batches/from-sources", json={"name": "invalid", "source_ids": [*ids, "unknown"]})
        accepted = client.post("/api/batches/from-sources", json={"source_ids": [*ids, ids[0]]})
    assert refused.status_code == 422
    assert accepted.status_code == 200 and accepted.json()["sources"] == len(ids)
    from app.jobs.repository import get
    assert len(dispatched) == 1
    assert get(dispatched[0][0])["batch_id"] == accepted.json()["id"]
    assert get(dispatched[0][0])["kind"] == "manual_dispatch"
    page = client.get("/api/sources", params={"offset": 1000, "limit": 50, "manual_available": True}).json()
    assert page["total"] == 1001 and [item["id"] for item in page["items"]] == ids[-1:]
    batch_page = client.get(f"/api/batches/{accepted.json()['id']}/sources", params={"source_offset": 1000}).json()
    assert batch_page["source_total"] == 1001 and [item["source_id"] for item in batch_page["sources"]] == ids[-1:]
    with backend.db.connect() as db:
        assert db.execute("SELECT id FROM batches WHERE name='invalid'").fetchone() is None

    planner_pages = []
    processed = []

    def plan(prompt, _model, *, schema):
        assert schema == backend.infrastructure.agent.DISPATCH_SCHEMA
        page = [item["source_id"] for item in json.loads(prompt.split("\n")[-1])]
        planner_pages.append(page)
        return {"source_order": list(reversed(page)), "summary": "planned"}

    def finish_source(batch_id, source_id):
        processed.append(source_id)
        with backend.db.connect() as db:
            db.execute("UPDATE batch_sources SET status='succeeded' WHERE batch_id=? AND source_id=?", (batch_id, source_id))

    monkeypatch.setattr(backend.config, "_profile", lambda _: {"main_agent_model": "planner"})
    monkeypatch.setattr(backend.infrastructure.agent, "_run_codex", plan)
    monkeypatch.setattr(backend.collection.manual, "_source_task", finish_source)
    backend.batches.service._dispatch_batch(accepted.json()["id"])
    assert all(0 < len(page) <= backend.constants.SOURCE_DISPATCH_PAGE_SIZE for page in planner_pages)
    assert processed == [source_id for page in planner_pages for source_id in reversed(page)]
    assert sorted(processed) == ids


def test_source_collection_uses_saved_download_limit_and_skips_below_custom_resolution(isolated_collector_db, collector_vision, monkeypatch):
    source_id, url = "custom-res", "https://custom-res.example/"
    batch_id = _prepare_collect_source(source_id, url=url)
    _collector_config(max_image_mib=14, resolution_mode="custom", custom_long_edge=1100, custom_short_edge=600)
    accepted = _png_with_dimensions(600, 1100)
    rejected = _png_with_dimensions(1100, 599)
    requests = []

    def fetch(target, hosts, limit=3_000_000, **kwargs):
        requests.append((target, limit))
        if target == url:
            return b'<img src="/small.png"><img src="/portrait.png">', "text/html", target
        return (accepted if target.endswith("portrait.png") else rejected), "image/png", target

    _patch_manual_script_env(monkeypatch)
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", fetch)
    monkeypatch.setattr(backend.config, "_public_profile", lambda _: {"configured": False})
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda _: None)
    backend.collection.manual._source_task(batch_id, source_id)

    assert (url, 3_000_000) in requests
    assert (url + "small.png", 14 * 1024 * 1024) in requests
    assert (url + "portrait.png", 14 * 1024 * 1024) in requests
    details = client.get(f"/api/batches/{batch_id}/sources").json()
    assert details["sources"][0]["collected_count"] == 1
    assert any("低于 1100×600 分辨率跳过 1 张" in event["detail"] for event in details["events"])
    with backend.db.connect() as db:
        records = db.execute("SELECT file,stored_file,quality FROM records WHERE batch_id=?", (batch_id,)).fetchall()
    assert len(records) == 1 and records[0]["file"] == "portrait.png" and records[0]["quality"] == "review"
    assert (backend.db.IMAGE_DIR / records[0]["stored_file"]).read_bytes() == accepted


def test_dispatch_enqueues_each_selected_source_once_in_planned_order(monkeypatch):
    batch_id = _prepare_collect_source("dispatch-a")
    _prepare_collect_source("dispatch-b")
    with backend.db.connect() as db:
        db.execute("INSERT INTO batch_sources(id,batch_id,source_id,updated_at) VALUES(?,?,?,?)",
                   ("bs-dispatch-b-in-batch-a", batch_id, "dispatch-b", backend.db.now()))

    planned = []

    def plan(prompt, model, *, schema):
        assert schema is backend.infrastructure.agent.DISPATCH_SCHEMA
        assert "dispatch-a" in prompt and "dispatch-b" in prompt
        return {"summary": "planned", "source_order": ["dispatch-b", "dispatch-b"]}

    monkeypatch.setattr(backend.infrastructure.agent, "_run_codex", plan)
    monkeypatch.setattr(backend.collection.manual, "_source_task", lambda *args: planned.append(args))
    backend.batches.service._dispatch_batch(batch_id)

    assert planned == [(batch_id, "dispatch-b"), (batch_id, "dispatch-a")]
    events = client.get(f"/api/batches/{batch_id}/sources").json()["events"]
    assert [(event["stage"], event["status"]) for event in events] == [
        ("dispatch", "succeeded"), ("dispatch", "running"),
    ]
    assert all(event["source_name"] is None for event in events)


@pytest.mark.parametrize("initial_bytes", [250 * 1024 * 1024 - 1, 250 * 1024 * 1024])
def test_source_retry_collects_beyond_old_image_limits(monkeypatch, collector_vision, initial_bytes):
    source_id = f"uncapped-source-{initial_bytes}"
    url = f"https://uncapped-{initial_bytes}.example/"
    batch_id = _prepare_collect_source(source_id, url=url)
    count = 75
    page = "".join(f'<img src="/shot-{i}-full.png">' for i in range(count)).encode()
    downloaded = []

    def fetch(target, hosts, limit=3_000_000, **kwargs):
        if target == url:
            return page, "text/html", target
        downloaded.append((target, limit))
        return target.encode(), "image/png", target

    _patch_manual_script_env(monkeypatch)
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", fetch)
    monkeypatch.setattr(backend.records.service, "image_quality", lambda blob, **kwargs: (blob.decode(), "pass", ""))
    monkeypatch.setattr(backend.config, "_public_profile", lambda _: {"configured": False})
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda _: None)

    class RunNow:
        def __init__(self, *, target, args, daemon):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    with backend.db.connect() as db:
        db.execute("UPDATE batch_sources SET status='failed',collected_bytes=? WHERE batch_id=?", (initial_bytes, batch_id))
    with patch.object(backend.workers.threading, "Thread", RunNow):
        response = client.post(f"/api/batches/{batch_id}/sources/{source_id}/retry")
    assert response.status_code == 200, response.text
    task = client.get(f"/api/batches/{batch_id}/sources").json()["sources"][0]
    assert task["status"] == "succeeded" and task["collected_count"] == count
    assert "新增 75 张" in task["error"] and task["low_yield"] is False
    assert set(downloaded) == {(f"{url}shot-{i}-full.png", 20 * 1024 * 1024) for i in range(count)}
    assert task["collected_bytes"] == initial_bytes + sum(len(f"{url}shot-{i}-full.png".encode()) for i in range(count))


def test_open_policy_attempts_authorization_flagged_source(collector_vision, monkeypatch):
    source_id = "open-policy-source"
    batch_id = _prepare_collect_source(source_id)
    _collector_config(policy="open")
    _patch_manual_script_env(monkeypatch)
    with patch.object(backend.infrastructure.fetch, "_bounded_fetch", side_effect=_fake_fetch(_png_bytes())), \
         patch.object(backend.collection.manual.time, "sleep", lambda *_: None):
        backend.collection.manual._source_task(batch_id, source_id)
    with backend.db.connect() as db:
        task = db.execute("SELECT status,error FROM batch_sources WHERE batch_id=? AND source_id=?", (batch_id, source_id)).fetchone()
        events = [row["detail"] for row in db.execute("SELECT detail FROM batch_events WHERE batch_id=? AND source_id=?", (batch_id, source_id))]
        records = db.execute("SELECT COUNT(*) FROM records WHERE batch_id=?", (batch_id,)).fetchone()[0]
    assert task["status"] == "succeeded", task["error"]
    assert any("获取方式提示" in detail for detail in events)
    assert not any("待人工接入" in detail for detail in events)
    assert records >= 1


def test_manual_collection_skips_tls_verification_only_for_entry_check(isolated_collector_db, collector_vision, monkeypatch):
    source_id = "manual-entry-tls"
    url = "https://open.example/"
    batch_id = _prepare_collect_source(source_id, url=url, acquisition="")
    serve = _fake_fetch(_png_bytes())
    requests = []

    def fetch(target, *args, verify_tls=True, **kwargs):
        requests.append((target, verify_tls))
        return serve(target, *args, **kwargs)

    _patch_manual_script_env(monkeypatch)
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", fetch)
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda *_: None)
    backend.collection.manual._source_task(batch_id, source_id)
    task = client.get(f"/api/batches/{batch_id}/sources").json()["sources"][0]
    assert task["status"] == "succeeded", task["error"]
    assert requests[0] == (url, False)
    assert len(requests) > 1 and all(verify for _, verify in requests[1:])


def test_strict_policy_keeps_authorization_gate():
    source_id = "strict-policy-source"
    batch_id = _prepare_collect_source(source_id)
    _collector_config(policy="strict")
    try:
        with patch.object(backend.infrastructure.agent, "_run_codex", return_value={"summary": "x", "adapter": {"kind": "html_images", "entry_url": "https://strict.example", "notes": ""}}):
            backend.collection.manual._source_task(batch_id, source_id)
        with backend.db.connect() as db:
            task = db.execute("SELECT status,error FROM batch_sources WHERE batch_id=? AND source_id=?", (batch_id, source_id)).fetchone()
        assert task["status"] == "failed"
        assert "待人工接入" in task["error"]
    finally:
        _collector_config(policy="open")


def test_manual_adapter_reports_hard_gate_not_authorization(monkeypatch, collector_vision):
    source_id = "manual-gate-source"
    batch_id = _prepare_collect_source(source_id, url="https://manual.example", acquisition="登录")
    _collector_config(policy="open")

    def empty_page(url, hosts, limit=3_000_000, **kwargs):
        return "<html><body>请登录后查看</body></html>".encode(), "text/html", url

    def gate_author(*_args, **_kwargs):
        return (
            {"status": "manual", "strategy_summary": "", "script_code": "", "media_hosts": [], "notes": "需要交互登录，未提供会话凭据"},
            {"probe_calls": 1, "test_calls": 0},
        )

    _patch_manual_script_env(monkeypatch, author_fn=gate_author)
    with patch.object(backend.infrastructure.fetch, "_bounded_fetch", empty_page):
        backend.collection.manual._source_task(batch_id, source_id)
    with backend.db.connect() as db:
        task = db.execute("SELECT status,error FROM batch_sources WHERE batch_id=? AND source_id=?", (batch_id, source_id)).fetchone()
    assert task["status"] == "failed"
    assert "需人工或凭据接入" in task["error"]
    assert "授权" not in task["error"]


def test_json_list_adapter_extracts_images():
    document = {"data": {"items": [{"image": "/img/a.png"}, {"image": "/img/b.jpg"}, {"image": "/img/c.gif"}],
                         "next": "/api/list?page=2"}}
    adapter = {"items_path": "data.items", "image_field": "image", "next_path": "data.next"}
    pages = {"/api/list?page=2": {"data": {"items": [{"image": "/img/d.png"}], "next": "/api/list?page=3"}}}
    fetched = []

    def fetch_json(url):
        fetched.append(url)
        key = urlparse(url).path + ("?" + urlparse(url).query if urlparse(url).query else "")
        return pages.get(key, {"data": {"items": [], "next": None}})

    found = backend.collection.page._collect_json_images(document, "https://json.example/start", adapter, fetch_json,
                                        {"json.example"}, set())
    assert found == ["https://json.example/img/a.png", "https://json.example/img/b.jpg", "https://json.example/img/d.png"]
    assert fetched == ["https://json.example/api/list?page=2", "https://json.example/api/list?page=3"]


def test_image_parsers_do_not_truncate_candidates():
    base = "https://images.example/"
    hosts = {"images.example"}
    paths = [f"/photo-{i}.png" for i in range(405)]
    expected = [base.rstrip("/") + path for path in paths]
    page = "".join(f'<img src="{path}">' for path in paths).encode()
    sitemap = ("<urlset>" + "".join(f"<url><loc>{path}</loc></url>" for path in paths) + "</urlset>").encode()
    assert backend.collection.page._collect_html_images(page, base, hosts) == expected
    assert backend.collection.page._collect_sitemap(sitemap, base, hosts) == expected
    assert backend.collection.page._collect_json_images(paths, base, {}, None, hosts, set()) == expected


def test_sitemap_candidates_filtered_by_extension():
    sitemap = b"""<?xml version="1.0" encoding="UTF-8"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">
      <url><loc>https://map.example/a.png</loc><image:image><image:loc>https://map.example/b.jpg</image:loc></image:image></url>
      <url><loc>https://map.example/page.html</loc></url>
      <url><loc>https://other.example/c.png</loc></url>
    </urlset>"""
    found = backend.collection.page._collect_sitemap(sitemap, "https://map.example/", {"map.example"}, set())
    assert found == ["https://map.example/a.png", "https://map.example/b.jpg"]


def test_subdomain_allowed_unrelated_host_rejected():
    assert backend.infrastructure.fetch._host_allowed("https://cdn.example.org/a.png", {"example.org"}) is True
    assert backend.infrastructure.fetch._host_allowed("https://static.www.example.org/a.png", {"www.example.org"}) is True
    assert backend.infrastructure.fetch._host_allowed("https://evil.example/a.png", {"example.org"}) is False
    assert backend.infrastructure.fetch._host_allowed("https://example.org/a.png", {"example.org"}) is True
    assert backend.infrastructure.fetch._host_allowed("https://weird.example/a.png", {"example.org"}, {"weird.example"}) is True


def test_private_host_blocked_unless_enabled():
    import pytest
    _collector_config(policy="open", allow_private_hosts=False)
    with pytest.raises(ValueError, match="非公网"):
        backend.infrastructure.fetch._safe_public_host("http://127.0.0.1/a.png", {"127.0.0.1"})
    _collector_config(policy="open", allow_private_hosts=True)
    try:
        assert backend.infrastructure.fetch._safe_public_host("http://127.0.0.1/a.png", {"127.0.0.1"}) == "127.0.0.1"
    finally:
        _collector_config(policy="open", allow_private_hosts=False)


def test_html_selection_keeps_originals_and_drops_header_chrome():
    page = """
    <img src="/static/logo.png">
    <img alt="切片" src="/lib/thumbs/thumbs_slide.jpg">
    <img src="/p/file-cu_e250.png">
    <img src="/photos/cell-150x150.jpg">
    <img src="/p/small.jpg" srcset="/p/small.jpg 400w, /p/large.jpg 1600w">
    <img src="/density.png" srcset="/density.png 1x, /density@2.png 2x">
    <a href="/direct.png">原图</a>
    """.encode()
    found = backend.collection.page._collect_html_images(page, "https://atlas.example/view", {"atlas.example"}, set())
    assert found == [
        "https://atlas.example/lib/slide.jpg",
        "https://atlas.example/p/file.png",
        "https://atlas.example/photos/cell.jpg",
        "https://atlas.example/p/large.jpg",
        "https://atlas.example/density@2.png",
        "https://atlas.example/direct.png",
    ]
    only_logo = backend.collection.page._collect_html_images(b'<img src="/logo.png">', "https://atlas.example/", {"atlas.example"}, set())
    assert only_logo == ["https://atlas.example/logo.png"]


def test_html_collector_uses_links_and_srcset_fallback():
    page = b"""<html><head><meta property="og:image" content="/cover.png"></head>
    <body><a href="/direct.jpg">direct</a><a href="/doc.pdf">pdf</a></body></html>"""
    found = backend.collection.page._collect_html_images(page, "https://html.example/page", {"html.example"}, set())
    assert "https://html.example/cover.png" in found
    assert "https://html.example/direct.jpg" in found
    assert all(not item.endswith(".pdf") for item in found)


def test_export_includes_approved_records_without_license(collector_vision, monkeypatch):
    source_id = "export-gate-source"
    batch_id = _prepare_collect_source(source_id, url="https://gate.example", acquisition="采购")
    _collector_config(policy="open")
    _patch_manual_script_env(monkeypatch)
    with patch.object(backend.infrastructure.fetch, "_bounded_fetch", side_effect=_fake_fetch(_png_bytes())), \
         patch.object(backend.collection.manual.time, "sleep", lambda *_: None):
        backend.collection.manual._source_task(batch_id, source_id)
    pending = client.get(f"/api/export/{batch_id}")
    assert pending.status_code == 409
    assert "已通过审核" in pending.json()["detail"]
    record_id = client.get("/api/records", params={"batch_id": batch_id}).json()["items"][0]["id"]
    approved = client.post(f"/api/records/{record_id}/review", json={"status": "approved", "source_url": "https://gate.example/photo.png"})
    assert approved.status_code == 200, approved.text
    assert not approved.json()["license"] and not approved.json()["attribution"] and not approved.json()["license_verified"]
    exported = client.get(f"/api/export/{batch_id}")
    assert exported.status_code == 200, exported.text


def test_source_patch_and_credentials_endpoint():
    source_id = "patch-source"
    with backend.db.connect() as db:
        db.execute("INSERT INTO sources(id,category,name,url,created_at,updated_at) VALUES(?,?,?,?,?,?) ON CONFLICT (id) DO UPDATE SET category=excluded.category,name=excluded.name,url=excluded.url,created_at=excluded.created_at,updated_at=excluded.updated_at",
                   (source_id, "test", source_id, "https://patch.example", backend.db.now(), backend.db.now()))
        db.commit()
    patched = client.patch(f"/api/sources/{source_id}", json={"extra_hosts": "cdn.patch.example,img.patch.example", "access_policy": "credentials"})
    assert patched.status_code == 200, patched.text
    with backend.db.connect() as db:
        row = db.execute("SELECT extra_hosts,access_policy FROM sources WHERE id=?", (source_id,)).fetchone()
    assert row["extra_hosts"] == "cdn.patch.example,img.patch.example"
    assert row["access_policy"] == "credentials"
    saved = client.post(f"/api/sources/{source_id}/credentials", json={"headers": {"X-Test": "1"}, "cookies": "sid=abc"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["configured"] is True
    assert backend.config._source_credentials(source_id) == {"headers": {"X-Test": "1"}, "cookies": "sid=abc"}
    cleared = client.post(f"/api/sources/{source_id}/credentials", json={"clear": True})
    assert cleared.json()["configured"] is False


@pytest.mark.parametrize("weak_output", [
    {"knowledge_point": "坐标平面的原点", "description": "图中坐标轴交于原点。"},
    {**VISION_ANNOTATION, "image_evidence": "图中有坐标轴。"},
    {**VISION_ANNOTATION, "explanation": "图像很直观，这体现了重要的数学知识。" * 20},
    {**VISION_ANNOTATION, "supported": False},
    {**VISION_ANNOTATION, "knowledge_point": "统计图"},
])
def test_shallow_or_unsupported_generation_is_never_applied(isolated_collector_db, vision_provider, weak_output):
    _collected_vision_record()

    def respond(_request, timeout=None, **_kwargs):
        respond.n += 1
        return _vision_response(VISION_RELATED if respond.n == 1 else weak_output)

    respond.n = 0
    with patch.object(backend.infrastructure.provider, "urlopen", side_effect=respond) as model:
        result = client.post("/api/records/vision-image/generate").json()
    assert model.call_count == (2 if weak_output.get("supported") is False else 3)
    assert result["vision_state"] == "generation_failed" and not result["applied"] and result["suggestion"] is None
    assert client.get("/api/records/vision-image").json()["knowledge_point"] == "待生成"


def test_short_explanation_is_rewritten_until_it_reaches_150_characters(isolated_collector_db, monkeypatch):
    seen = []
    short = {**VISION_ANNOTATION, "explanation": "红色椭圆结构是细胞核，蓝绿色纤维是细胞骨架。"}

    def capture(_url, _key, _action, body, *, timeout):
        seen.append(body["input"][0]["content"][0]["text"])
        output = short if len(seen) == 1 else VISION_ANNOTATION
        return _responses_result(output)

    monkeypatch.setattr(backend.vision.service, "model_settings", lambda: ("https://vision.example/v1", "k", "m"))
    monkeypatch.setattr(backend.infrastructure.provider, "_provider_request", capture)
    result = backend.vision.service._vision_call(
        {"stored_file": "", "subject": "数学", "image_type": "统计图", "target_context": "{}"},
        "generation", backend.vision.service.model_settings(), {}, image_bytes=_png_bytes())
    han = sum("\u4e00" <= char <= "\u9fff" for char in short["explanation"])
    assert len(seen) == 2 and short["explanation"] in seen[1] and f"实测 explanation 有 {han} 个汉字" in seen[1]
    assert sum("\u4e00" <= char <= "\u9fff" for char in result["description"]) >= 150


def test_explicit_recheck_only_updates_eligible_old_collection_records(isolated_collector_db, vision_provider):
    source = "old-test-source"
    batch_id = _prepare_collect_source(source)
    for record_id in ["legacy-bad", "legacy-edited", "legacy-good", "legacy-reviewed", "new-standard", "import-marked"]:
        _collected_vision_record(record_id, batch_id=batch_id, queued=False)
    _prepare_collect_source("demo-source")
    demo_id = "demo-batch-test"
    _collected_vision_record("demo-record", batch_id=demo_id, queued=False)
    with backend.db.connect() as db:
        db.execute("UPDATE batch_sources SET status='succeeded' WHERE source_id IN (?, 'demo-source')", (source,))
        db.execute("UPDATE batch_sources SET batch_id=? WHERE source_id='demo-source'", (demo_id,))
        db.execute("UPDATE batches SET status='completed' WHERE id=?", (batch_id,))
        db.execute("UPDATE records SET knowledge_point='旧模型产出',description='旧的简单描述' WHERE id LIKE 'legacy-%'")
        backend.records.service.log_event(db, "legacy-edited", "edited")
        backend.records.service.log_event(db, "legacy-reviewed", "reviewed")
        backend.records.service.log_event(db, "import-marked", "imported")
        db.execute("INSERT INTO record_vision(record_id,automatic,standard_version) VALUES('new-standard',1,?)", (backend.constants.VISION_STANDARD,))
    with patch.object(backend.infrastructure.provider, "urlopen") as model:
        backend.db.init_db()
        assert client.get(f"/api/batches/{batch_id}/sources").json()["vision"]["legacy_recheck_count"] == 2
        assert client.post(f"/api/batches/{demo_id}/vision/recheck").status_code == 409
        model.assert_not_called()

    image = backend.db.IMAGE_DIR / "legacy-bad.png"
    original = image.read_bytes()
    outputs = [{**VISION_RELATED, "relevance": "unrelated"}, VISION_RELATED, VISION_ANNOTATION, VISION_AUDIT_PASS]
    with patch.object(backend.infrastructure.provider, "urlopen", side_effect=[_vision_response(output) for output in outputs]) as model, \
         patch.object(backend.workers.threading, "Thread", RunVisionNow):
        result = client.post(f"/api/batches/{batch_id}/vision/recheck")
    assert result.status_code == 202 and result.json()["total"] == 2 and model.call_count == 4
    details = client.get(f"/api/batches/{batch_id}/sources").json()["vision"]
    assert details["job"]["kind"] == "recheck" and details["job"]["processed"] == 2 and not details["can_recheck"]
    assert client.get("/api/records/legacy-bad").json()["vision_state"] == "unrelated" and image.read_bytes() == original
    updated = client.get("/api/records/legacy-good").json()
    assert updated["status"] == "pending" and updated["knowledge_point"] == VISION_ANNOTATION["knowledge_point"]
    assert updated["audit_status"] == "passed"
    assert updated["description"].startswith("图像依据：") and "知识解析：" in updated["description"]
    assert client.get("/api/records/legacy-edited").json()["knowledge_point"] == "旧模型产出"
    assert client.get("/api/records/legacy-reviewed").json()["knowledge_point"] == "旧模型产出"


def test_resume_manual_batch_requeues_only_cancelled_sources(isolated_collector_db, monkeypatch):
    now = backend.db.now()
    batch_id = "manual-cancelled"
    with backend.db.connect() as db:
        db.execute("INSERT INTO batches(id,name,created_at,source_name,status) VALUES(?,?,?,?,?)",
                   (batch_id, "手选", now, "来源", "cancelled"))
        db.execute("INSERT INTO batches(id,name,created_at,source_name,status) VALUES(?,?,?,?,?)",
                   ("imported-batch", "导入", now, "", "cancelled"))
        for source_id, status in (("keep-failed", "failed"), ("redo", "cancelled"), ("done", "succeeded")):
            db.execute("INSERT INTO sources(id,name,url,created_at,updated_at) VALUES(?,?,?,?,?)",
                       (source_id, source_id, f"https://manual.example/{source_id}", now, now))
            db.execute("INSERT INTO batch_sources(id,batch_id,source_id,status,updated_at) VALUES(?,?,?,?,?)",
                       (f"bs-{source_id}", batch_id, source_id, status, now))
    assert client.post("/api/batches/missing/resume").status_code == 404
    assert client.post("/api/batches/imported-batch/resume").status_code == 409
    started = []

    class NoStart:
        def __init__(self, *, target, args, daemon):
            started.append(args)

        def start(self):
            pass

    with patch.object(backend.workers.threading, "Thread", NoStart):
        response = client.post(f"/api/batches/{batch_id}/resume")
    assert response.status_code == 200, response.text
    from app.jobs.repository import get
    assert len(started) == 1
    assert get(started[0][0])["batch_id"] == batch_id
    assert get(started[0][0])["kind"] == "manual_dispatch"
    with backend.db.connect() as db:
        statuses = dict(db.execute("SELECT source_id,status FROM batch_sources WHERE batch_id=?", (batch_id,)))
    assert statuses == {"keep-failed": "failed", "redo": "queued", "done": "succeeded"}
    seen = []

    def plan(prompt, _model, *, schema):
        page = [item["source_id"] for item in json.loads(prompt.split("\n")[-1])]
        assert page == ["redo"]
        return {"source_order": page, "summary": "只恢复被取消的来源"}

    def finish(batch, source):
        seen.append(source)
        with backend.db.connect() as db:
            db.execute("UPDATE batch_sources SET status='succeeded' WHERE batch_id=? AND source_id=?", (batch, source))

    monkeypatch.setattr(backend.config, "_profile", lambda _kind: {"main_agent_model": "planner"})
    monkeypatch.setattr(backend.infrastructure.agent, "_run_codex", plan)
    monkeypatch.setattr(backend.collection.manual, "_source_task", finish)
    backend.batches.service._dispatch_batch(batch_id)
    assert seen == ["redo"]
    assert client.post(f"/api/batches/{batch_id}/resume").status_code == 409


def test_resume_can_clear_failed_sources_and_retry_them(isolated_collector_db):
    now = backend.db.now()
    batch_id = "manual-retry-failed"
    with backend.db.connect() as db:
        db.execute("INSERT INTO batches(id,name,created_at,source_name,status) VALUES(?,?,?,?,?)",
                   (batch_id, "手选", now, "来源", "cancelled"))
        for source_id, status in (("keep-failed", "failed"), ("done", "succeeded")):
            db.execute("INSERT INTO sources(id,name,url,created_at,updated_at) VALUES(?,?,?,?,?)",
                       (source_id, source_id, f"https://manual.example/{source_id}", now, now))
            db.execute("""INSERT INTO batch_sources(id,batch_id,source_id,status,error,updated_at)
                VALUES(?,?,?,?,?,?)""", (f"bs-{source_id}", batch_id, source_id, status, "超时" if status == "failed" else "", now))

    class NoStart:
        def __init__(self, *, target, args, daemon):
            pass

        def start(self):
            pass

    with patch.object(backend.workers.threading, "Thread", NoStart):
        refused = client.post(f"/api/batches/{batch_id}/resume", json={"retry_failed": False})
        accepted = client.post(f"/api/batches/{batch_id}/resume", json={"retry_failed": True})
    assert refused.status_code == 409
    assert accepted.status_code == 200 and accepted.json()["retry_failed"] is True
    with backend.db.connect() as db:
        statuses = dict(db.execute("SELECT source_id,status FROM batch_sources WHERE batch_id=?", (batch_id,)))
        error = db.execute("SELECT error FROM batch_sources WHERE source_id='keep-failed'").fetchone()[0]
    assert statuses == {"keep-failed": "queued", "done": "succeeded"} and error == ""


def test_resume_retry_failed_reopens_failed_gallery(isolated_collector_db):
    now = backend.db.now()
    batch_id = "discovery-retry-failed"
    with backend.db.connect() as db:
        db.lock("test")
        db.execute("INSERT INTO batches(id,name,created_at,source_name,status) VALUES(?,?,?,?,?)",
                   (batch_id, "探索", now, "基础医学", "cancelled"))
        db.execute("INSERT INTO gallery_jobs(batch_id,kind,state,search_rounds,search_page) VALUES(?,?,?,?,?)",
                   (batch_id, "discovery", "cancelled", 2, "[]"))
        db.execute("INSERT INTO sources(id,name,url,created_at,updated_at) VALUES(?,?,?,?,?)",
                   ("failed-gallery", "失败图库", "https://failed.example/page", now, now))
        db.execute("""INSERT INTO gallery_sources(source_id,canonical_url,state,detail,validation_json)
            VALUES(?,?,?,?,?)""", ("failed-gallery", "https://failed.example/page", "failed", "样本不足", "[{\"status\":\"failed\"}]"))
        db.execute("""INSERT INTO gallery_candidates(batch_id,url,origin_url,source_id,state,detail)
            VALUES(?,?,?,?,?,?)""", (batch_id, "https://failed.example/page", "https://failed.example/page",
                                      "failed-gallery", "failed", "样本不足"))
        db.execute("INSERT INTO batch_sources(id,batch_id,source_id,status,error,updated_at) VALUES(?,?,?,?,?,?)",
                   ("bs-failed-gallery", batch_id, "failed-gallery", "failed", "样本不足", now))
        assert backend.collection.runs.resume_cancelled_batch(db, batch_id, retry_failed=True) == "gallery"
        assert db.execute("SELECT state FROM gallery_jobs WHERE batch_id=?", (batch_id,)).fetchone()[0] == "queued"
        assert db.execute("SELECT search_rounds FROM gallery_jobs WHERE batch_id=?", (batch_id,)).fetchone()[0] == 2
        assert tuple(db.execute("SELECT status,error FROM batch_sources WHERE source_id='failed-gallery'").fetchone()) == ("queued", "")
        assert db.execute("SELECT state,detail FROM gallery_candidates WHERE source_id='failed-gallery'").fetchone()[0] == "testing"
        gallery = db.execute("SELECT state,detail,validation_json FROM gallery_sources WHERE source_id='failed-gallery'").fetchone()
        assert (gallery["state"], gallery["detail"], gallery["validation_json"]) == ("testing", "", "[]")
        db.rollback()


def test_provider_request_assembles_event_stream(monkeypatch):
    stream = "\n".join([
        'data: {"choices":[{"delta":{"content":"{\\"ok\\":"}}]}',
        'data: {"choices":[{"delta":{"content":"true}"}}],"usage":{"prompt_tokens":3,"completion_tokens":1}}',
        "data: [DONE]",
    ])

    class Response:
        headers = {"content-type": "text/event-stream"}

        def read(self, _limit):
            return stream.encode()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(backend.infrastructure.provider, "_open_provider", lambda _request, timeout: Response())
    result = backend.infrastructure.provider._provider_request("https://example.invalid/v1/chat/completions", "key", "视觉识别", {"model": "m"})
    assert json.loads(result["choices"][0]["message"]["content"]) == {"ok": True}
    assert result["usage"]["prompt_tokens"] == 3

    class Empty:
        headers = {"content-type": "text/event-stream"}

        def read(self, _limit):
            return b"data: [DONE]\n"

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(backend.infrastructure.provider, "_open_provider", lambda _request, timeout: Empty())
    with pytest.raises(HTTPException) as failure:
        backend.infrastructure.provider._provider_request("https://example.invalid/v1/chat/completions", "key", "视觉识别", {"model": "m"})
    assert "事件流没有可用内容" in failure.value.detail
    assert "Base URL" not in failure.value.detail


def test_stop_recognition_keeps_the_remaining_records(isolated_collector_db, vision_provider):
    _collected_vision_record("stop-first")
    _collected_vision_record("stop-second")
    started = []

    class DeferredThread(RunVisionNow):
        def start(self):
            started.append(self)

    with patch.object(backend.workers.threading, "Thread", DeferredThread):
        review = client.post("/api/records/vision/jobs", json={"record_ids": ["stop-first", "stop-second"]})
        assert review.status_code == 202
        assert client.post("/api/records/vision/job/cancel").json()["status"] == "cancelled"
        batch = client.post("/api/batches/vision-batch/vision/retry")
        assert batch.status_code == 202
        assert client.post("/api/batches/vision-batch/vision/cancel").json()["status"] == "cancelled"
    assert client.post("/api/records/vision/job/cancel").status_code == 409
    with patch.object(backend.infrastructure.provider, "urlopen") as provider:
        for thread in list(started):
            RunVisionNow.start(thread)
    provider.assert_not_called()
    assert client.get("/api/records/vision/job").json()["job"]["status"] == "cancelled"
    assert client.get("/api/batches/vision-batch/sources").json()["vision"]["job"]["status"] == "cancelled"
    assert client.get("/api/records/stop-first").json()["vision_state"] == "recognition_pending"


def test_vision_request_uses_gateway_stream(isolated_collector_db, monkeypatch):
    seen = {}

    def capture(_url, _key, _action, body, *, timeout):
        seen["url"] = _url
        seen["body"] = body
        return _responses_result(VISION_RELATED)

    monkeypatch.setattr(backend.vision.service, "model_settings", lambda: ("https://vision.example/v1", "k", "m"))
    monkeypatch.setattr(backend.infrastructure.provider, "_provider_request", capture)
    result = backend.vision.service._screen_image(_png_bytes(), {"subject": "数学"}, backend.vision.service.model_settings(), stage="recognition_sample")
    assert seen["url"].endswith("/responses")
    assert seen["body"]["stream"] is True and seen["body"]["max_output_tokens"] == 16384
    assert seen["body"]["reasoning"] == {"effort": "high"} and "messages" not in seen["body"]
    prompt = seen["body"]["input"][0]["content"][0]["text"]
    assert "一个明确的主知识点" in prompt
    assert "同一大类" in prompt and "临床照片" in prompt and "乐谱" in prompt
    assert result["relevance"] == "related"


def test_generation_prompt_asks_for_one_grounded_knowledge_point(isolated_collector_db, monkeypatch):
    seen = {}

    def capture(_url, _key, _action, body, *, timeout):
        seen["body"] = body
        return _responses_result(VISION_ANNOTATION)

    monkeypatch.setattr(backend.vision.service, "model_settings", lambda: ("https://vision.example/v1", "k", "m"))
    monkeypatch.setattr(backend.infrastructure.provider, "_provider_request", capture)
    result = backend.vision.service._vision_call(
        {"stored_file": "", "subject": "数学", "image_type": "统计图", "target_context": "{}"},
        "generation", backend.vision.service.model_settings(), {}, image_bytes=_png_bytes())
    prompt = seen["body"]["input"][0]["content"][0]["text"]
    assert "一个明确的主知识点" in prompt
    assert "结构、符号、数值、单位、标记或位置关系" in prompt
    assert "不要写与画面无关的通用教学话术" in prompt
    assert "过度推理" in prompt
    assert "supported=false" in prompt
    assert "不少于 150 个汉字" in prompt
    assert result["knowledge_point"] == VISION_ANNOTATION["knowledge_point"]


def test_collection_stops_after_five_unrelated_and_keeps_an_accepted_image(isolated_collector_db, collector_vision, monkeypatch):
    source_id = "streak-source"
    url = "https://streak.example/page"
    batch_id = _prepare_collect_source(source_id, url=url)
    names = ["u1", "u2", "u3", "u4", "kept", "u6", "broken", "tiny", "u7", "u8", "u9", "u10", "extra"]
    page = "".join(f'<img src="/{name}.png">' for name in names).encode()
    downloaded = []
    unrelated = {"relevance": "unrelated", "reason": "与学科无关的装饰图", "subject": "", "image_type": ""}

    def fetch(target, hosts, limit=3_000_000, **kwargs):
        if target == url:
            return page, "text/html", target
        downloaded.append(target)
        if target.endswith("/broken.png"):
            raise ValueError("连接中断")
        if target.endswith("/tiny.png"):
            return b"tiny", "image/png", target
        return _png_bytes(), "image/png", target

    def quality(blob, **kwargs):
        if blob == b"tiny":
            return "hash-tiny", "below_resolution", "短边不足"
        quality.n += 1
        return f"hash-{quality.n}", "pass", ""

    quality.n = 0

    calls = {"n": 0}

    def screen(_blob, _context, _settings, *, stage):
        calls["n"] += 1
        return VISION_RELATED if calls["n"] == 5 else unrelated

    _patch_manual_script_env(monkeypatch)
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", fetch)
    monkeypatch.setattr(backend.records.service, "image_quality", quality)
    monkeypatch.setattr(backend.vision.service, "_screen_image", screen)
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda *_: None)
    backend.collection.manual._source_task(batch_id, source_id)
    task = client.get(f"/api/batches/{batch_id}/sources").json()["sources"][0]
    assert task["status"] == "succeeded", task["error"]
    assert task["collected_count"] == 1 and task["low_yield"] is True
    assert "新增 1 张" in task["error"] and "相关性未通过" in task["error"]
    assert any(item.endswith("/extra.png") for item in downloaded)
    events = client.get(f"/api/batches/{batch_id}/sources").json()["events"]
    assert not any("连续 5 张" in event["detail"] for event in events)


def test_low_yield_source_can_be_revalidated(isolated_collector_db, collector_vision, monkeypatch):
    source_id = "low-yield-source"
    url = "https://low-yield.example/page"
    batch_id = _prepare_collect_source(source_id, url=url, acquisition="")
    page = b'<img src="/kept.png">'

    def fetch(target, hosts, limit=3_000_000, **kwargs):
        if target == url:
            return page, "text/html", target
        return _png_bytes(), "image/png", target

    _patch_manual_script_env(monkeypatch)
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", fetch)
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda *_: None)
    backend.collection.manual._source_task(batch_id, source_id)
    task = client.get(f"/api/batches/{batch_id}/sources").json()["sources"][0]
    assert task["low_yield"] is True and "新增 1 张" in task["error"]
    monkeypatch.setenv("AGENT_API_KEY", "agent-test-key")
    monkeypatch.setenv("AGENT_MAIN_MODEL", "main-test")
    monkeypatch.setenv("AGENT_SUB_MODEL", "sub-test")
    monkeypatch.setattr(backend.collection.search.shutil, "which", lambda _name: "codex")
    with backend.db.connect() as db:
        db.execute("UPDATE sources SET disciplines=? WHERE id=?", ("数学", source_id))
    queued = client.post(f"/api/sources/{source_id}/run", json={"revalidate": True})
    assert queued.status_code == 202, queued.text
    with backend.db.connect() as db:
        state = db.execute("SELECT state FROM gallery_sources WHERE source_id=?", (source_id,)).fetchone()[0]
        kind = db.execute("SELECT kind FROM gallery_jobs WHERE batch_id=?", (queued.json()["id"],)).fetchone()[0]
    assert state == "testing" and kind == "revalidate"


def test_five_unrelated_images_fail_the_source_when_nothing_is_kept(isolated_collector_db, collector_vision, monkeypatch):
    source_id = "streak-fail"
    url = "https://streak-fail.example/page"
    batch_id = _prepare_collect_source(source_id, url=url)
    page = "".join(f'<img src="/u{i}.png">' for i in range(6)).encode()

    def fetch(target, hosts, limit=3_000_000, **kwargs):
        if target == url:
            return page, "text/html", target
        return _png_bytes(), "image/png", target

    _patch_manual_script_env(monkeypatch)
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", fetch)
    monkeypatch.setattr(backend.records.service, "image_quality", lambda blob, **kwargs: (f"hash-{blob[:16]!r}", "pass", ""))
    monkeypatch.setattr(backend.vision.service, "_screen_image", lambda *_args, **_kwargs: {"relevance": "unrelated", "reason": "无关", "subject": "", "image_type": ""})
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda *_: None)
    backend.collection.manual._source_task(batch_id, source_id)
    task = client.get(f"/api/batches/{batch_id}/sources").json()["sources"][0]
    assert task["status"] == "failed"
    assert "相关性未通过 5 张" in task["error"]
    assert "连续 5 张" not in task["error"]


def test_empty_page_keeps_only_image_urls_that_appear_in_the_page(isolated_collector_db, collector_vision, monkeypatch):
    source_id = "empty-page"
    url = "https://empty.example/view"
    batch_id = _prepare_collect_source(source_id, url=url)
    page = b'<html><script>{"full":"https://empty.example/plate.jpg"}</script></html>'
    requested = []

    def fetch(target, hosts, limit=3_000_000, **kwargs):
        requested.append(target)
        if target.endswith(".jpg"):
            return _png_bytes(), "image/jpeg", target
        return page, "text/html", target

    plate_script = """
import re
from app.infrastructure import fetch
def collect(ctx):
    blob, _, _ = fetch._bounded_fetch(ctx["entry_url"], {"empty.example"}, 3_000_000)
    for match in re.findall(r'https://empty\\.example/[^"\\s]+\\.jpg', blob.decode("utf-8", "replace")):
        yield {"event": "item", "image_url": match}
    yield {"event": "done", "next_cursor": "", "exhausted": True}
"""

    def author(*_args, **_kwargs):
        return (
            {"status": "ready", "strategy_summary": "从内嵌 JSON 提取原图", "script_code": plate_script,
             "media_hosts": ["empty.example"], "notes": ""},
            {"probe_calls": 1, "test_calls": 1},
        )

    _patch_manual_script_env(monkeypatch, author_fn=author)
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", fetch)
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda *_: None)
    backend.collection.manual._source_task(batch_id, source_id)
    task = client.get(f"/api/batches/{batch_id}/sources").json()["sources"][0]
    assert task["status"] == "succeeded", task["error"]
    assert task["collected_count"] == 1
    assert "https://empty.example/plate.jpg" in requested

    def nothing(*_args, **_kwargs):
        return (
            {"status": "no_images", "strategy_summary": "", "script_code": "", "media_hosts": [], "notes": "入口页面没有可下载的 JPEG/PNG"},
            {"probe_calls": 2, "test_calls": 0},
        )

    other = _prepare_collect_source("empty-none", url="https://empty.example/none")
    monkeypatch.setattr(backend.infrastructure.agent, "run_authoring_agent", nothing)
    backend.collection.manual._source_task(other, "empty-none")
    failed = client.get(f"/api/batches/{other}/sources").json()["sources"][0]
    assert failed["status"] == "failed"
    assert "入口页面没有可下载的 JPEG/PNG" in failed["error"]


class _ProviderBody:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.headers = {"content-type": "text/event-stream"}

    def read(self, _limit):
        return self.chunks.pop(0) if self.chunks else b""

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_event_stream_reads_content_after_an_empty_chunk_and_from_reasoning(monkeypatch):
    preamble = 'data: {"choices":[],"usage":{"prompt_tokens":2,"completion_tokens":0}}\n'
    content = 'data: {"choices":[{"delta":{"content":"{\\"ok\\": true}"}}]}\n'
    done = "data: [DONE]\n"
    monkeypatch.setattr(backend.infrastructure.provider, "_open_provider", lambda *_args, **_kwargs: _ProviderBody([
        preamble.encode(), content.encode(), done.encode()]))
    result = backend.infrastructure.provider._provider_request("https://example.invalid/v1/chat/completions", "key", "视觉识别", {"model": "m"})
    assert json.loads(result["choices"][0]["message"]["content"]) == {"ok": True}

    reasoning = 'data: {"choices":[{"delta":{"content":"","reasoning_content":"思考 {\\"kept\\": 1} 结束"}}]}\ndata: [DONE]\n'
    monkeypatch.setattr(backend.infrastructure.provider, "_open_provider", lambda *_args, **_kwargs: _ProviderBody([reasoning.encode()]))
    reasoned = backend.infrastructure.provider._provider_request("https://example.invalid/v1/chat/completions", "key", "视觉识别", {"model": "m"})
    assert json.loads(reasoned["choices"][0]["message"]["content"]) == {"kept": 1}


def test_tls_eof_is_retried_and_certificate_errors_are_not():
    eof = URLError(ssl.SSLEOFError("EOF occurred in violation of protocol"))
    assert backend.infrastructure.fetch.is_transient_error(eof)
    assert backend.infrastructure.fetch.is_transient_error(URLError(ConnectionResetError("reset")))
    certificate = URLError(ssl.SSLCertVerificationError("certificate verify failed"))
    assert not backend.infrastructure.fetch.is_transient_error(certificate)
    dropped = backend.infrastructure.provider._provider_connection_error("视觉识别", eof)
    assert dropped.detail == "视觉识别失败：模型连接中断"
    assert "Base URL" not in dropped.detail
    timed_out = backend.infrastructure.provider._provider_connection_error("视觉识别", URLError(TimeoutError()))
    assert "连接模型服务超时" in timed_out.detail


def test_vision_retries_a_dropped_connection_once(isolated_collector_db, monkeypatch):
    calls = {"n": 0}

    def provider(_url, _key, _action, body, *, timeout):
        calls["n"] += 1
        assert timeout == 180 and body["stream"] is True
        if calls["n"] == 1:
            raise HTTPException(502, "视觉识别失败：模型连接中断") from URLError(
                ssl.SSLEOFError("EOF occurred in violation of protocol"))
        return _responses_result(VISION_RELATED)

    monkeypatch.setattr(backend.vision.service, "model_settings", lambda: ("https://vision.example/v1", "k", "m"))
    monkeypatch.setattr(backend.infrastructure.provider, "_provider_request", provider)
    monkeypatch.setattr(backend.vision.service.time, "sleep", lambda *_: None)
    result = backend.vision.service._screen_image(_png_bytes(), {"subject": "数学"}, backend.vision.service.model_settings(), stage="recognition_screen")
    assert calls["n"] == 2 and result["relevance"] == "related"


def test_vision_retries_an_empty_event_stream_once(isolated_collector_db, monkeypatch):
    calls = {"n": 0}

    def provider(_url, _key, _action, body, *, timeout):
        calls["n"] += 1
        assert _url.endswith("/responses") and body["max_output_tokens"] == 16384 and body["stream"] is True
        if calls["n"] == 1:
            raise HTTPException(502, "视觉识别失败：模型返回的事件流没有可用内容")
        return _responses_result(VISION_RELATED)

    monkeypatch.setattr(backend.vision.service, "model_settings", lambda: ("https://vision.example/v1", "k", "m"))
    monkeypatch.setattr(backend.infrastructure.provider, "_provider_request", provider)
    result = backend.vision.service._screen_image(_png_bytes(), {"subject": "数学"}, backend.vision.service.model_settings(), stage="recognition_screen")
    assert calls["n"] == 2 and result["relevance"] == "related"


def test_empty_vision_stream_skips_one_image_without_resetting_the_streak(isolated_collector_db, collector_vision, monkeypatch):
    source_id = "vision-skip"
    url = "https://vision-skip.example/page"
    batch_id = _prepare_collect_source(source_id, url=url)
    names = ["u1", "u2", "u3", "u4", "blank", "kept"]
    page = "".join(f'<img src="/{name}.png">' for name in names).encode()
    downloaded = []
    unrelated = {"relevance": "unrelated", "reason": "与学科无关的装饰图", "subject": "", "image_type": ""}

    def fetch(target, hosts, limit=3_000_000, **kwargs):
        if target == url:
            return page, "text/html", target
        downloaded.append(target)
        return _png_bytes(), "image/png", target

    def screen(_blob, _context, _settings, *, stage):
        if downloaded[-1].endswith("/blank.png"):
            raise HTTPException(502, "视觉识别失败：模型返回的事件流没有可用内容")
        if downloaded[-1].endswith("/kept.png"):
            return VISION_RELATED
        return unrelated

    _patch_manual_script_env(monkeypatch)
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", fetch)
    monkeypatch.setattr(backend.records.service, "image_quality", lambda blob, **kwargs: (f"hash-{downloaded[-1]}", "pass", ""))
    monkeypatch.setattr(backend.vision.service, "_screen_image", screen)
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda *_: None)
    backend.collection.manual._source_task(batch_id, source_id)
    task = client.get(f"/api/batches/{batch_id}/sources").json()["sources"][0]
    assert task["status"] == "succeeded", task["error"]
    assert task["collected_count"] == 1
    assert client.get("/api/records", params={"batch_id": batch_id}).json()["items"][0]["file"] == "kept.png"


def test_dropped_vision_connection_skips_one_image_and_keeps_collecting(isolated_collector_db, collector_vision, monkeypatch):
    source_id = "vision-drop"
    url = "https://vision-drop.example/page"
    batch_id = _prepare_collect_source(source_id, url=url)
    names = ["u1", "u2", "u3", "u4", "dropped", "kept"]
    page = "".join(f'<img src="/{name}.png">' for name in names).encode()
    downloaded = []
    unrelated = {"relevance": "unrelated", "reason": "与学科无关的装饰图", "subject": "", "image_type": ""}

    def fetch(target, hosts, limit=3_000_000, **kwargs):
        if target == url:
            return page, "text/html", target
        downloaded.append(target)
        return _png_bytes(), "image/png", target

    def screen(_blob, _context, _settings, *, stage):
        if downloaded[-1].endswith("/dropped.png"):
            raise HTTPException(502, "视觉识别失败：模型连接中断")
        if downloaded[-1].endswith("/kept.png"):
            return VISION_RELATED
        return unrelated

    _patch_manual_script_env(monkeypatch)
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", fetch)
    monkeypatch.setattr(backend.records.service, "image_quality", lambda blob, **kwargs: (f"hash-{downloaded[-1]}", "pass", ""))
    monkeypatch.setattr(backend.vision.service, "_screen_image", screen)
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda *_: None)
    backend.collection.manual._source_task(batch_id, source_id)
    task = client.get(f"/api/batches/{batch_id}/sources").json()["sources"][0]
    assert task["status"] == "succeeded", task["error"]
    assert task["collected_count"] == 1
    assert "连接中断 1 张" in task["error"]
    assert client.get("/api/records", params={"batch_id": batch_id}).json()["items"][0]["file"] == "kept.png"


def test_every_dropped_vision_connection_fails_without_blaming_the_configuration(isolated_collector_db, collector_vision, monkeypatch):
    source_id = "vision-dropped"
    url = "https://vision-dropped.example/page"
    batch_id = _prepare_collect_source(source_id, url=url)

    def fetch(target, hosts, limit=3_000_000, **kwargs):
        if target == url:
            return b'<img src="/only.png">', "text/html", target
        return _png_bytes(), "image/png", target

    def screen(*_args, **_kwargs):
        raise HTTPException(502, "视觉识别失败：模型连接中断")

    _patch_manual_script_env(monkeypatch)
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", fetch)
    monkeypatch.setattr(backend.records.service, "image_quality", lambda blob, **kwargs: ("hash-dropped", "pass", ""))
    monkeypatch.setattr(backend.vision.service, "_screen_image", screen)
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda *_: None)
    backend.collection.manual._source_task(batch_id, source_id)
    task = client.get(f"/api/batches/{batch_id}/sources").json()["sources"][0]
    assert task["status"] == "failed"
    assert task["error"] == "视觉识别失败：模型连接中断"
    assert "Base URL" not in task["error"]


def test_every_empty_vision_stream_fails_the_source(isolated_collector_db, collector_vision, monkeypatch):
    source_id = "vision-empty"
    url = "https://vision-empty.example/page"
    batch_id = _prepare_collect_source(source_id, url=url)

    def fetch(target, hosts, limit=3_000_000, **kwargs):
        if target == url:
            return b'<img src="/only.png">', "text/html", target
        return _png_bytes(), "image/png", target

    def screen(*_args, **_kwargs):
        raise HTTPException(502, "视觉识别失败：模型返回的事件流没有可用内容")

    _patch_manual_script_env(monkeypatch)
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", fetch)
    monkeypatch.setattr(backend.records.service, "image_quality", lambda blob, **kwargs: ("hash-empty", "pass", ""))
    monkeypatch.setattr(backend.vision.service, "_screen_image", screen)
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda *_: None)
    backend.collection.manual._source_task(batch_id, source_id)
    task = client.get(f"/api/batches/{batch_id}/sources").json()["sources"][0]
    assert task["status"] == "failed"
    assert task["error"] == "视觉识别失败：模型返回的事件流没有可用内容"


def test_fetch_uses_a_system_proxy_without_pinning_and_retries_timeout(monkeypatch):
    seen = []

    class Response:
        def __init__(self, url):
            self.url = url

        def geturl(self):
            return self.url

        class headers:
            @staticmethod
            def get_content_type():
                return "text/html"

        def read(self, _limit):
            return b"ok"

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def opener(_handler, _context, addresses=()):
        seen.append(addresses)

        class Opener:
            def open(self, request, timeout):
                seen.append(("timeout", timeout, request.get_header("User-agent")))
                if len([item for item in seen if item[0:1] == ("timeout",)]) == 1:
                    raise URLError(TimeoutError("timed out"))
                return Response(request.full_url)

        return Opener()

    monkeypatch.setattr(backend.infrastructure.fetch, "getproxies", lambda: {"https": "http://127.0.0.1:7890"})
    monkeypatch.setattr(backend.infrastructure.fetch, "_source_opener", opener)
    monkeypatch.setattr(backend.infrastructure.fetch.socket, "getaddrinfo", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("代理模式下不应解析并钉死地址")))
    payload, mime, final = backend.infrastructure.fetch._bounded_fetch("https://gallery.example/a", {"gallery.example"}, public_only=True)
    assert payload == b"ok" and mime == "text/html" and final == "https://gallery.example/a"
    timeouts = [item for item in seen if isinstance(item, tuple) and item and item[0] == "timeout"]
    assert seen[0] == () and len(timeouts) == 2
    assert timeouts[0][1] == 45 and "Chrome/" in timeouts[0][2]


def test_direct_public_fetch_still_pins_global_addresses(monkeypatch):
    pinned = {}

    class Response:
        def geturl(self):
            return "https://gallery.example/a"

        class headers:
            @staticmethod
            def get_content_type():
                return "text/html"

        def read(self, _limit):
            return b"direct"

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def opener(_handler, _context, addresses=()):
        pinned["addresses"] = addresses

        class Opener:
            def open(self, _request, timeout):
                pinned["timeout"] = timeout
                return Response()

        return Opener()

    monkeypatch.setattr(backend.infrastructure.fetch, "getproxies", lambda: {})
    monkeypatch.setattr(backend.infrastructure.fetch, "_source_opener", opener)
    monkeypatch.setattr(backend.infrastructure.fetch.socket, "getaddrinfo", lambda *_args, **_kwargs: [
        (0, 0, 0, "", ("1.1.1.1", 443)), (0, 0, 0, "", ("2001::1", 443))])
    payload, _, _ = backend.infrastructure.fetch._bounded_fetch("https://gallery.example/a", {"gallery.example"}, public_only=True)
    assert payload == b"direct"
    assert pinned["addresses"] == ("1.1.1.1",) and pinned["timeout"] == 45


def test_agent_follows_gallery_links_when_the_entry_has_no_image(isolated_collector_db, collector_vision, monkeypatch):
    source_id = "linked-gallery"
    url = "https://atlas.example/"
    batch_id = _prepare_collect_source(source_id, url=url)
    pages = {
        url: '<a href="/about">关于我们</a><a href="/resources">教学资源</a>'.encode(),
        "https://atlas.example/resources": '<a href="/about">关于</a><a href="/plates">组织学图版</a>'.encode(),
        "https://atlas.example/plates": '<img src="/plate.jpg" alt="切片">'.encode(),
    }
    requested = []

    def fetch(target, hosts, limit=3_000_000, **kwargs):
        requested.append(target)
        if target.endswith(".jpg"):
            return _png_bytes(), "image/jpeg", target
        return pages[target], "text/html", target

    linked_script = """
from app.collection import page as parsing
from app.infrastructure import fetch
def collect(ctx):
    scope = {"atlas.example"}
    for page_url in ("https://atlas.example/resources", "https://atlas.example/plates"):
        blob, _, final = fetch._bounded_fetch(page_url, scope, 3_000_000)
        links = parsing._Links()
        links.feed(blob.decode("utf-8", "replace"))
        for cand in parsing.select_html_candidates(links, final, hosts=scope):
            yield {"event": "item", "image_url": cand["url"], "page_url": final}
    yield {"event": "done", "next_cursor": "", "exhausted": True}
"""

    _patch_manual_script_env(monkeypatch, script_code=linked_script)
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", fetch)
    monkeypatch.setattr(backend.records.service, "image_quality", lambda blob, **kwargs: ("hash-linked", "pass", ""))
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda *_: None)
    backend.collection.manual._source_task(batch_id, source_id)
    task = client.get(f"/api/batches/{batch_id}/sources").json()["sources"][0]
    assert task["status"] == "succeeded", task["error"]
    assert task["collected_count"] == 1
    assert "https://atlas.example/resources" in requested
    assert "https://atlas.example/plates" in requested
    assert "https://atlas.example/plate.jpg" in requested
    assert "https://atlas.example/about" not in requested
    assert "https://evil.example/secret" not in requested


def test_collection_stops_when_the_batch_reaches_its_image_target(isolated_collector_db, collector_vision, monkeypatch):
    source_id = "image-target"
    url = "https://target.example/page"
    batch_id = _prepare_collect_source(source_id, url=url)
    with backend.db.connect() as db:
        db.execute("UPDATE batches SET target_images=1 WHERE id=?", (batch_id,))
        db.commit()
    requested = []

    def fetch(target, hosts, limit=3_000_000, **kwargs):
        requested.append(target)
        if target == url:
            return b'<img src="/a.png"><img src="/b.png"><img src="/c.png">', "text/html", target
        return _png_bytes(), "image/png", target

    _patch_manual_script_env(monkeypatch)
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", fetch)
    monkeypatch.setattr(backend.records.service, "image_quality", lambda blob, **kwargs: (f"hash-{len(requested)}", "pass", ""))
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda *_: None)
    backend.collection.manual._source_task(batch_id, source_id)
    task = client.get(f"/api/batches/{batch_id}/sources").json()["sources"][0]
    assert task["status"] == "succeeded", task["error"]
    assert task["collected_count"] == 1
    assert [row["file"] for row in client.get("/api/records", params={"batch_id": batch_id}).json()["items"]] == ["a.png"]


def test_later_sources_wait_once_the_image_target_is_reached(isolated_collector_db, monkeypatch):
    now = backend.db.now()
    batch_id = "batch-image-target"
    with backend.db.connect() as db:
        for source_id in ("keep", "skip"):
            db.execute("""INSERT INTO sources(id,category,name,url,acquisition,extra_hosts,access_policy,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                       (source_id, "test", source_id, f"https://{source_id}.example", "", "", "auto", now, now))
        db.execute("INSERT INTO batches(id,name,created_at,source_name,status,target_images) VALUES(?,?,?,?,?,?)",
                   (batch_id, "target", now, "两个来源", "queued", 1))
        db.executemany("INSERT INTO batch_sources(id,batch_id,source_id,updated_at) VALUES(?,?,?,?)",
                       [(f"bs-{source_id}", batch_id, source_id, now) for source_id in ("keep", "skip")])
        db.commit()
    started = []

    def collect(batch_id, source_id):
        started.append(source_id)
        with backend.db.connect() as db:
            db.execute("UPDATE batch_sources SET status='succeeded',collected_count=1,updated_at=? WHERE batch_id=? AND source_id=?",
                       (backend.db.now(), batch_id, source_id))
            db.commit()

    monkeypatch.setattr(backend.collection.manual, "_source_task", collect)
    monkeypatch.setattr(backend.infrastructure.agent, "_run_codex", lambda *_args, **_kwargs: {"source_order": ["keep", "skip"], "summary": "先采第一个"})
    backend.batches.service._dispatch_batch(batch_id)
    assert started == ["keep"]
    sources = {row["source_id"]: row for row in client.get(f"/api/batches/{batch_id}/sources").json()["sources"]}
    assert sources["skip"]["status"] == "skipped"
    assert "已达到批次图片目标" in sources["skip"]["error"]
    assert client.get(f"/api/batches/{batch_id}/sources").json()["collected_images"] == 1


def test_browser_render_collects_images_hidden_from_static_html(isolated_collector_db, collector_vision, monkeypatch):
    source_id = "rendered-source"
    url = "https://rendered.example/atlas"
    batch_id = _prepare_collect_source(source_id, url=url)
    requested = []

    def fetch(target, hosts, limit=3_000_000, **kwargs):
        requested.append(target)
        if target.endswith(".jpg"):
            return _png_bytes(), "image/jpeg", target
        return b"<html><div id='app'></div></html>", "text/html", target

    rendered_script = """
def collect(ctx):
    yield {"event": "item", "image_url": "https://rendered.example/cell.jpg"}
    yield {"event": "done", "next_cursor": "", "exhausted": True}
"""

    _patch_manual_script_env(monkeypatch, script_code=rendered_script)
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", fetch)
    monkeypatch.setattr(backend.records.service, "image_quality", lambda blob, **kwargs: ("hash-rendered", "pass", ""))
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda *_: None)
    backend.collection.manual._source_task(batch_id, source_id)
    task = client.get(f"/api/batches/{batch_id}/sources").json()["sources"][0]
    assert task["status"] == "succeeded", task["error"]
    assert task["collected_count"] == 1
    assert "https://rendered.example/cell.jpg" in requested


def test_render_follows_same_host_pages_only_when_the_entry_has_no_image():
    calls = []

    class Browser:
        def new_page(self, user_agent):
            assert "Chrome/" in user_agent
            return self

        def goto(self, url, wait_until, timeout):
            calls.append(url)
            if url.endswith("/topic"):
                self.payload = {"images": ["https://atlas.example/cell.jpg"], "pages": []}
            else:
                self.payload = {"images": [], "pages": [
                    "https://atlas.example/topic", "https://other.example/skip"]}

        def wait_for_timeout(self, _ms):
            return None

        def evaluate(self, _script):
            return self.payload

        def close(self):
            return None

    images, pages = backend.collection.page._rendered_page_urls(Browser(), "https://atlas.example/", {"atlas.example"})
    assert images == [] and "https://atlas.example/topic" in pages
    followed = backend.collection.page._same_host_pages(pages, "https://atlas.example/", {"atlas.example"})
    assert followed == ["https://atlas.example/topic"]
    extra, _pages = backend.collection.page._rendered_page_urls(Browser(), followed[0], {"atlas.example"})
    assert extra == ["https://atlas.example/cell.jpg"]
    assert calls == ["https://atlas.example/", "https://atlas.example/topic"]


def test_numbered_slice_stack_preserves_every_distinct_image_url():
    urls = [f"https://atlas.example/abdomen/avf{number}{variant}.png"
            for number in range(1432, 1483) for variant in ("a", "b", "c")]
    urls.append("https://atlas.example/plates/cell.jpg")
    assert backend.collection.page.thin_numbered_series([*urls, urls[0]]) == urls


def test_section_fallback_and_next_label_use_only_observed_links(monkeypatch):
    monkeypatch.setattr(backend.infrastructure.agent, "_run_codex", lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError("codex down")))
    chosen = backend.collection.page.select_section_pages(
        [{"href": "/about", "text": "关于"}, {"href": "/atlas", "text": "图库"}],
        "https://gallery.example/", {"gallery.example"})
    assert chosen == ["https://gallery.example/atlas"]
    nxt = backend.collection.page.next_page_urls(
        [{"href": "?page=2", "text": "下一页"}, {"href": "/about", "text": "关于"}],
        "", "https://gallery.example/list", {"gallery.example"})
    assert nxt == ["https://gallery.example/list?page=2"]


def test_same_major_subject_stays_related_and_another_major_does_not(isolated_collector_db, monkeypatch):
    monkeypatch.setattr(backend.vision.service, "model_settings", lambda: ("https://vision.example/v1", "k", "m"))

    def respond(subject):
        def capture(_url, _key, _action, body, *, timeout):
            payload = {"relevance": "related", "reason": "图中脑沟与脑回分区可对应皮层功能定位。",
                       "subject": subject, "image_type": "解剖图"}
            return _responses_result(payload)
        return capture

    def recognize(subject):
        monkeypatch.setattr(backend.infrastructure.provider, "_provider_request", respond(subject))
        return backend.vision.service._vision_call(
            {"stored_file": "", "subject": "临床医学", "image_type": "解剖图",
             "target_context": json.dumps({"subject": "临床医学"}, ensure_ascii=False)},
            "recognition", backend.vision.service.model_settings(), {}, image_bytes=_png_bytes())

    kept = recognize("基础医学")
    assert kept["relevance"] == "related" and kept["subject"] == "基础医学"
    assert backend.vision.service._vision_miss(kept, "临床医学") is False
    rejected = recognize("音乐")
    assert rejected["relevance"] == "unrelated"
    assert backend.vision.service._vision_miss(rejected, "临床医学") is True


def test_missing_evidence_phrases_still_keep_a_long_enough_explanation(isolated_collector_db, monkeypatch):
    bad = {**VISION_ANNOTATION, "evidence_anchors": ["并不存在的短语", "另一个没有的短语"]}

    def capture(_url, _key, _action, body, *, timeout):
        return _responses_result(bad)

    monkeypatch.setattr(backend.vision.service, "model_settings", lambda: ("https://vision.example/v1", "k", "m"))
    monkeypatch.setattr(backend.infrastructure.provider, "_provider_request", capture)
    result = backend.vision.service._vision_call(
        {"stored_file": "", "subject": "数学", "image_type": "统计图", "target_context": "{}"},
        "generation", backend.vision.service.model_settings(), {}, image_bytes=_png_bytes())
    assert result["knowledge_point"] == VISION_ANNOTATION["knowledge_point"]
    assert sum("\u4e00" <= char <= "\u9fff" for char in result["description"]) >= 150


def test_shorter_stream_message_keeps_the_longer_text_and_reasoning_json(monkeypatch):
    long_json = json.dumps({"explanation": "甲" * 40}, ensure_ascii=False).replace('"', '\\"')
    stream = "\n".join([
        'data: {"choices":[{"delta":{"content":"' + long_json + '"}}]}',
        'data: {"choices":[{"message":{"content":"{\\"short\\":1}"}}]}',
        "data: [DONE]",
    ])

    class Response:
        headers = {"content-type": "text/event-stream"}

        def read(self, _limit):
            return stream.encode()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(backend.infrastructure.provider, "_open_provider", lambda _request, timeout: Response())
    kept = backend.infrastructure.provider._provider_request("https://example.invalid/v1/chat/completions", "key", "知识点生成", {"model": "m"})
    assert json.loads(kept["choices"][0]["message"]["content"])["explanation"] == "甲" * 40

    prose = 'data: {"choices":[{"delta":{"content":"不是 JSON","reasoning_content":"思考 {\\"explanation\\": \\"扩写正文\\"} 结束"}}]}\ndata: [DONE]\n'

    class Reasoned:
        headers = {"content-type": "text/event-stream"}

        def read(self, _limit):
            return prose.encode()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(backend.infrastructure.provider, "_open_provider", lambda _request, timeout: Reasoned())
    recovered = backend.infrastructure.provider._provider_request("https://example.invalid/v1/chat/completions", "key", "知识点生成", {"model": "m"})
    assert json.loads(recovered["choices"][0]["message"]["content"]) == {"explanation": "扩写正文"}


def test_manual_collection_follows_a_section_when_the_entry_already_has_images(isolated_collector_db, collector_vision, monkeypatch):
    source_id = "section-source"
    url = "https://sections.example/home"
    section = "https://sections.example/atlas"
    batch_id = _prepare_collect_source(source_id, url=url)
    requested = []

    def fetch(target, hosts, limit=3_000_000, **kwargs):
        requested.append(target)
        if target == url:
            return b'<img src="/a.png"><a href="/atlas">\xe5\x9b\xbe\xe5\xba\x93</a>', "text/html", target
        if target == section:
            return b'<img src="/b.png">', "text/html", target
        return _png_bytes(), "image/png", target

    _patch_manual_script_env(monkeypatch)
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", fetch)
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda *_: None)
    backend.collection.manual._source_task(batch_id, source_id)
    task = client.get(f"/api/batches/{batch_id}/sources").json()["sources"][0]
    assert task["status"] == "succeeded", task["error"]
    assert task["collected_count"] == 2
    assert section in requested


def test_manual_html_checkpoint_resumes_nested_pages_and_clears_when_done(isolated_collector_db, collector_vision, monkeypatch):
    source_id = "checkpoint-source"
    entry = "https://checkpoint.example/home"
    section = "https://checkpoint.example/gallery"
    next_page = section + "?page=2"
    batch_id = _prepare_collect_source(source_id, url=entry)
    pages = {
        entry: b'<img src="/scan-001a.png"><a href="/gallery">Gallery</a>',
        section: b'<img src="/scan-001b.png"><a href="?page=2">2</a>',
        next_page: b'<img src="/scan-002a.png">',
    }
    requests = []

    def get(url, *_args, **_kwargs):
        requests.append(url)
        if url in pages:
            return pages[url], "text/html", url
        return _png_bytes(), "image/png", url

    _patch_manual_script_env(monkeypatch)
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", get)
    monkeypatch.setattr(backend.collection.gallery, "MAX_GALLERY_PAGES_PER_RUN", 2)
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda *_: None)
    backend.collection.manual._source_task(batch_id, source_id)
    first = client.get(f"/api/v1/batches/{batch_id}/sources").json()
    assert first["status"] == "partial"
    assert first["sources"][0]["collected_count"] == 2
    with backend.db.connect() as db:
        cursor = json.loads(db.execute("SELECT cursor FROM gallery_sources WHERE source_id=?", (source_id,)).fetchone()[0])
    assert cursor["pending"] == [next_page]

    response = client.post(f"/api/v1/batches/{batch_id}/sources/{source_id}/retry")
    assert response.status_code == 202, response.text
    assert response.json()["job_id"]
    requests.clear()
    backend.collection.manual._source_task(batch_id, source_id)
    second = client.get(f"/api/v1/batches/{batch_id}/sources").json()
    assert second["status"] == "completed"
    assert second["sources"][0]["collected_count"] == 3
    with backend.db.connect() as db:
        assert db.execute("SELECT cursor FROM gallery_sources WHERE source_id=?", (source_id,)).fetchone()[0] == ""
    assert section not in requests
    assert next_page in requests


def test_fetch_retries_remote_disconnect_but_not_certificate_error(monkeypatch):
    from http.client import RemoteDisconnected

    attempts = []
    monkeypatch.setattr(backend.collection.manual.time, "sleep", lambda *_: None)

    def disconnected_twice():
        attempts.append(1)
        if len(attempts) <= 2:
            raise RemoteDisconnected("upstream closed connection")
        return "downloaded"

    assert backend.collection.manual._fetch_with_retry(disconnected_twice) == "downloaded"
    assert len(attempts) == 3
    attempts.clear()

    def certificate_error():
        attempts.append(1)
        raise URLError(ssl.SSLCertVerificationError(1, "certificate invalid"))

    with pytest.raises(URLError):
        backend.collection.manual._fetch_with_retry(certificate_error)
    assert len(attempts) == 1


def test_batch_project_create_move_rename_and_count(isolated_collector_db, monkeypatch):
    monkeypatch.setattr(backend.config, "_public_profile", lambda _: {"configured": True})
    imported = client.post("/api/v1/import", files={"file": ("legacy.zip", package([row()]), "application/zip")})
    assert imported.status_code == 200, imported.text
    batch_id = imported.json()["id"]
    create = client.post("/api/v1/projects", json={"name": "  组织学  "})
    assert create.status_code == 201, create.text
    project_id = create.json()["id"]
    assert client.post("/api/v1/projects", json={"name": "组织学"}).status_code == 409
    before = {item["id"]: item for item in client.get("/api/v1/batches").json()}
    assert before[batch_id]["project_id"] == "ungrouped"
    assert client.patch(f"/api/v1/batches/{batch_id}/project", json={"project_id": "unknown"}).status_code == 422
    moved = client.patch(f"/api/v1/batches/{batch_id}/project", json={"project_id": project_id})
    assert moved.json()["project_name"] == "组织学"
    assert client.patch(f"/api/v1/projects/{project_id}", json={"name": "组织学图谱"}).status_code == 200
    assert client.patch("/api/v1/projects/ungrouped", json={"name": "其他"}).status_code == 409

    _prepare_collect_source("project-source")
    manual = client.post("/api/v1/batches", json={"kind": "manual", "source_ids": ["project-source"], "project_id": project_id})
    assert manual.status_code == 202, manual.text
    assigned = {item["id"]: item for item in client.get("/api/v1/batches").json()}
    assert assigned[batch_id]["project_name"] == "组织学图谱"
    assert assigned[manual.json()["id"]]["project_id"] == project_id
    groups = {p["id"]: p for p in client.get("/api/v1/projects").json()}
    assert groups[project_id]["batch_count"] == 2
    empty = client.post("/api/v1/projects", json={"name": "空项目"})
    assert empty.status_code == 201, empty.text
    assert client.delete(f"/api/v1/projects/{empty.json()['id']}").status_code == 200
    assert client.delete("/api/v1/projects/ungrouped").status_code == 409
    assert client.delete("/api/v1/projects/missing-project").status_code == 404
    removed = client.delete(f"/api/v1/projects/{project_id}")
    assert removed.status_code == 200, removed.text
    assert removed.json()["moved_batches"] == 2
    after_delete = {item["id"]: item for item in client.get("/api/v1/batches").json()}
    assert after_delete[batch_id]["project_id"] == "ungrouped"
    assert after_delete[manual.json()["id"]]["project_id"] == "ungrouped"
    assert project_id not in {p["id"] for p in client.get("/api/v1/projects").json()}


def test_agent_reasoning_effort_is_persisted_and_passed_to_cli(isolated_collector_db, monkeypatch):
    settings = {"base_url": "https://models.example/v1", "main_agent_model": "planner", "sub_agent_model": "worker"}
    assert client.get("/api/v1/settings").json()["agent"]["reasoning_effort"] == "high"
    assert client.post("/api/v1/settings/agent", json={**settings, "reasoning_effort": "invalid"}).status_code == 422
    saved = client.post("/api/v1/settings/agent", json={**settings, "api_key": "test-key", "reasoning_effort": "xhigh"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["reasoning_effort"] == "xhigh"
    assert client.post("/api/v1/settings/agent", json=settings).json()["reasoning_effort"] == "xhigh"
    monkeypatch.setattr("shutil.which", lambda _: "/test/bin/codex")

    def run(command, **_kwargs):
        assert 'model_reasoning_effort="xhigh"' in command
        Path(command[command.index("--output-last-message") + 1]).write_text('{"summary":"ok","source_order":[]}')
        return CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(backend.infrastructure.agent.subprocess, "run", run)
    assert backend.infrastructure.agent._run_codex("plan", "planner", schema=backend.infrastructure.agent.DISPATCH_SCHEMA)["summary"] == "ok"
    bodies = []

    def respond(_url, _key, _action, body, **_kwargs):
        bodies.append(body)
        return {"status": "completed", "output": [{"type": "web_search_call", "status": "completed", "action": {"sources": [{"url": "https://gallery.example/atlas"}]}}]}

    monkeypatch.setattr(backend.infrastructure.provider, "_provider_request", respond)
    assert client.post("/api/v1/settings/discovery/search-check").is_success
    assert bodies[0]["reasoning"] == {"effort": "xhigh"}
    assert client.get("/api/v1/settings/discovery").json()["search_verified"]
    assert client.post("/api/v1/settings/agent", json={**settings, "reasoning_effort": "medium"}).is_success
    assert not client.get("/api/v1/settings/discovery").json()["search_verified"]


def test_vision_reasoning_effort_is_persisted_and_sent_on_responses(isolated_collector_db, monkeypatch):
    settings = {"base_url": "https://vision.example/v1", "model": "vision-test"}
    assert client.get("/api/v1/settings").json()["vision"]["reasoning_effort"] == "high"
    assert client.post("/api/v1/settings/vision", json={**settings, "reasoning_effort": "invalid"}).status_code == 422
    saved = client.post("/api/v1/settings/vision", json={**settings, "api_key": "vision-key", "reasoning_effort": "xhigh"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["reasoning_effort"] == "xhigh"
    assert client.post("/api/v1/settings/vision", json=settings).json()["reasoning_effort"] == "xhigh"
    bodies = []

    def respond(url, _key, action, body, *, timeout=None):
        bodies.append((url, action, body))
        return _responses_result(VISION_RELATED)

    monkeypatch.setattr(backend.infrastructure.provider, "_provider_request", respond)
    result = backend.vision.service._screen_image(_png_bytes(), {"subject": "数学"}, backend.vision.service.model_settings(), stage="recognition_sample")
    assert result["relevance"] == "related"
    assert bodies[0][0].endswith("/responses") and bodies[0][2]["reasoning"] == {"effort": "xhigh"}
    assert bodies[0][2]["input"][0]["content"][1]["type"] == "input_image"
    checked = client.post("/api/v1/settings/vision/test", json={**settings, "api_key": "vision-key", "reasoning_effort": "low"})
    assert checked.status_code == 200, checked.text
    assert bodies[1][1] == "视觉模型连接检查" and bodies[1][2]["reasoning"] == {"effort": "low"}


def test_adjacent_records_follow_review_list_order(isolated_collector_db):
    imported = client.post("/api/v1/import", files={"file": ("adjacent.zip", package([row("adj_new")]), "application/zip")})
    assert imported.status_code == 200, imported.text
    batch_id = imported.json()["id"]
    with backend.db.connect() as db:
        original = db.execute("SELECT * FROM records WHERE id='adj_new'").fetchone()
        db.execute("""INSERT INTO records(id,batch_id,file,stored_file,discipline,subfield,image_type,
            knowledge_point,description,image_sha256,status,quality,quality_note,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("adj_old", batch_id, original["file"], original["stored_file"], original["discipline"], original["subfield"],
             original["image_type"], original["knowledge_point"], original["description"], original["image_sha256"],
             "pending", original["quality"], original["quality_note"], "2000-01-01T00:00:00+00:00", original["updated_at"]))
        db.execute("""INSERT INTO records(id,batch_id,file,stored_file,discipline,subfield,image_type,
            knowledge_point,description,image_sha256,status,quality,quality_note,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("adj_other", batch_id, original["file"], original["stored_file"], original["discipline"], original["subfield"],
             original["image_type"], "其他知识点", original["description"], "other-digest",
             "rejected", original["quality"], original["quality_note"], original["created_at"], original["updated_at"]))
        db.execute("INSERT INTO provenance(record_id) VALUES('adj_old')")
        db.execute("INSERT INTO provenance(record_id) VALUES('adj_other')")
    newest = client.get(f"/api/v1/records/adj_new/adjacent", params={"batch_id": batch_id}).json()
    assert newest == {"prev_id": None, "next_id": "adj_other", "index": 1, "total": 3}
    middle = client.get("/api/v1/records/adj_other/adjacent", params={"batch_id": batch_id}).json()
    assert middle["prev_id"] == "adj_new" and middle["next_id"] == "adj_old" and middle["index"] == 2
    oldest = client.get("/api/v1/records/adj_old/adjacent", params={"batch_id": batch_id, "status": "pending"}).json()
    assert oldest == {"prev_id": "adj_new", "next_id": None, "index": 2, "total": 2}
    hidden = client.get("/api/v1/records/adj_other/adjacent", params={"batch_id": batch_id, "status": "pending"}).json()
    assert hidden["index"] is None and hidden["prev_id"] == "adj_new" and hidden["next_id"] == "adj_old"
    assert client.get("/api/v1/records/missing/adjacent").status_code == 404


def test_records_filter_by_discipline_and_subfield(isolated_collector_db):
    imported = client.post("/api/v1/import", files={"file": ("mix.zip", package([row("sci_math")]), "application/zip")})
    assert imported.status_code == 200, imported.text
    batch_id = imported.json()["id"]
    with backend.db.connect() as db:
        original = db.execute("SELECT * FROM records WHERE id='sci_math'").fetchone()
        for record_id, discipline, subfield, digest in (
            ("sci_physics", "科学", "物理学", "physics-digest"),
            ("art_design", "艺术与设计", "设计", "design-digest"),
        ):
            db.execute("""INSERT INTO records(id,batch_id,file,stored_file,discipline,subfield,image_type,
                knowledge_point,description,image_sha256,status,quality,quality_note,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (record_id, batch_id, original["file"], original["stored_file"], discipline, subfield,
                 original["image_type"], original["knowledge_point"], original["description"], digest,
                 "pending", original["quality"], original["quality_note"], original["created_at"], original["updated_at"]))
            db.execute("INSERT INTO provenance(record_id) VALUES(?)", (record_id,))
    science = client.get("/api/v1/records", params={"discipline": "科学"}).json()
    assert {item["id"] for item in science["items"]} == {"sci_math", "sci_physics"}
    design = client.get("/api/v1/records", params={"subfield": "设计"}).json()
    assert [item["id"] for item in design["items"]] == ["art_design"]
    physics = client.get("/api/v1/records", params={"discipline": "科学", "subfield": "物理学"}).json()
    assert [item["id"] for item in physics["items"]] == ["sci_physics"]
    neighbors = client.get("/api/v1/records/sci_math/adjacent", params={"discipline": "科学"}).json()
    assert neighbors["total"] == 2 and neighbors["index"] == 1
    categories = client.get("/api/v1/settings/discovery").json()["categories"]
    assert "数学" in categories["科学"] and "设计" in categories["艺术与设计"]


def test_batch_archive_hides_from_default_list_and_dashboard(isolated_collector_db):
    imported = client.post("/api/v1/import", files={"file": ("archive.zip", package([row("arch_rec")]), "application/zip")})
    assert imported.status_code == 200, imported.text
    batch_id = imported.json()["id"]
    project = client.post("/api/v1/projects", json={"name": "归档项目"}).json()
    assert client.patch(f"/api/v1/batches/{batch_id}/project", json={"project_id": project["id"]}).status_code == 200
    assert any(item["id"] == batch_id for item in client.get("/api/v1/batches").json())

    archived = client.post(f"/api/v1/batches/{batch_id}/archive")
    assert archived.status_code == 200 and archived.json()["archived"] is True
    assert client.post(f"/api/v1/batches/{batch_id}/archive").status_code == 200
    assert all(item["id"] != batch_id for item in client.get("/api/v1/batches").json())
    hidden = client.get("/api/v1/batches", params={"archived": "1"}).json()
    assert {item["id"] for item in hidden} == {batch_id} and hidden[0]["archived_at"]
    assert all(item["id"] != batch_id for item in client.get("/api/v1/batches", params={"archived": "0"}).json())
    assert any(item["id"] == batch_id for item in client.get("/api/v1/batches", params={"archived": "all"}).json())
    assert all(item["id"] != batch_id for item in client.get("/api/v1/dashboard").json()["recent"])
    groups = {item["id"]: item for item in client.get("/api/v1/projects").json()}
    assert groups[project["id"]]["batch_count"] == 0

    with backend.db.connect() as db:
        db.execute("INSERT INTO batches(id,name,created_at,status) VALUES('running-batch','运行中',?,'running')",
                   (backend.db.now(),))
        db.execute("UPDATE batches SET status='cancelled' WHERE id=?", (batch_id,))
    assert client.post("/api/v1/batches/running-batch/archive").status_code == 409
    assert client.post(f"/api/v1/batches/{batch_id}/resume").status_code == 409
    assert client.post(f"/api/v1/batches/{batch_id}/sources/retry", json={"all": True}).status_code == 409
    assert client.get("/api/v1/batches", params={"archived": "maybe"}).status_code == 422

    restored = client.post(f"/api/v1/batches/{batch_id}/unarchive")
    assert restored.status_code == 200 and restored.json()["archived"] is False
    assert client.post(f"/api/v1/batches/{batch_id}/unarchive").status_code == 200
    listed = {item["id"]: item for item in client.get("/api/v1/batches").json()}
    assert listed[batch_id]["archived_at"] == ""
    groups = {item["id"]: item for item in client.get("/api/v1/projects").json()}
    assert groups[project["id"]]["batch_count"] == 1


def test_projects_migration_backfills_preexisting_batch():
    from alembic import command
    from alembic.config import Config
    from conftest import test_schema

    with test_schema("0004_vision_ownership"):
        with backend.db.connect() as db:
            db.execute("INSERT INTO batches(id,name,created_at) VALUES('existing-batch','历史批次',?)", (backend.db.now(),))
        command.upgrade(Config(str(Path(__file__).resolve().parents[1] / "alembic.ini")), "head")
        batch = next(row for row in client.get("/api/v1/batches").json() if row["id"] == "existing-batch")
        assert batch["project_id"] == "ungrouped" and batch["project_name"] == "未分组"


def test_manual_batch_accepts_pasted_urls_and_keeps_source_id_batches(isolated_collector_db, monkeypatch):
    monkeypatch.setattr(backend.config, "_public_profile", lambda _: {"configured": True})
    now = backend.db.now()
    with backend.db.connect() as db:
        db.execute("INSERT INTO sources(id,name,url,created_at,updated_at) VALUES(?,?,?,?,?)",
                   ("known-src", "已知来源", "https://known.example/path", now, now))
    created = client.post("/api/v1/batches", json={"kind": "manual", "urls": [
        "https://known.example/path", "https://brand-new.example/atlas",
    ]})
    assert created.status_code == 202, created.text
    batch_id = created.json()["id"]
    with backend.db.connect() as db:
        ids = {row[0] for row in db.execute("SELECT source_id FROM batch_sources WHERE batch_id=?", (batch_id,))}
        new = db.execute("SELECT id,name,access_policy FROM sources WHERE url=?", ("https://brand-new.example/atlas",)).fetchone()
    assert new["name"] == "brand-new.example/atlas" and new["access_policy"] == "auto"
    assert ids == {"known-src", new["id"]}
    only_ids = client.post("/api/v1/batches", json={"kind": "manual", "source_ids": ["known-src"]})
    assert only_ids.status_code == 202, only_ids.text
    assert client.post("/api/v1/batches", json={"kind": "manual", "urls": ["not a url"]}).status_code == 422
    assert client.post("/api/v1/batches", json={"kind": "manual"}).status_code == 422


def test_pasted_gallery_or_active_url_creates_no_batch(isolated_collector_db, monkeypatch):
    monkeypatch.setattr(backend.config, "_public_profile", lambda _: {"configured": True})
    now = backend.db.now()
    url = "https://gallery.example/item"
    active_url = "https://busy.example/page"
    with backend.db.connect() as db:
        db.execute("INSERT INTO sources(id,name,url,created_at,updated_at) VALUES(?,?,?,?,?)",
                   ("gallery-src", "图库", url, now, now))
        db.execute("INSERT INTO sources(id,name,url,created_at,updated_at) VALUES(?,?,?,?,?)",
                   ("busy-src", "进行中", active_url, now, now))
        db.execute("INSERT INTO gallery_sources(source_id,canonical_url,state) VALUES(?,?,'validated')", ("gallery-src", url))
        db.execute("INSERT INTO gallery_aliases(url,source_id) VALUES(?,?)", (url, "gallery-src"))
        db.execute("INSERT INTO batches(id,name,created_at) VALUES('busy-batch','进行中',?)", (now,))
        db.execute("""INSERT INTO batch_sources(id,batch_id,source_id,status,updated_at)
            VALUES('busy-row','busy-batch','busy-src','queued',?)""", (now,))
        before = db.execute("SELECT COUNT(*) FROM batches").fetchone()[0]
    refused = client.post("/api/v1/batches", json={"kind": "manual", "urls": [url, "https://other-new.example/a"]})
    assert refused.status_code == 409, refused.text
    assert url in refused.json()["detail"] and "续采" in refused.json()["detail"]
    busy = client.post("/api/v1/batches", json={"kind": "manual", "urls": [active_url]})
    assert busy.status_code == 409, busy.text
    assert active_url in busy.json()["detail"]
    with backend.db.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == before
        assert db.execute("SELECT 1 FROM sources WHERE url='https://other-new.example/a'").fetchone() is None


def test_batch_retry_continues_a_registered_gallery_in_the_same_batch(isolated_collector_db):
    now = backend.db.now()
    url = "https://bioart.example/"
    alias_url = "https://openi.example/"
    with backend.db.connect() as db:
        db.execute("INSERT INTO sources(id,name,url,created_at,updated_at) VALUES(?,?,?,?,?)",
                   ("ready-src", "已有图库", url, now, now))
        db.execute("INSERT INTO sources(id,name,url,created_at,updated_at) VALUES(?,?,?,?,?)",
                   ("owner-src", "已有图库二", alias_url, now, now))
        db.execute("INSERT INTO sources(id,name,url,created_at,updated_at) VALUES(?,?,?,?,?)",
                   ("alias-src", "旧清单名", alias_url + "old", now, now))
        db.execute("UPDATE sources SET url=? WHERE id='alias-src'", (alias_url,))
        db.execute("INSERT INTO gallery_sources(source_id,canonical_url,state,adapter_version) VALUES(?,?,'ready',1)",
                   ("ready-src", url))
        db.execute("INSERT INTO gallery_sources(source_id,canonical_url,state,adapter_version) VALUES(?,?,'ready',1)",
                   ("owner-src", alias_url))
        db.execute("INSERT INTO gallery_aliases(url,source_id) VALUES(?,?)", (url, "ready-src"))
        db.execute("INSERT INTO gallery_aliases(url,source_id) VALUES(?,?)", (alias_url, "owner-src"))
        db.execute("""INSERT INTO gallery_sources(source_id,canonical_url,state,detail)
            VALUES(?,?,'alias','规范入口与已登记图库一致')""", ("alias-src", alias_url))
        db.execute("INSERT INTO batches(id,name,created_at,status) VALUES('retry-ready','手选',?,'completed_with_errors')", (now,))
        db.execute("INSERT INTO batches(id,name,created_at,status) VALUES('retry-alias','手选旧名',?,'completed_with_errors')", (now,))
        db.execute("""INSERT INTO batch_sources(id,batch_id,source_id,status,error,updated_at)
            VALUES('row-ready','retry-ready','ready-src','failed','上次失败',?)""", (now,))
        db.execute("""INSERT INTO batch_sources(id,batch_id,source_id,status,error,updated_at)
            VALUES('row-alias','retry-alias','alias-src','failed','网址无效',?)""", (now,))
        before = db.execute("SELECT COUNT(*) FROM batches").fetchone()[0]
    ready = client.post("/api/v1/batches/retry-ready/sources/ready-src/retry")
    assert ready.status_code == 202, ready.text
    alias = client.post("/api/v1/batches/retry-alias/sources/alias-src/retry")
    assert alias.status_code == 202, alias.text
    with backend.db.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == before
        ready_row = db.execute("SELECT source_id,status FROM batch_sources WHERE batch_id='retry-ready'").fetchone()
        alias_row = db.execute("SELECT source_id,status FROM batch_sources WHERE batch_id='retry-alias'").fetchone()
        kinds = [row[0] for row in db.execute(
            "SELECT kind FROM jobs WHERE batch_id IN ('retry-ready','retry-alias') AND status='queued' ORDER BY batch_id")]
    assert ready_row["source_id"] == "ready-src" and ready_row["status"] == "queued"
    assert alias_row["source_id"] == "owner-src" and alias_row["status"] == "queued"
    assert kinds == ["gallery_source", "gallery_source"]


def test_prompt_settings_crud_validation_and_runtime_wiring(isolated_collector_db, monkeypatch):
    initial = client.get("/api/v1/settings").json()["prompts"]
    assert initial["custom_count"] == 0
    assert [item["key"] for item in initial["items"]] == [
        "dataset_criteria",
        "vision_recognition",
        "vision_generation",
        "vision_expansion",
        "vision_audit",
        "vision_audit_fix",
        "discovery_search",
        "script_author",
    ]
    assert all(not item["is_custom"] for item in initial["items"])

    assert client.post("/api/v1/settings/prompts", json={"prompts": {"unknown_key": "abc"}}).status_code == 422
    assert client.post("/api/v1/settings/prompts", json={"prompts": {"dataset_criteria": "   "}}).status_code == 422
    assert client.post("/api/v1/settings/prompts", json={"prompts": {"dataset_criteria": "字" * 20001}}).status_code == 422
    assert client.post("/api/v1/settings/prompts/reset", json={"key": "unknown_key"}).status_code == 422

    saved = client.post(
        "/api/v1/settings/prompts",
        json={
            "prompts": {
                "dataset_criteria": "必须包含清晰坐标轴与单位标注，严禁带水印图片。",
                "vision_recognition": "自定义初筛：标准={{dataset_criteria}}；学科={{subjects}}；提示={{context_label}}",
                "vision_generation": "自定义生成：分类={{classification}}；来源={{context_label}}",
                "vision_expansion": "自定义扩写（{{han_count}}字）：{{reason}}",
                "vision_audit": "自定义审核：分类={{classification}}；内容={{annotation}}；提示={{context_label}}",
                "vision_audit_fix": "自定义修正：阻断={{blocking_issues}}；建议={{fix_instruction}}",
                "discovery_search": "自定义探索指令：{{ledger_note}}",
                "script_author": "自定义脚本工程师指令。",
            }
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["custom_count"] == 8
    assert all(item["is_custom"] for item in saved.json()["items"])

    fetched = client.get("/api/v1/settings/prompts").json()
    assert fetched["custom_count"] == 8

    seen = []

    def capture(_url, _key, _action, body, *, timeout):
        text = body["input"][0]["content"][0]["text"]
        seen.append(text)
        if "自定义初筛" in text:
            return _responses_result(VISION_RELATED)
        if "自定义审核" in text:
            return _responses_result(VISION_AUDIT_PASS)
        if len([t for t in seen if "自定义生成" in t]) == 1:
            return _responses_result({**VISION_ANNOTATION, "explanation": "过短内容。"})
        return _responses_result(VISION_ANNOTATION)

    monkeypatch.setattr(backend.vision.service, "model_settings", lambda: ("https://vision.example/v1", "k", "m"))
    monkeypatch.setattr(backend.vision.service, "audit_model_settings", lambda: ("https://audit.example/v1", "ak", "am", "high"))
    monkeypatch.setattr(backend.infrastructure.provider, "_provider_request", capture)

    rec = backend.vision.service._screen_image(
        _png_bytes(),
        {"subject": "数学", "topic": "{{subjects}}"},
        backend.vision.service.model_settings(),
        stage="recognition_sample",
    )
    assert rec["relevance"] == "related"
    assert seen[0].startswith("自定义初筛：标准=必须包含清晰坐标轴与单位标注，严禁带水印图片。；学科=")
    assert "数学" in seen[0] and '"topic": "{{subjects}}"' in seen[0]
    assert seen[0].endswith('只返回 JSON：{"relevance":"related|unrelated|uncertain","reason":"...","subject":"...","image_type":"..."}')

    gen = backend.vision.service._vision_call(
        {"stored_file": "", "subject": "数学", "image_type": "统计图", "target_context": "{}"},
        "generation",
        backend.vision.service.model_settings(),
        {},
        image_bytes=_png_bytes(),
    )
    assert gen["knowledge_point"] == VISION_ANNOTATION["knowledge_point"]
    assert seen[1].startswith('自定义生成：分类={"学科": "数学", "图像类型": "统计图"}')
    assert "自定义扩写（4字）：解析正文不足 150 个汉字" in seen[2]
    assert "上一稿：{" in seen[2]

    audited = backend.vision.service._audit_call(
        {"stored_file": "", "target_context": "{}"},
        gen,
        backend.vision.service.audit_model_settings(),
        {},
        image_bytes=_png_bytes(),
    )
    assert audited["passed"] is True
    assert seen[3].startswith('自定义审核：分类={"大类": "科学", "学科": "数学", "图像类型": "统计图"}')

    fixed = backend.vision.service._vision_call(
        {"stored_file": "", "subject": "数学", "image_type": "统计图", "target_context": "{}"},
        "audit_fix",
        backend.vision.service.model_settings(),
        {},
        image_bytes=_png_bytes(),
        fix_context={
            "draft": {"knowledge_point": "旧知识点", "description": "旧内容"},
            "blocking_issues": [{"category": "过度推理", "detail": "补充了未画出内容"}],
            "fix_instruction": "删去未画出内容",
        },
    )
    assert fixed["knowledge_point"] == VISION_ANNOTATION["knowledge_point"]
    assert "自定义修正：阻断=- [过度推理] 补充了未画出内容；建议=删去未画出内容" in seen[4]

    search_prompts = []

    def fake_search(prompt):
        search_prompts.append(prompt)
        return backend.collection.search.SearchResult([], [])

    monkeypatch.setattr(backend.collection.search, "search", fake_search)
    assert backend.collection.search._search_page("batch-prompt", "数学", "微积分", 1, allow_ledger=False) == []
    assert search_prompts[0].startswith("自定义探索指令：不要返回已经登记在来源台账中的入口。")
    payload = json.loads(search_prompts[0].split("\n")[-1])
    assert payload["dataset_requirements"] == "必须包含清晰坐标轴与单位标注，严禁带水印图片。"

    authored = backend.collection.script_author._build_prompt(
        {"name": "示例来源", "url": "https://example.com", "disciplines": "数学", "image_types": "几何图", "acquisition": "公开", "notes": ""},
        {"subject": "数学", "topic": "几何"},
    )
    assert authored.startswith("自定义脚本工程师指令。")
    assert "def collect(ctx):" in authored
    assert json.loads(authored.split("\n")[-1])["entry_url"] == "https://example.com"

    single_reset = client.post("/api/v1/settings/prompts/reset", json={"key": "vision_recognition"})
    assert single_reset.status_code == 200, single_reset.text
    assert single_reset.json()["custom_count"] == 7
    by_key = {item["key"]: item for item in single_reset.json()["items"]}
    assert not by_key["vision_recognition"]["is_custom"]
    assert by_key["vision_generation"]["is_custom"]

    same_as_default = client.post(
        "/api/v1/settings/prompts",
        json={"prompts": {"dataset_criteria": backend.constants.DATASET_CRITERIA}},
    )
    assert same_as_default.status_code == 200
    assert same_as_default.json()["custom_count"] == 6

    all_reset = client.post("/api/v1/settings/prompts/reset")
    assert all_reset.status_code == 200
    assert all_reset.json()["custom_count"] == 0
    assert all(not item["is_custom"] for item in all_reset.json()["items"])


def test_audit_blocks_then_autofixes_once_and_passes(isolated_collector_db, vision_provider):
    _collected_vision_record()
    fixed_annotation = {**VISION_ANNOTATION, "knowledge_point": "修正后的坐标平面原点判读"}
    prompts_seen = []

    def respond(request, **_kwargs):
        payload = json.loads(request.data)
        prompts_seen.append(payload["input"][0]["content"][0]["text"])
        idx = len(prompts_seen)
        if idx == 1:
            return _vision_response(VISION_RELATED)
        if idx == 2:
            return _vision_response({**VISION_ANNOTATION, "image_issue": "图中横轴末刻度字样拼写有误，已指出"})
        if idx == 3:
            return _vision_response(VISION_AUDIT_BLOCK)
        if idx == 4:
            return _vision_response(fixed_annotation)
        return _vision_response(VISION_AUDIT_PASS)

    with patch.object(backend.infrastructure.provider, "urlopen", side_effect=respond), \
         patch.object(backend.workers.threading, "Thread", RunVisionNow):
        assert client.post("/api/batches/vision-batch/vision/retry").status_code == 202

    assert len(prompts_seen) == 5
    assert "过度推理" in prompts_seen[3] and "删去图中未标注的背景推断" in prompts_seen[3]
    detail = client.get("/api/records/vision-image").json()
    assert detail["vision_state"] == "generated"
    assert detail["audit_status"] == "passed"
    assert detail["audit_attempts"] == 2
    assert detail["knowledge_point"] == fixed_annotation["knowledge_point"]
    with backend.db.connect() as db:
        stages = [r[0] for r in db.execute("SELECT stage FROM model_usage ORDER BY id")]
    assert stages == ["recognition", "generation", "audit", "audit_fix", "audit"]


def test_audit_persistent_block_retains_content_and_marks_blocked(isolated_collector_db, vision_provider):
    _collected_vision_record()
    fixed_annotation = {**VISION_ANNOTATION, "knowledge_point": "二次修正仍存疑的知识点"}

    with patch.object(backend.infrastructure.provider, "urlopen", side_effect=[
        _vision_response(VISION_RELATED),
        _vision_response(VISION_ANNOTATION),
        _vision_response(VISION_AUDIT_BLOCK),
        _vision_response(fixed_annotation),
        _vision_response(VISION_AUDIT_BLOCK),
    ]) as model, patch.object(backend.workers.threading, "Thread", RunVisionNow):
        assert client.post("/api/batches/vision-batch/vision/retry").status_code == 202

    assert model.call_count == 5
    detail = client.get("/api/records/vision-image").json()
    assert detail["vision_state"] == "audit_blocked"
    assert detail["audit_status"] == "blocked"
    assert detail["audit_attempts"] == 2
    assert detail["knowledge_point"] == fixed_annotation["knowledge_point"]
    assert detail["audit_issues"][0]["category"] == "过度推理"
    assert "删去图中未标注的背景推断" in detail["audit_fix_instruction"]
    assert not client.get("/api/batches/vision-batch/sources").json()["vision"]["can_retry"]
    blocked_list = client.get("/api/records", params={"audit_status": "blocked"}).json()
    assert blocked_list["total"] == 1 and blocked_list["items"][0]["id"] == "vision-image"


def test_standalone_audit_on_imported_and_edited_records_and_invalidation(isolated_collector_db, vision_provider):
    imported = client.post("/api/v1/import", files={"file": ("imp.zip", package([row("imp-1")]), "application/zip")})
    assert imported.status_code == 200
    initial_list = client.get("/api/records", params={"audit_status": "pending"}).json()
    assert initial_list["total"] == 1 and initial_list["audit_eligible"] == 1

    with patch.object(backend.infrastructure.provider, "urlopen", return_value=_vision_response(VISION_AUDIT_BLOCK)) as model:
        res = client.post("/api/records/imp-1/audit")
    assert res.status_code == 200, res.text
    assert model.call_count == 1
    assert res.json()["audit_status"] == "blocked"
    detail = client.get("/api/records/imp-1").json()
    assert detail["knowledge_point"] == row()["knowledge_point"]
    assert detail["audit_status"] == "blocked"
    assert detail["vision_state"] == "audit_blocked"

    edited = client.patch("/api/records/imp-1", json={
        "discipline": "科学", "subfield": "数学", "image_type": "统计图",
        "knowledge_point": "人工修正后的严谨知识点",
        "description": "图像依据：横轴和纵轴有明确刻度与坐标网格。\n知识解析：" + "由图中横纵坐标轴和网格投影可以直接确定有序数对与点位对应关系。" * 4,
    })
    assert edited.status_code == 200, edited.text
    assert edited.json()["audit_status"] == "pending"
    assert edited.json()["audit_issues"] == []

    with patch.object(backend.infrastructure.provider, "urlopen", return_value=_vision_response(VISION_AUDIT_PASS)) as model, \
         patch.object(backend.workers.threading, "Thread", RunVisionNow):
        batch_audit = client.post("/api/v1/records/vision/jobs", json={"record_ids": ["imp-1"], "mode": "audit"})
    assert batch_audit.status_code == 202, batch_audit.text
    assert model.call_count == 1
    job = client.get("/api/records/vision/job").json()["job"]
    assert job["kind"] == "audit" and job["audit_passed"] == 1 and job["audit_blocked"] == 0
    assert client.get("/api/records/imp-1").json()["audit_status"] == "passed"


def test_audit_model_settings_fallback_and_independent_override(isolated_collector_db, monkeypatch):
    assert client.post("/api/v1/settings/vision", json={
        "base_url": "https://vision.example/v1", "api_key": "vision-secret", "model": "vision-fast", "reasoning_effort": "medium",
    }).status_code == 200
    cfg = client.get("/api/v1/settings").json()["audit"]
    assert cfg["using_vision_fallback"] is True
    assert cfg["configured"] is True
    assert cfg["effective_model"] == "vision-fast"
    assert cfg["effective_base_url"] == "https://vision.example/v1"
    assert cfg["effective_reasoning_effort"] == "medium"

    saved = client.post("/api/v1/settings/audit", json={
        "base_url": "https://audit.example/v1", "api_key": "audit-secret", "model": "audit-strong", "reasoning_effort": "xhigh",
    })
    assert saved.status_code == 200, saved.text
    assert "audit-secret" not in saved.text
    assert saved.json()["using_vision_fallback"] is False
    assert saved.json()["effective_model"] == "audit-strong"
    assert saved.json()["effective_reasoning_effort"] == "xhigh"
    assert backend.vision.service.audit_model_settings() == ("https://audit.example/v1", "audit-secret", "audit-strong", "xhigh")

    captured = []

    def respond(url, key, action, body, *, timeout=None):
        captured.append((url, key, action, body))
        return _responses_result("white")

    monkeypatch.setattr(backend.infrastructure.provider, "_provider_request", respond)
    checked_audit = client.post("/api/v1/settings/audit/test", json={"base_url": "https://audit.example/v1", "api_key": "", "model": "audit-strong"})
    assert checked_audit.status_code == 200, checked_audit.text
    assert captured[0][0] == "https://audit.example/v1/responses" and captured[0][1] == "audit-secret"
    checked_fallback = client.post("/api/v1/settings/audit/test", json={"base_url": "", "api_key": "", "model": "audit-strong"})
    assert checked_fallback.status_code == 200, checked_fallback.text
    assert captured[1][0] == "https://vision.example/v1/responses" and captured[1][1] == "vision-secret"
    assert client.post("/api/v1/settings/audit/test", json={"base_url": "https://other.example/v1", "api_key": "", "model": "audit-strong"}).status_code == 422

    reverted = client.post("/api/v1/settings/audit", json={
        "base_url": "", "api_key": "", "clear_api_key": True, "model": "", "reasoning_effort": "",
    })
    assert reverted.status_code == 200, reverted.text
    assert reverted.json()["using_vision_fallback"] is True
    assert reverted.json()["effective_model"] == "vision-fast"
    assert backend.vision.service.audit_model_settings() == ("https://vision.example/v1", "vision-secret", "vision-fast", "medium")


def test_generation_unsupported_surfaces_reason_and_records_image_issue(isolated_collector_db, vision_provider):
    _collected_vision_record()
    with patch.object(backend.infrastructure.provider, "urlopen", side_effect=[
        _vision_response(VISION_RELATED),
        _vision_response({"supported": False, "reason": "原图下半部分渲染为纯黑块，遮挡关键坐标标注"}),
    ]):
        res = client.post("/api/records/vision-image/generate").json()
    assert res["vision_state"] == "generation_failed"
    assert "纯黑块" in res["vision_error"]

    with patch.object(backend.infrastructure.provider, "urlopen", side_effect=[
        _vision_response({**VISION_ANNOTATION, "image_issue": "原图将布罗德曼 22 区误标为初级听觉皮质，已在解析中纠正"}),
        _vision_response(VISION_AUDIT_PASS),
    ]):
        ok = client.post("/api/records/vision-image/generate").json()
    assert ok["vision_state"] == "generated"
    assert "22 区" in ok["image_issue"]
    assert client.get("/api/records/vision-image").json()["image_issue"] == ok["image_issue"]

