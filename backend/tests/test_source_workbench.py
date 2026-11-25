from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from app import app, db
from app.sources import source_import_parsing as parsing
from app.jobs import repository, service

client = TestClient(app)
imports = "/api/v1/sources/imports"
bulk = "/api/v1/sources/bulk"
pytestmark = pytest.mark.usefixtures("isolated_collector_db")


def upload(*files):
    response = client.post(imports, files=[("files", (name, data)) for name, data in files])
    assert response.status_code == 202, response.text
    return response.json()


def detail(item):
    response = client.get(f"{imports}/{item['id']}")
    assert response.status_code == 200, response.text
    return response.json()


def source(source_id, name=None, url=None, **fields):
    data = {"id": source_id, "name": name or source_id, "url": url or f"https://{source_id}.example.org/",
            "category": "test", "created_at": db.now(), "updated_at": db.now()} | fields
    with db.connect() as connection:
        connection.execute(f"INSERT INTO sources({','.join(data)}) VALUES({','.join('?' for _ in data)})", tuple(data.values()))


def gallery(source_id, *, paused=0, state="ready"):
    with db.connect() as connection:
        connection.execute("""INSERT INTO gallery_sources(source_id,canonical_url,state,paused,adapter_version)
            VALUES(?,?,?,?,1)""", (source_id, f"https://{source_id}.example.org/", state, paused))


def model_response(rows):
    return {"status": "completed", "output": [{"type": "message", "content": [
        {"type": "output_text", "text": json.dumps({"rows": rows})}]}]}


def proposal(item, *, name="", url="", classification="source", **fields):
    return {"ordinal": item["ordinal"], "classification": classification,
            "values": dict.fromkeys(parsing.FIELDS, "") | {"name": name, "url": url} | fields}


def mock_agent(monkeypatch, handler):
    monkeypatch.setattr(parsing.discovery, "_agent_connection", lambda: ("https://provider.example/v1", "unused", "test"))
    mock = Mock(side_effect=lambda _, __, ___, body, **kwargs: handler(body))
    monkeypatch.setattr(parsing.provider, "_provider_request", mock)
    return mock


def test_four_formats_and_file_isolation(monkeypatch):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Sources"
    sheet.append(["名称", "入口"])
    sheet.append(["工作簿来源", "查看详情"])
    sheet["B2"].hyperlink = "https://workbook.example.org/gallery"
    other = workbook.create_sheet("hidden")
    other.sheet_state = "hidden"
    other.append(["名称", "入口"])
    other.append(["不应导入", "https://hidden.example.org/"])
    blob = io.BytesIO()
    workbook.save(blob)
    workbook.close()

    def handler(body):
        assert body["tools"] == [] and body["tool_choice"] == "none" and body["store"] is False
        assert body["text"]["format"]["strict"] is True
        return model_response([proposal(item, name="文本来源", url="https://text.example.org/") for item in json.loads(body["input"])])

    agent = mock_agent(monkeypatch, handler)
    queued = upload(("sheet.xlsx", blob.getvalue()), ("导入.csv", "来源名称,网址,备注\nCSV来源,https://csv.example.org/,\"一,二\"\n".encode("gb18030")),
                    ("links.md", b"| Name | URL |\n| --- | --- |\n| Markdown | [Open](https://md.example.org/) |\n"),
                    ("links.txt", "文本来源 - https://text.example.org/".encode()), ("bad.xlsx", b"not a zip"))
    assert not queued["rejected"]
    for item in queued["items"]:
        service.execute(item["job_id"], heartbeat=False)
    results = [detail(item) for item in queued["items"]]
    assert [result["status"] for result in results] == ["completed"] * 4 + ["failed"]
    assert [result["counts"]["inserted"] for result in results] == [1, 1, 1, 1, 0]
    assert results[0]["items"][0]["location"] == "Sources · 第 2 行"
    assert results[1]["items"][0]["values"]["notes"] == "一,二"
    assert "无法读取" in results[-1]["error"]
    assert client.get("/api/v1/sources").json()["total"] == 4
    assert agent.call_count == 1


def test_repository_template_requires_review_without_urls():
    path = next(Path(__file__).resolve().parents[2].glob("docs/*来源表.xlsx"))
    result = list(parsing.normalize(parsing.extract("xlsx", path.read_bytes())))
    assert len(result) == 226
    assert sum("缺少有效" in reason for _, _, _, reason in result) >= 65
    assert any("多个入口" in reason for _, _, _, reason in result)
    assert {entry.location.split(" · ")[0] for _, entry, _, _ in result} == {"图源总表"}


def test_agent_grounding_and_manual_correction(monkeypatch):
    def handler(body):
        proposals = []
        for item in json.loads(body["input"]):
            text = item["values"][0]
            if "Source A" in text:
                proposals.append(proposal(item, name="Source A", url="https://not-in-file.example/", license="Invented"))
            else:
                proposals.append(proposal(item, name="Source B", url="https://second.example.org/", license="Invented"))
        return model_response(proposals)

    mock_agent(monkeypatch, handler)
    task = upload(("free.txt", b"Source A https://first.example.org/\nSource B https://second.example.org/"))["items"][0]
    service.execute(task["job_id"], heartbeat=False)
    result = detail(task)
    assert result["counts"] == {"inserted": 1, "filled": 0, "duplicate": 0, "needs_review": 1}
    row, good = result["items"]
    assert row["status"] == "needs_review" and "https://first.example.org/" in row["raw"]
    assert not good["values"]["license"]
    endpoint = f"{imports}/{task['id']}/rows/{row['ordinal']}"
    assert client.patch(endpoint, json={"name": "Source A", "url": "not a URL"}).status_code == 422
    fixed = client.patch(endpoint, json={"name": "Source A", "url": "https://first.example.org/"})
    assert fixed.status_code == 200, fixed.text
    assert fixed.json()["status"] == "inserted"
    assert client.patch(endpoint, json={"name": "Source A", "url": "https://first.example.org/"}).status_code == 409
    assert detail(task)["counts"]["inserted"] == 2


def test_duplicate_alias_only_fills_blank_fields_and_preserves_existing():
    source("existing", license="Manual license", access_policy="credentials", extra_hosts="old.example.org")
    gallery("existing")
    with db.connect() as connection:
        connection.execute("INSERT INTO gallery_aliases(url,source_id) VALUES(?,?)", ("https://alternate.example.org/", "existing"))
    data = b"Name,URL,license,notes\nDifferent name,https://alternate.example.org/?utm_medium=test,Imported license,new notes\n"
    for expected in ("filled", "duplicate"):
        task = upload(("new.csv", data))["items"][0]
        service.execute(task["job_id"], heartbeat=False)
        assert detail(task)["counts"][expected] == 1
    item, = client.get("/api/v1/sources").json()["items"]
    assert (item["name"], item["license"], item["notes"], item["access_policy"], item["extra_hosts"]) == (
        "existing", "Manual license", "new notes", "credentials", "old.example.org")
    assert item["gallery"]["state"] == "ready"


def test_rejected_files_missing_agent_and_worker_retry(monkeypatch):
    from app.errors import BusinessError
    from app.sources import source_imports

    monkeypatch.setattr(source_imports, "MAX_BYTES", 100)
    monkeypatch.setattr(parsing.discovery, "_agent_connection", Mock(side_effect=BusinessError(503, "请配置主 Agent")))
    result = upload(("oversized.csv", b"a" * 101), ("empty.txt", b""), ("notes.pdf", b"x"),
                    ("text.txt", b"Source https://text.example.org/"))
    assert len(result["rejected"]) == 3
    task, = result["items"]
    service.execute(task["job_id"], heartbeat=False)
    assert detail(task)["error"] == "请配置主 Agent"
    url = f"{imports}/{task['id']}/retry"
    first = client.post(url).json()["job_id"]
    assert first != task["job_id"]
    assert client.post(url).status_code == 409
    claimed = repository.claim(first)
    with db.connect() as connection:
        connection.execute("UPDATE jobs SET lease_until=? WHERE id=?", (datetime.now(timezone.utc) - timedelta(minutes=1), first))
    service._reconcile(claimed, "Worker 中断", expired=True)
    assert detail(task)["error"] == "Worker 中断"
    mock_agent(monkeypatch, lambda body: model_response([proposal(item, name="Source", url="https://text.example.org/") for item in json.loads(body["input"])]))
    job_id = client.post(url).json()["job_id"]
    service.execute(job_id, heartbeat=False)
    service.execute(job_id, heartbeat=False)
    assert detail(task)["counts"]["inserted"] == 1
    assert client.post(url).status_code == 409


def preview(action, selection, **kwargs):
    response = client.post(f"{bulk}/preview", json={"action": action, "selection": selection, **kwargs})
    assert response.status_code == 200, response.text
    return response.json()


def execute(snapshot):
    response = client.post(f"{bulk}/{snapshot['id']}/execute")
    assert response.status_code == 200, response.text
    return response.json()


def test_bulk_filter_snapshot_exclusions_state_changes_and_replay():
    for item in ("selected", "excluded", "changed", "ineligible"):
        source(item)
    for item in ("selected", "excluded", "changed"):
        gallery(item)
    snapshot = preview("run_now", {"filters": {"category": "test"}, "excluded": ["excluded"]})
    assert (snapshot["selected"], snapshot["eligible"]) == (3, 2)
    assert [item["id"] for item in snapshot["skipped"]] == ["ineligible"]
    source("new")
    gallery("new")
    assert client.post("/api/v1/sources/changed/run", json={}).status_code == 202
    result = execute(snapshot)
    assert result["applied"] == 1
    assert {item["id"] for item in result["skipped"]} == {"changed", "ineligible"}
    assert execute(snapshot) == result
    with db.connect() as connection:
        assert {row[0] for row in connection.execute("SELECT source_id FROM batch_sources")} == {"changed", "selected"}


def test_catalog_search_matches_entry_links():
    source("plants", name="植物图库", url="详见 https://Gallery.example.org/plants 备用说明")
    source("renamed", name="迁址图库", url="https://old.example.org/start")
    source("other", name="其他图库", url="https://other.example.org/plants")
    with db.connect() as connection:
        connection.execute("""INSERT INTO gallery_sources(source_id,canonical_url,state)
            VALUES('renamed','https://canon.example.org/entry','ready')""")
        connection.execute("INSERT INTO gallery_aliases VALUES('https://canon.example.org/entry','renamed')")

    pasted = client.get("/api/v1/sources", params={"q": "https://gallery.example.org/plants/?utm_source=newsletter"}).json()
    assert [item["id"] for item in pasted["items"]] == ["plants"]
    bare = client.get("/api/v1/sources", params={"q": "gallery.example.org/plants"}).json()
    assert [item["id"] for item in bare["items"]] == ["plants"]
    canonical = client.get("/api/v1/sources", params={"q": "https://canon.example.org/entry/"}).json()
    assert [item["id"] for item in canonical["items"]] == ["renamed"]


def test_bulk_pause_resume_policy_and_manual_batch(monkeypatch):
    monkeypatch.setenv("AGENT_API_KEY", "unused")
    monkeypatch.setenv("AGENT_MAIN_MODEL", "planner")
    monkeypatch.setenv("AGENT_SUB_MODEL", "worker")
    source("gallery")
    gallery("gallery")
    source("candidate", extra_hosts="old.example.org")
    source("manual", access_policy="manual")
    scope = {"ids": ["gallery", "candidate", "manual", "missing"]}
    assert client.post("/api/v1/sources/gallery/run", json={}).status_code == 202
    assert execute(preview("pause", scope))["applied"] == 1
    assert execute(preview("resume", scope))["applied"] == 1
    assert execute(preview("set_policy", {"ids": ["candidate"]}, access_policy="credentials"))["applied"] == 1
    item = client.get("/api/v1/sources", params={"q": "candidate"}).json()["items"][0]
    assert item["extra_hosts"] == "old.example.org"
    assert execute(preview("set_policy", {"ids": ["candidate"]}, hosts_mode="clear"))["applied"] == 1
    result = execute(preview("create_batch", scope, name="Selected candidates", target_images=43))
    assert result["applied"] == 1
    with db.connect() as connection:
        batch_id, = result["batch_ids"]
        batch = connection.execute("SELECT name,target_images FROM batches WHERE id=?", (batch_id,)).fetchone()
        assert tuple(batch) == ("Selected candidates", 43)
        assert connection.execute("SELECT source_id FROM batch_sources WHERE batch_id=?", (batch_id,)).fetchone()[0] == "candidate"
        assert connection.execute("SELECT count(*) FROM batch_sources WHERE source_id='gallery' AND status='queued'").fetchone()[0] == 1


def test_pasted_addresses_insert_duplicates_and_skip_the_agent(monkeypatch):
    from app.errors import BusinessError

    agent = mock_agent(monkeypatch, lambda body: (_ for _ in ()).throw(AssertionError("不应调用 Agent")))
    text = "\nhttps://Fresh.example.org/gallery\nexample.com\nhttps://fresh.example.org/gallery\nnot a url\nhttp://127.0.0.1/local\n"
    response = client.post(f"{imports}/text", json={"text": text})
    assert response.status_code == 202, response.text
    task = response.json()
    assert task["filename"] == "粘贴的来源地址"
    service.execute(task["job_id"], heartbeat=False)
    result = detail(task)
    assert result["counts"] == {"inserted": 2, "filled": 0, "duplicate": 0, "needs_review": 2}
    assert agent.call_count == 0
    stored = {item["name"]: item["url"] for item in client.get("/api/v1/sources").json()["items"]}
    assert stored["fresh.example.org/gallery"] == "https://fresh.example.org/gallery"
    assert stored["example.com"] == "https://example.com/"
    assert {row["raw"] for row in result["items"] if row["status"] == "needs_review"} == {"not a url", "http://127.0.0.1/local"}
    again = client.post(f"{imports}/text", json={"text": "https://fresh.example.org/gallery\nhttps://example.com/"})
    assert again.status_code == 202, again.text
    service.execute(again.json()["job_id"], heartbeat=False)
    assert detail(again.json())["counts"]["duplicate"] == 2
    assert agent.call_count == 0
    with pytest.raises(BusinessError) as raised:
        parsing.parse_pasted_urls("\n".join(f"https://many.example/{index}" for index in range(501)))
    assert raised.value.status_code == 422


def test_pasted_addresses_reject_when_nothing_is_valid():
    response = client.post(f"{imports}/text", json={"text": "hello\nsee https://two.example/ and more"})
    assert response.status_code == 422, response.text
    assert "第 1 行" in response.json()["detail"] and "第 2 行" in response.json()["detail"]
    assert client.get(imports).json()["total"] == 0
