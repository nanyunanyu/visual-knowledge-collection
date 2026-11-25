import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from urllib.parse import urlsplit

import pytest

from app.collection import gallery as gallery_engine
from app.collection import runs, sandbox, search as search_mod

from test_app import VISION_RELATED, _collector_config, _png_bytes, backend, client, isolated_collector_db
COLLECTION = "https://gallery.example/math"
SECOND = "https://gallery.example/engineering"
ALIAS = "https://gallery.example/redirect"
LICENSE = "https://gallery.example/license"

_TEST_GALLERY_SCRIPT = """
from collections import deque
import json
from urllib.parse import urldefrag, urljoin, urlparse
from app.collection import page as parsing
from app.infrastructure import fetch

def collect(ctx):
    entry = ctx["entry_url"]
    cursor = ctx.get("cursor") or ""
    state = json.loads(cursor) if cursor.startswith("{") else {"pending": [cursor or entry], "visited": []}
    pending = deque(state["pending"])
    visited = set(state["visited"]) | set(ctx.get("completed_urls") or [])
    max_pages = int(ctx.get("max_pages") or 120)
    pages = 0
    scope = {urlparse(entry).hostname or ""}
    while pending and pages < max_pages:
        url = pending.popleft()
        if url in visited:
            continue
        pages += 1
        blob, mime, final = fetch._bounded_fetch(url, scope, 3_000_000, policy="strict", public_only=True)
        visited.update((url, urldefrag(final).url))
        remaining = [u for u in pending if u not in visited]
        page_cursor = json.dumps({"pending": [url, *remaining], "visited": sorted(visited - {url})})
        yield {"event": "page", "url": final, "cursor": page_cursor}
        if mime in {"text/html", "application/xhtml+xml"}:
            links = parsing._Links()
            links.feed(blob.decode("utf-8", "replace"))
            for cand in parsing.select_html_candidates(links, final, hosts=scope):
                yield {"event": "item", "image_url": cand["url"], "page_url": final}
            nxt = parsing.next_page_urls(links.page_links, links.next, final, scope)
            secs = parsing.select_section_pages(links.page_links, final, scope, skip=visited | set(pending), use_agent=False)
            for child in [*nxt, *secs]:
                if child not in visited and child not in pending:
                    pending.append(child)
        elif mime in {"application/json", "application/ld+json", "text/json"}:
            doc = json.loads(blob.decode("utf-8", "replace"))
            entries = doc.get("entries") if isinstance(doc, dict) else None
            if not isinstance(entries, list):
                raise ValueError("JSON 结构已变化")
            for row in entries:
                if isinstance(row, dict) and row.get("image_url"):
                    yield {"event": "item", "image_url": urljoin(final, row["image_url"]), "stable_id": str(row.get("id") or "")}
    rem = [u for u in pending if u not in visited]
    yield {"event": "done", "next_cursor": json.dumps({"pending": rem, "visited": sorted(visited)}) if rem else "", "exhausted": not rem}
"""


def run_in_memory_script(script_code, *, entry_url, cursor="", max_pages=2, max_items=10, **_kwargs):
    ns = {"__builtins__": __builtins__}
    exec(script_code, ns)
    ctx = {
        "entry_url": entry_url,
        "cursor": cursor,
        "max_pages": max_pages,
        "max_items": max_items,
        "mode": _kwargs.get("mode", "collect"),
        "headers": _kwargs.get("headers") or {},
        "cookies": _kwargs.get("cookies") or "",
        "completed_urls": list(_kwargs.get("completed_urls") or []),
        "artifacts_dir": "",
    }
    events = []
    errors = []
    gates = []
    done = None
    count = 0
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
    return {
        "ok": ok,
        "timed_out": False,
        "returncode": 0 if ok else 1,
        "events": events,
        "item_count": count,
        "page_count": sum(1 for ev in events if ev.get("event") == "page"),
        "errors": errors,
        "gates": gates,
        "done": done,
        "trial_checks": [],
        "stdout": "",
        "stderr": errors[0]["message"] if errors else "",
    }


@pytest.fixture
def gallery(isolated_collector_db, monkeypatch):
    monkeypatch.setenv("AGENT_API_KEY", "agent-test-key")
    monkeypatch.setenv("AGENT_MAIN_MODEL", "main-test")
    monkeypatch.setenv("AGENT_SUB_MODEL", "sub-test")
    monkeypatch.setenv("VISION_API_KEY", "vision-test-key")
    monkeypatch.setenv("VISION_MODEL", "vision-test")
    monkeypatch.setattr(search_mod.shutil, "which", lambda name: name)
    monkeypatch.setattr(gallery_engine, "INTERVAL_SECONDS", 0)
    requests = []
    annotation_calls = []
    adapter_calls = []
    pages = {}
    images = {}

    def add_page(url, item_numbers, *, more=None, canonical=None):
        for number in item_numbers:
            if number not in images:
                images[number] = _png_bytes()
        extra = f'<link rel="next" href="{more}">' if more else ""
        extra += f'<link rel="canonical" href="{canonical}">' if canonical else ""
        items = "".join(f'<img src="/assets/{number}.png">' for number in item_numbers)
        pages[url] = (f'<link rel="license" href="{LICENSE}">{extra}{items}'.encode(), "text/html", url)

    def fetch(url, hosts, limit, *, policy, public_only, before_redirect=None, verify_tls=True):
        requests.append(url)
        assert policy == "strict" and public_only
        assert urlsplit(url).hostname in hosts
        if url.endswith("/robots.txt"):
            return b"User-agent: *\nDisallow: /private", "text/plain", url
        if url in pages:
            return pages[url]
        if urlsplit(url).path.startswith("/assets/"):
            index = int(urlsplit(url).path.split("/")[-1].split(".")[0])
            return images[index], "image/png", url
        raise AssertionError(f"Unexpected request: {url}")

    def probe_http(url, *, verify_tls=False, **_kwargs):
        blob, mime, final = backend.infrastructure.fetch._bounded_fetch(
            url, {urlsplit(url).hostname or ""}, 3_000_000, policy="strict", public_only=True, verify_tls=verify_tls
        )
        return {
            "url": url,
            "final_url": final,
            "status": 200,
            "content_type": mime,
            "links": [],
            "html_digest": blob.decode("utf-8", "replace") if mime in {"text/html", "application/xhtml+xml"} else "",
        }

    def fetch_media(url, *, max_bytes=20 * 1024 * 1024, verify_tls=True, **_kwargs):
        return backend.infrastructure.fetch._bounded_fetch(
            url, {urlsplit(url).hostname or ""}, max_bytes, policy="strict", public_only=True, verify_tls=verify_tls
        )

    def run_codex(prompt, model, *, schema):
        if schema == backend.infrastructure.agent.EXPLORE_SCHEMA:
            return {"summary": "", "page_urls": [], "notes": ""}
        evidence = json.loads(prompt.split("\n")[-1])
        if "candidates" in evidence and "kind" not in evidence:
            return {"drop_fragments": [], "strip_suffixes": []}
        return {"kind": evidence["kind"], "entry_url": evidence["entry_url"], "media_hosts": [],
                "id_field": "", "items_path": "", "image_field": "", "next_path": ""}

    def run_authoring_agent(prompt, model, *, entry_url, credentials=None, timeout_seconds=300):
        adapter_calls.append({"entry_url": entry_url})
        return (
            {
                "status": "ready",
                "strategy_summary": "自动嗅探测试脚本",
                "script_code": _TEST_GALLERY_SCRIPT,
                "media_hosts": [urlsplit(entry_url).hostname or ""],
                "notes": "",
            },
            {"probe_calls": 1, "test_calls": 1},
        )

    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", fetch)
    monkeypatch.setattr(sandbox, "probe_http", probe_http)
    monkeypatch.setattr(sandbox, "fetch_media", fetch_media)
    monkeypatch.setattr(sandbox, "run_script", run_in_memory_script)
    monkeypatch.setattr(backend.vision.service, "_vision_call", lambda *args, **kwargs: VISION_RELATED)
    monkeypatch.setattr(backend.infrastructure.agent, "_run_codex", run_codex)
    monkeypatch.setattr(backend.infrastructure.agent, "run_authoring_agent", run_authoring_agent)
    monkeypatch.setattr(backend.vision.service, "_process_vision", lambda record_id, *_args, **_kwargs: annotation_calls.append(record_id))
    return add_page, requests, annotation_calls, adapter_calls, pages, images


def _start_discovery(monkeypatch, urls, *, target=1, target_images=0, prefer_ledger=False):
    candidates = [{"url": url, "origin_url": url, "name": f"集合 {i}"} for i, url in enumerate(urls)]

    def provider(url, key, action, body, *, timeout):
        assert url.endswith("/responses") and body["tools"] == [{"type": "web_search"}]
        return {"output": [
            {"type": "web_search_call", "status": "completed", "action": {"sources": [{"url": url} for url in urls]}},
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps({"candidates": candidates})}]},
        ]}

    monkeypatch.setattr(backend.infrastructure.provider, "_provider_request", provider)
    checked = client.post("/api/config/discovery/search-check")
    assert checked.status_code == 200, checked.text
    response = client.post("/api/batches/discovery", json={
        "discipline": "数学", "target_sources": target, "target_images": target_images, "prefer_ledger": prefer_ledger})
    assert response.status_code == 202, response.text
    return response.json()["id"]


def _detail(batch_id):
    response = client.get(f"/api/batches/{batch_id}/sources")
    assert response.status_code == 200, response.text
    return response.json()


def test_search_requires_real_tool_and_invalidates_on_model_change(gallery, monkeypatch):
    monkeypatch.setattr(backend.infrastructure.provider, "_provider_request", lambda *args, **kwargs: {"output": [
        {"type": "message", "content": [{"type": "output_text", "annotations": [{"type": "url_citation", "url": COLLECTION}]}]},
    ]})
    assert client.post("/api/config/discovery/search-check").status_code == 502
    assert client.post("/api/batches/discovery", json={}).status_code == 409
    _start_discovery(monkeypatch, [COLLECTION])
    monkeypatch.setenv("AGENT_MAIN_MODEL", "different-model")
    assert not client.get("/api/config/discovery").json()["search_verified"]


def _drain_generated_jobs(batch_id):
    from app.jobs import repository, service

    queued = repository.list_jobs(limit=100, offset=0, batch_id=batch_id, kind="vision_auto", status="queued")["items"]
    for job in queued:
        service.execute(job["id"], heartbeat=False)


def test_discovery_skips_tls_verification_only_for_entry_check(gallery, monkeypatch):
    add_page, _, _, _, _, _ = gallery
    add_page(COLLECTION, [1])
    serve = backend.infrastructure.fetch._bounded_fetch
    requests = []

    def fetch(url, *args, verify_tls=True, **kwargs):
        requests.append((url, verify_tls))
        return serve(url, *args, **kwargs)

    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", fetch)
    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    assert _detail(batch_id)["status"] == "completed"
    assert requests[0] == (COLLECTION, False)
    assert ("https://gallery.example/assets/1.png", True) in requests
    assert all(verify for _, verify in requests[1:])


def test_discovery_and_incremental_keep_aliases_quality_and_provenance(gallery, monkeypatch):
    add_page, requests, annotation_calls, adapter_calls, _, images = gallery
    add_page(COLLECTION, [1, 2, 3])
    add_page(ALIAS, [1, 2, 3], canonical=COLLECTION)
    add_page(SECOND, [4, 5, 6])
    batch_id = _start_discovery(monkeypatch, [COLLECTION, ALIAS, SECOND], target=2)
    assert runs.work_once(Event())
    result = _detail(batch_id)
    assert result["status"] == "completed", result
    assert [c["state"] for c in result["discovery"]["candidates"]] == ["succeeded", "duplicate", "succeeded"]
    assert [task["collected_count"] for task in result["sources"]] == [3, 0, 3]
    assert not annotation_calls
    _drain_generated_jobs(batch_id)
    assert len(adapter_calls) == 2 and len(annotation_calls) == 6
    assert requests.count("https://gallery.example/assets/1.png") == 1
    first = result["discovery"]["candidates"][0]["source_id"]
    sources = {source["id"]: source for source in client.get("/api/sources").json()["items"]}
    assert sources[first]["gallery"]["license_url"] == LICENSE
    assert sources[first]["gallery"]["state"] == "ready"
    with backend.db.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM provenance WHERE verified=0").fetchone()[0] == 6

    requests.clear()
    second_batch = _start_discovery(monkeypatch, [COLLECTION + "?utm_campaign=test", ALIAS, SECOND], target=2)
    assert runs.work_once(Event())
    assert all(row["state"] == "duplicate" for row in _detail(second_batch)["discovery"]["candidates"])
    assert not requests

    add_page(COLLECTION, [1, 2, 3, 7, 8])
    images[7] = images[4]  # Duplicate bytes from a different collection.
    run = client.post(f"/api/sources/{first}/run", json={})
    assert run.status_code == 202, run.text
    assert client.post(f"/api/sources/{first}/run", json={}).status_code == 409
    assert runs.work_once(Event())
    incremental = _detail(run.json()["id"])
    assert incremental["status"] == "completed", incremental
    assert incremental["sources"][0]["collected_count"] == 1
    assert incremental["sources"][0]["duplicate_count"] == 1
    assert incremental["vision"]["counts"]["generation_pending"] == 1
    assert not any(url.endswith(("/1.png", "/2.png", "/3.png")) for url in requests)
    _drain_generated_jobs(run.json()["id"])
    assert len(annotation_calls) == 7

    run = client.post(f"/api/sources/{first}/run", json={})
    assert runs.work_once(Event())
    no_change = _detail(run.json()["id"])
    assert no_change["status"] == "no_images"
    assert no_change["sources"][0]["collected_count"] == 0


@pytest.mark.parametrize("use_new_alias", [False, True])
def test_rediscovery_retries_failed_first_collection_using_registered_source(gallery, monkeypatch, use_new_alias):
    add_page, requests, _, adapter_calls, _, _ = gallery
    add_page(COLLECTION, [1, 2])
    monkeypatch.setattr(backend.vision.service, "_vision_call", lambda *args, **kwargs: {"relevance": "unrelated", "subject": "", "reason": "无关"})
    first_batch = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    monkeypatch.setattr(backend.vision.service, "_vision_call", lambda *args, **kwargs: VISION_RELATED)
    first = _detail(first_batch)
    source_id = first["sources"][0]["source_id"]
    assert first["discovery"]["candidates"][0]["state"] == "failed"
    with backend.db.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM gallery_adapters").fetchone()[0] == 0

    add_page(COLLECTION, [1, 2, 3])
    add_page(ALIAS, [1, 2, 3], canonical=COLLECTION)
    found = ALIAS if use_new_alias else COLLECTION
    next_batch = _start_discovery(monkeypatch, [found], prefer_ledger=True)
    assert runs.work_once(Event())
    result = _detail(next_batch)
    assert result["discovery"]["accepted_sources"] == 1
    candidate = result["discovery"]["candidates"][0]
    assert candidate["source_id"] == source_id and candidate["state"] == "succeeded"
    assert "优先从来源台账采集" in candidate["detail"]
    assert len(adapter_calls) == 2
    with backend.db.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM gallery_sources WHERE state!='alias'").fetchone()[0] == 1
        assert [tuple(row) for row in db.execute("SELECT source_id,COUNT(*) FROM provenance GROUP BY source_id")] == [(source_id, 3)]

    requests.clear()
    repeat_batch = _start_discovery(monkeypatch, [found, COLLECTION])
    assert runs.work_once(Event())
    assert all(row["state"] == "duplicate" for row in _detail(repeat_batch)["discovery"]["candidates"])
    assert requests == ([ALIAS] if use_new_alias else [])


def _insert_ledger_source(source_id, url, *, name, disciplines="数学", access_policy="auto", image_types="示意图"):
    now = backend.db.now()
    with backend.db.connect() as db:
        db.execute("""INSERT INTO sources(id,name,url,category,disciplines,image_types,access_policy,created_at,updated_at)
            VALUES(?,?,?,'科学',?,?,?,?,?)""",
                   (source_id, name, url, disciplines, image_types, access_policy, now, now))


def test_discovery_skips_registered_sources_unless_the_ledger_option_is_on(gallery, monkeypatch):
    add_page, requests, _, _, _, _ = gallery
    add_page(COLLECTION, [1, 2])
    monkeypatch.setattr(backend.vision.service, "_vision_call", lambda *args, **kwargs: {"relevance": "unrelated", "subject": "", "reason": "无关"})
    first = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    assert _detail(first)["sources"][0]["status"] == "failed"
    _insert_ledger_source("hint-src", "https://gallery.example/hint-only", name="目录线索")
    monkeypatch.setattr(backend.vision.service, "_vision_call", lambda *args, **kwargs: VISION_RELATED)
    prompts = []
    search = search_mod.search

    def capture(prompt):
        prompts.append(json.loads(prompt.split("\n")[-1]))
        return search(prompt)

    requests.clear()
    blocked = _start_discovery(monkeypatch, [COLLECTION])
    monkeypatch.setattr(search_mod, "search", capture)
    assert runs.work_once(Event())
    candidate = _detail(blocked)["discovery"]["candidates"][0]
    assert candidate["state"] == "duplicate" and "未允许从来源台账" in candidate["detail"]
    assert prompts and prompts[0]["directory_hints"] == []
    assert not requests


def test_ledger_option_still_collects_a_search_hit_outside_the_seed(gallery, monkeypatch):
    add_page, _, _, adapter_calls, _, _ = gallery
    add_page(COLLECTION, [1, 2])
    monkeypatch.setattr(backend.vision.service, "_vision_call", lambda *args, **kwargs: {"relevance": "unrelated", "subject": "", "reason": "无关"})
    first = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    source_id = _detail(first)["sources"][0]["source_id"]
    with backend.db.connect() as db:
        db.execute("UPDATE gallery_sources SET subject='化学'")
        db.execute("UPDATE sources SET disciplines='化学'")
    monkeypatch.setattr(backend.vision.service, "_vision_call", lambda *args, **kwargs: VISION_RELATED)
    add_page(COLLECTION, [1, 2, 3])
    prompts = []
    search = search_mod.search

    def capture(prompt):
        prompts.append(json.loads(prompt.split("\n")[-1]))
        return search(prompt)

    nxt = _start_discovery(monkeypatch, [COLLECTION], prefer_ledger=True)
    monkeypatch.setattr(search_mod, "search", capture)
    assert runs.work_once(Event())
    candidate = _detail(nxt)["discovery"]["candidates"][0]
    assert candidate["source_id"] == source_id and candidate["state"] == "succeeded"
    assert "补做首采" in candidate["detail"]
    assert COLLECTION not in prompts[0]["exclude"]
    assert len(adapter_calls) == 2


def test_prefer_ledger_collects_uncollected_then_ready_galleries_before_search(gallery, monkeypatch):
    add_page, requests, _, adapter_calls, _, _ = gallery
    add_page(SECOND, [3])
    ready_batch = _start_discovery(monkeypatch, [SECOND])
    assert runs.work_once(Event())
    ready_id = _detail(ready_batch)["sources"][0]["source_id"]
    add_page(SECOND, [3, 4])
    fresh, paused, manual, chem = (
        "https://gallery.example/fresh", "https://gallery.example/paused",
        "https://gallery.example/manual", "https://gallery.example/chem")
    add_page(fresh, [1, 2])
    add_page(paused, [5])
    add_page(manual, [6])
    add_page(chem, [7])
    _insert_ledger_source("fresh-src", fresh, name="未入库图库")
    _insert_ledger_source("paused-src", paused, name="暂停图库")
    _insert_ledger_source("manual-src", manual, name="人工图库", access_policy="manual")
    _insert_ledger_source("chem-src", chem, name="化学图库", disciplines="化学")
    with backend.db.connect() as db:
        db.execute("""INSERT INTO gallery_sources(source_id,canonical_url,state,paused,subject)
            VALUES(?,?,'testing',1,'数学')""", ("paused-src", paused))
    calls = []
    search = search_mod.search

    def capture(prompt):
        calls.append(prompt)
        return search(prompt)

    before = len(adapter_calls)
    batch_id = _start_discovery(monkeypatch, ["https://gallery.example/unused"], target=2, prefer_ledger=True)
    monkeypatch.setattr(search_mod, "search", capture)
    assert runs.work_once(Event())
    detail = _detail(batch_id)
    ids = {row["source_id"] for row in detail["sources"]}
    assert calls == [] and detail["discovery"]["accepted_sources"] == 2
    assert [row["source_id"] for row in detail["discovery"]["candidates"]] == ["fresh-src", ready_id]
    assert all("优先从来源台账采集" in row["detail"] for row in detail["discovery"]["candidates"])
    assert {"paused-src", "manual-src", "chem-src"}.isdisjoint(ids)
    assert len(adapter_calls) == before + 1
    assert "https://gallery.example/unused" not in requests


def test_ledger_attempt_limit_continues_with_search(gallery, monkeypatch):
    add_page, requests, _, _, _, _ = gallery
    monkeypatch.setattr(search_mod, "LEDGER_ATTEMPT_LIMIT", 1)
    first, second = "https://gallery.example/a-ledger", "https://gallery.example/b-ledger"
    add_page(first, [1])
    add_page(second, [2])
    add_page(COLLECTION, [3])
    _insert_ledger_source("a-ledger", first, name="A台账", image_types="")
    _insert_ledger_source("b-ledger", second, name="B台账", image_types="")
    calls = []
    search = search_mod.search

    def capture(prompt):
        calls.append(json.loads(prompt.split("\n")[-1]))
        return search(prompt)

    _insert_ledger_source("hint-src", "", name="只有线索", image_types="示意图")
    batch_id = _start_discovery(monkeypatch, [COLLECTION], target=2, prefer_ledger=True)
    monkeypatch.setattr(search_mod, "search", capture)
    assert runs.work_once(Event())
    detail = _detail(batch_id)
    ids = {row["source_id"] for row in detail["sources"]}
    assert "a-ledger" in ids and "b-ledger" not in ids and detail["discovery"]["accepted_sources"] == 2
    assert calls and calls[0]["directory_hints"] == [{"name": "只有线索", "image_types": "示意图"}]
    assert second not in requests


def test_first_scan_follows_the_next_page_of_a_known_image_set(gallery, monkeypatch):
    add_page, requests, _, adapter_calls, _, _ = gallery
    add_page(SECOND, [1, 2, 3])
    _start_discovery(monkeypatch, [SECOND])
    assert runs.work_once(Event())

    next_page = COLLECTION + "?page=2"
    add_page(COLLECTION, [1, 2, 3], more=next_page)
    add_page(next_page, [4, 5])
    first_batch = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    first = _detail(first_batch)
    assert first["sources"][0]["duplicate_count"] == 3
    assert first["sources"][0]["collected_count"] == 2
    assert first["discovery"]["accepted_sources"] == 1
    assert next_page in requests
    assert len(adapter_calls) == 2


@pytest.mark.parametrize("blocked_by", ["paused", "manual", "credentials", "active"])
def test_incomplete_registered_source_respects_automation_controls(gallery, monkeypatch, blocked_by):
    add_page, requests, _, _, _, _ = gallery
    add_page(COLLECTION, [1, 2])
    first_batch = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    source_id = _detail(first_batch)["sources"][0]["source_id"]
    add_page(COLLECTION, [1, 2, 3])
    with backend.db.connect() as db:
        if blocked_by == "paused":
            db.execute("UPDATE gallery_sources SET paused=1 WHERE source_id=?", (source_id,))
        elif blocked_by == "active":
            queued = search_mod._new_batch(db, "现有采集", "")
            search_mod._add_task(db, queued, source_id)
        else:
            db.execute("UPDATE sources SET access_policy=? WHERE id=?", (blocked_by, source_id))

    requests.clear()
    next_batch = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    result = _detail(next_batch)
    assert result["discovery"]["candidates"][0]["state"] == "duplicate"
    assert not result["sources"] and not requests


@pytest.mark.parametrize("mode", ["resolution", "damaged", "unrelated"])
def test_bad_samples_never_publish_adapter(gallery, monkeypatch, mode):
    add_page, _, _, adapter_calls, _, images = gallery
    add_page(COLLECTION, [1, 2, 3, 4, 5] if mode == "unrelated" else [1, 2, 3])
    if mode == "resolution":
        _collector_config(resolution_mode="1080p")
    elif mode == "damaged":
        images[1] = images[2] = images[3] = b"damaged"
    else:
        monkeypatch.setattr(backend.vision.service, "_vision_call", lambda *args, **kwargs: {"relevance": "unrelated", "subject": "", "reason": "无学科内容"})
    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    assert _detail(batch_id)["status"] == "completed_with_errors"
    with backend.db.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM gallery_adapters").fetchone()[0] == 0
        state, detail = db.execute("SELECT state,detail FROM gallery_sources").fetchone()
        assert state == "failed"
        assert not db.execute("SELECT 1 FROM records").fetchone()
    if mode == "unrelated":
        assert "相关性未通过 5 张" in detail


def test_weekly_uses_checkpoints_and_resumes_after_restart(gallery, monkeypatch):
    add_page, requests, _, _, pages, _ = gallery
    second_page = COLLECTION + "?page=2"
    add_page(COLLECTION, [1, 2, 3], more=second_page)
    add_page(second_page, [4])
    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    source_id = _detail(batch_id)["sources"][0]["source_id"]
    when = datetime.now(timezone.utc) + timedelta(days=40)
    assert runs.enqueue_due(when) is None
    assert client.post("/api/config/discovery", json={"weekly_enabled": True}).status_code == 200
    assert client.patch(f"/api/sources/{source_id}/schedule", json={"paused": True}).status_code == 200
    assert runs.enqueue_due(when) is None
    assert client.patch(f"/api/sources/{source_id}/schedule", json={"paused": False}).status_code == 200
    next_batch = runs.enqueue_due(when)
    assert next_batch and runs.enqueue_due(when) is None
    assert runs._take_job()["batch_id"] == next_batch
    backend.db.init_db()
    requests.clear()
    assert runs.work_once(Event())
    assert COLLECTION in requests and second_page in requests
    assert _detail(next_batch)["sources"][0]["collected_count"] == 0
    assert runs.enqueue_due(datetime.now(timezone.utc) + timedelta(days=6)) is None

    pages[COLLECTION] = (b"{}", "application/json", COLLECTION)
    assert runs.work_once(Event(), when=when)
    assert runs.enqueue_due(when) is None
    assert client.get("/api/sources").json()["items"][0]["gallery"]["state"] == "failed"


def test_source_claim_is_atomic_and_normalizes_tracking(gallery, monkeypatch):
    first = _start_discovery(monkeypatch, [COLLECTION])
    second = _start_discovery(monkeypatch, [COLLECTION])
    with ThreadPoolExecutor(max_workers=2) as executor:
        one = executor.submit(search_mod._claim_candidate, first, COLLECTION + "?utm_source=a", COLLECTION, "First", "数学")
        two = executor.submit(search_mod._claim_candidate, second, COLLECTION + "#top", COLLECTION, "Second", "数学")
    assert sum(bool(result.result()[0]) for result in (one, two)) == 1
    with backend.db.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM gallery_sources").fetchone()[0] == 1
    assert search_mod.normalized_url(COLLECTION + "?page=2&utm_source=a") == COLLECTION + "?page=2"


def test_migration_preserves_legacy_ids_and_blocks_private_scope(isolated_collector_db, monkeypatch):
    with backend.db.connect() as db:
        db.execute("DELETE FROM app_settings WHERE key='discovery.backfilled'")
        db.execute("INSERT INTO sources(id,name,url,created_at,updated_at) VALUES(?,?,?,?,?)",
                   ("legacy", "Legacy", COLLECTION, backend.db.now(), backend.db.now()))
        db.execute("INSERT INTO batches(id,name,created_at,status) VALUES(?,?,?,'completed')", ("prior", "Prior", backend.db.now()))
        db.execute("INSERT INTO batch_sources(id,batch_id,source_id,status,updated_at) VALUES(?,?,?,'succeeded',?)",
                   ("prior-task", "prior", "legacy", backend.db.now()))
    backend.db.init_db()
    backend.db.init_db()
    item = client.get("/api/sources").json()["items"][0]
    assert item["id"] == "legacy" and item["gallery"]["state"] == "legacy"
    assert runs.enqueue_due(datetime.now(timezone.utc)) is None
    _collector_config(allow_private_hosts=True)
    monkeypatch.setattr(backend.infrastructure.fetch.socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("127.0.0.1", 443))])
    with pytest.raises(ValueError, match="非公网"):
        backend.infrastructure.fetch._safe_public_host(COLLECTION, {"gallery.example"}, public_only=True)


def test_cross_entry_redirects_merge_to_one_canonical_source(gallery, monkeypatch):
    add_page, _, _, adapter_calls, _, _ = gallery
    add_page(COLLECTION, [1, 2, 3])
    add_page(SECOND, [4, 5, 6], canonical=COLLECTION)
    batch_id = _start_discovery(monkeypatch, [COLLECTION, SECOND], target=2)
    assert runs.work_once(Event())
    result = _detail(batch_id)
    assert result["status"] == "completed", result
    assert [candidate["state"] for candidate in result["discovery"]["candidates"]] == ["succeeded", "duplicate"]
    assert len(result["sources"]) == 2
    assert result["sources"][1]["status"] == "succeeded"
    assert len(adapter_calls) == 1
    with backend.db.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM gallery_adapters").fetchone()[0] == 1


def test_public_fetch_ignores_robots_and_stays_fail_closed_for_scope(gallery, monkeypatch):
    add_page, requests, _, _, _, _ = gallery
    add_page(COLLECTION, [1, 2, 3])
    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    session = gallery_engine.PublicSession(batch_id, Event())
    with pytest.raises(ValueError, match="超出图库适配器允许范围"):
        session.fetch("https://gallery.example/photo.png", {"elsewhere.example"})
    assert not requests

    def disallow(url, hosts, limit, *, policy, public_only, before_redirect=None, verify_tls=True):
        requests.append(url)
        return b"User-agent: *\nDisallow: /private/", "text/plain", url

    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", disallow)
    blob, mime, final = session.fetch("https://gallery.example/private/photo.png", {"gallery.example"})
    assert requests == ["https://gallery.example/private/photo.png"]
    assert b"Disallow" in blob and final.endswith("/private/photo.png") and mime == "text/plain"

    monkeypatch.setattr(backend.infrastructure.fetch.socket, "getaddrinfo", lambda *args, **kwargs: [
        (0, 0, 0, "", ("1.1.1.1", 443)), (0, 0, 0, "", ("127.0.0.1", 443)),
        (0, 0, 0, "", ("2001::1", 443)),
    ])
    host, addresses = backend.infrastructure.fetch._source_destination("https://gallery.example/photo.png", {"gallery.example"}, public_only=True)
    assert host == "gallery.example" and addresses == ("1.1.1.1",)


def test_failed_source_retries_inside_the_same_batch(gallery, monkeypatch):
    add_page, _, _, _, _, _ = gallery
    add_page(COLLECTION, [1, 2, 3, 4, 5])
    monkeypatch.setattr(backend.vision.service, "_vision_call", lambda *_args, **_kwargs: {"relevance": "unrelated", "subject": "", "reason": "无关"})
    from app.jobs import repository, service

    batch_id = _start_discovery(monkeypatch, [COLLECTION])

    def run_queued():
        jobs = repository.list_jobs(limit=10, offset=0, batch_id=batch_id, status="queued")["items"]
        assert len(jobs) == 1
        service.execute(jobs[0]["id"], heartbeat=False)

    run_queued()
    source_id = _detail(batch_id)["sources"][0]["source_id"]
    monkeypatch.setattr(backend.vision.service, "_vision_call", lambda *_args, **_kwargs: VISION_RELATED)

    def refuse_search(*_args, **_kwargs):
        raise AssertionError("重试不应重新搜索")

    monkeypatch.setattr(backend.infrastructure.provider, "_provider_request", refuse_search)
    response = client.post(f"/api/batches/{batch_id}/sources/{source_id}/retry")
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "status": "queued"}
    with backend.db.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 1
        job = db.execute("SELECT retry_only,state FROM gallery_jobs WHERE batch_id=?", (batch_id,)).fetchone()
        assert job["retry_only"] == 0 and job["state"] != "queued"
    queued = repository.list_jobs(limit=10, offset=0, batch_id=batch_id, status="queued")["items"]
    assert [item["kind"] for item in queued] == ["gallery_source"]
    run_queued()
    task = _detail(batch_id)["sources"][0]
    assert task["status"] == "succeeded", task
    assert task["collected_count"] == 5
    with backend.db.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 1
        assert db.execute("SELECT retry_only FROM gallery_jobs WHERE batch_id=?", (batch_id,)).fetchone()[0] == 0


def test_retry_queues_every_failed_source_while_the_batch_is_running(gallery, monkeypatch):
    add_page, _, _, _, _, _ = gallery
    add_page(COLLECTION, [1])
    monkeypatch.setattr(backend.vision.service, "_vision_call", lambda *_args, **_kwargs: {"relevance": "unrelated", "subject": "", "reason": "无关"})
    from app.jobs import repository, service

    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    service.execute(repository.list_jobs(limit=5, offset=0, batch_id=batch_id, status="queued")["items"][0]["id"], heartbeat=False)
    source_id = _detail(batch_id)["sources"][0]["source_id"]
    other_id = "second-failed-source"
    now = backend.db.now()
    with backend.db.connect() as db:
        origin = db.execute("SELECT origin_url,subject,topic FROM gallery_sources WHERE source_id=?", (source_id,)).fetchone()
        db.execute("INSERT INTO sources(id,name,url,created_at,updated_at) VALUES(?,?,?,?,?)",
                   (other_id, "Second gallery", "https://gallery.example/second", now, now))
        db.execute("""INSERT INTO gallery_sources(source_id,canonical_url,origin_url,subject,state,topic)
            VALUES(?,?,?,?,'failed',?)""",
                   (other_id, "https://gallery.example/second", origin["origin_url"], origin["subject"], origin["topic"]))
        db.execute("INSERT INTO batch_sources(id,batch_id,source_id,status,updated_at) VALUES(?,?,?,?,?)",
                   ("bs-second-failed", batch_id, other_id, "failed", now))
        db.execute("UPDATE batch_sources SET status='failed' WHERE batch_id=? AND source_id=?", (batch_id, source_id))
        db.execute("UPDATE gallery_jobs SET state='running' WHERE batch_id=?", (batch_id,))
        db.commit()

    response = client.post(f"/api/batches/{batch_id}/sources/retry", json={"all": True})
    assert response.status_code == 200, response.text
    assert response.json()["queued"] == 2
    assert set(response.json()["source_ids"]) == {source_id, other_id}
    with backend.db.connect() as db:
        job = db.execute("SELECT state,retry_only FROM gallery_jobs WHERE batch_id=?", (batch_id,)).fetchone()
        assert job["state"] == "running" and job["retry_only"] == 0
    queued = repository.list_jobs(limit=10, offset=0, batch_id=batch_id, kind="gallery_source", status="queued")["items"]
    assert {item["source_id"] for item in queued} == {source_id, other_id}


def test_agent_explores_a_gallery_link_when_static_html_has_no_image(gallery, monkeypatch):
    _add_page, requests, _annotations, _adapter_calls, pages, images = gallery
    entry = "https://gallery.example/portal"
    gallery_url = "https://gallery.example/gallery"
    pages[entry] = (b'<a href="/about">\xe5\x85\xb3\xe4\xba\x8e</a><a href="/gallery">\xe5\x9b\xbe\xe5\xba\x93</a>', "text/html", entry)
    pages[gallery_url] = (b'<img src="/assets/9.png">', "text/html", gallery_url)
    images[9] = _png_bytes()

    script = """
from app.collection import page as parsing
from app.infrastructure import fetch
def collect(ctx):
    scope = {"gallery.example"}
    blob, _, final = fetch._bounded_fetch("https://gallery.example/gallery", scope, 3_000_000, policy="strict", public_only=True)
    links = parsing._Links()
    links.feed(blob.decode("utf-8", "replace"))
    for cand in parsing.select_html_candidates(links, final, hosts=scope):
        yield {"event": "item", "image_url": cand["url"]}
    yield {"event": "done", "next_cursor": "", "exhausted": True}
"""

    def author(prompt, _model, *, entry_url, credentials=None, timeout_seconds=300):
        return (
            {"status": "ready", "strategy_summary": "进入图库页", "script_code": script, "media_hosts": ["gallery.example"], "notes": ""},
            {"probe_calls": 2, "test_calls": 1},
        )

    monkeypatch.setattr(backend.infrastructure.agent, "run_authoring_agent", author)
    batch_id = _start_discovery(monkeypatch, [entry])
    assert runs.work_once(Event())
    result = _detail(batch_id)
    assert result["status"] == "completed", result
    assert result["sources"][0]["status"] == "succeeded", result["sources"][0]
    assert result["sources"][0]["collected_count"] == 1
    assert gallery_url in requests and "https://gallery.example/about" not in requests


def test_discovery_stops_when_the_image_target_is_reached(gallery, monkeypatch):
    add_page, requests, _annotations, _adapter_calls, _pages, _images = gallery
    add_page(COLLECTION, [1, 2, 3, 4, 5])
    batch_id = _start_discovery(monkeypatch, [COLLECTION], target_images=1)
    assert runs.work_once(Event())
    result = _detail(batch_id)
    assert result["target_images"] == 1 and result["collected_images"] == 1
    assert result["sources"][0]["collected_count"] == 1
    assert len([url for url in requests if "/assets/" in url]) == 1


def test_rendered_urls_are_collected_when_static_html_has_no_image(gallery, monkeypatch):
    _add_page, _requests, _annotations, adapter_calls, pages, images = gallery
    url = "https://gallery.example/scripted"
    pages[url] = (b"<html><div id='app'></div></html>", "text/html", url)
    images[9] = _png_bytes()
    script = """
def collect(ctx):
    yield {"event": "item", "image_url": "https://gallery.example/assets/9.png"}
    yield {"event": "done", "next_cursor": "", "exhausted": True}
"""

    def author(prompt, _model, *, entry_url, credentials=None, timeout_seconds=300):
        adapter_calls.append({"entry_url": entry_url})
        return (
            {"status": "ready", "strategy_summary": "Playwright 动态渲染", "script_code": script, "media_hosts": ["gallery.example"], "notes": ""},
            {"probe_calls": 1, "test_calls": 1},
        )

    monkeypatch.setattr(backend.infrastructure.agent, "run_authoring_agent", author)
    batch_id = _start_discovery(monkeypatch, [url])
    assert runs.work_once(Event())
    result = _detail(batch_id)
    assert result["status"] == "completed", result
    assert result["sources"][0]["status"] == "succeeded", result["sources"][0]
    assert result["sources"][0]["collected_count"] == 1
    assert len(adapter_calls) == 1


def test_tracking_cleanup_preserves_semantic_query_order():
    assert search_mod.normalized_url(COLLECTION + "?b=2&a=1&utm_source=test") == COLLECTION + "?b=2&a=1"


def test_cancelled_scan_keeps_records_and_resumes_without_redownload(gallery, monkeypatch):
    add_page, requests, _, _, _, _ = gallery
    add_page(COLLECTION, [1, 2, 3])
    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    source_id = _detail(batch_id)["sources"][0]["source_id"]
    add_page(COLLECTION, [1, 2, 3, 4, 5])
    queued = client.post(f"/api/sources/{source_id}/run", json={}).json()["id"]
    collect_script_item = gallery_engine._collect_script_item

    def stop_after_first_new(*args, **kwargs):
        outcome = collect_script_item(*args, **kwargs)
        item = args[2] if len(args) > 2 else kwargs["item"]
        if str(item.get("image_url") or "").endswith("/4.png"):
            assert client.post(f"/api/batches/{queued}/cancel").status_code == 200
        return outcome

    monkeypatch.setattr(gallery_engine, "_collect_script_item", stop_after_first_new)
    assert runs.work_once(Event())
    result = _detail(queued)
    assert result["status"] == "cancelled" and result["sources"][0]["collected_count"] == 1
    monkeypatch.setattr(gallery_engine, "_collect_script_item", collect_script_item)
    requests.clear()
    queued = client.post(f"/api/sources/{source_id}/run", json={}).json()["id"]
    assert runs.work_once(Event())
    assert _detail(queued)["sources"][0]["collected_count"] == 1
    assert not any(url.endswith("/4.png") for url in requests)


def test_json_adapter_replay_stable_ids_and_versions(gallery, monkeypatch):
    _, requests, _, _, pages, images = gallery
    for index in (1, 2, 3, 4):
        images[index] = _png_bytes()

    def json_page(numbers):
        pages[COLLECTION] = (json.dumps({"entries": [
            {"id": str(index if index != 4 else 3), "image_url": f"/assets/{index}.png"} for index in numbers
        ]}).encode(), "application/json", COLLECTION)

    json_page((1, 2, 3))
    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    assert _detail(batch_id)["status"] == "completed"
    source_id = _detail(batch_id)["sources"][0]["source_id"]
    json_page((1, 2, 4))
    requests.clear()
    queued = client.post(f"/api/sources/{source_id}/run", json={}).json()["id"]
    assert runs.work_once(Event())
    assert _detail(queued)["sources"][0]["collected_count"] == 0
    assert not any("/assets/" in url for url in requests)
    queued = client.post(f"/api/sources/{source_id}/run", json={"revalidate": True, "discipline": "数学"}).json()["id"]
    assert runs.work_once(Event())
    assert _detail(queued)["status"] == "no_images"
    with backend.db.connect() as db:
        assert [row[0] for row in db.execute("SELECT version FROM gallery_adapters ORDER BY version")] == [1, 2]


def test_exploration_can_pass_twenty_and_exhausts_after_three_empty_rounds(gallery, monkeypatch):
    urls = [f"https://gallery.example/collection-{i}" for i in range(22)]
    batch_id = _start_discovery(monkeypatch, urls, target=1001)
    prompts = []
    collected = []

    def search_page(prompt):
        prompts.append(prompt)
        page = urls[:20] if len(prompts) == 1 else urls[20:]
        return search_mod.SearchResult({url: url for url in page}, [{"url": url, "origin_url": url} for url in page])

    def complete_candidate(batch_id, source_id, *_):
        collected.append(source_id)
        backend.config._event(batch_id, source_id, "complete", "succeeded")
        with backend.db.connect() as db:
            db.execute("UPDATE gallery_candidates SET state='succeeded' WHERE batch_id=? AND source_id=?", (batch_id, source_id))
        return True

    monkeypatch.setattr(search_mod, "search", search_page)
    monkeypatch.setattr(gallery_engine, "_run_source", complete_candidate)
    assert runs.work_once(Event())
    detail = _detail(batch_id)["discovery"]
    assert detail["candidate_total"] == detail["accepted_sources"] == len(set(collected)) == 22
    assert detail["search_rounds"] == len(prompts) == 5 and detail["empty_rounds"] == 3
    assert "连续 3 轮没有新候选" in detail["detail"] and "目标 1001 个" in detail["detail"]
    assert urls[0] in prompts[1] and "知识点" in prompts[0]


def test_restart_recovers_claimed_candidate_without_searching_again(gallery, monkeypatch):
    add_page, _, _, adapter_calls, _, _ = gallery
    add_page(COLLECTION, [1, 2, 3])
    add_page(SECOND, [4, 5, 6])
    batch_id = _start_discovery(monkeypatch, [COLLECTION, SECOND], target=2)
    assert runs._take_job()["batch_id"] == batch_id
    source_id, _ = search_mod._claim_candidate(batch_id, COLLECTION, COLLECTION, "几何图集", "数学", "直角三角形")
    candidates = [(url, url, "几何图集", "数学") for url in [COLLECTION, SECOND]]
    with backend.db.connect() as db:
        db.execute("UPDATE gallery_jobs SET search_page=? WHERE batch_id=?", (json.dumps(candidates), batch_id))
    backend.db.init_db()
    monkeypatch.setattr(search_mod, "search", lambda _: pytest.fail("已保存的搜索页可达到目标，无需重新搜索"))
    assert runs.work_once(Event())
    assert len(adapter_calls) == 2
    detail = _detail(batch_id)
    assert detail["status"] == "completed" and detail["discovery"]["accepted_sources"] == 2
    assert detail["discovery"]["search_rounds"] == 1
    assert any(task["source_id"] == source_id and task["collected_count"] == 3 for task in detail["sources"])


def test_collection_and_incremental_skip_unrelated_images_before_writing_records(gallery, monkeypatch):
    add_page, _, annotation_calls, adapter_calls, _, images = gallery
    next_page = COLLECTION + "?page=2"
    unrelated = {**VISION_RELATED, "relevance": "unrelated", "reason": "只有宣传口号和插画"}
    cases = []
    add_page(COLLECTION, [1, 2, 3], more=next_page)
    add_page(next_page, [4, 5])

    def screen(blob, context, settings, *, stage):
        cases.append((context, stage))
        return unrelated if blob in {images.get(4), images.get(6)} else VISION_RELATED

    monkeypatch.setattr(backend.vision.service, "_screen_image", screen)
    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    with backend.db.connect() as db:
        db.execute("UPDATE gallery_jobs SET topic='坐标系' WHERE batch_id=?", (batch_id,))
    assert runs.work_once(Event())
    detail = _detail(batch_id)
    source_id = detail["sources"][0]["source_id"]
    _drain_generated_jobs(batch_id)
    assert detail["sources"][0]["collected_count"] == 4 and len(annotation_calls) == 4
    assert all(context["topic"] == "坐标系" for context, _ in cases)
    assert len([1 for _, stage in cases if stage == "recognition_sample"]) == 5
    assert len([1 for _, stage in cases if stage == "recognition_screen"]) == 0
    assert len(adapter_calls) == 1

    add_page(next_page, [4, 5, 6, 7])
    run = client.post(f"/api/sources/{source_id}/run", json={}).json()["id"]
    assert runs.work_once(Event())
    _drain_generated_jobs(run)
    assert _detail(run)["sources"][0]["collected_count"] == 1 and len(annotation_calls) == 5
    assert len(adapter_calls) == 1
    with backend.db.connect() as db:
        assert {row[0] for row in db.execute("SELECT file FROM records")} == {f"{i}.png" for i in [1, 2, 3, 5, 7]}
        assert db.execute("SELECT COUNT(*) FROM image_observations WHERE outcome='unrelated'").fetchone()[0] == 2


def test_agent_image_select_uses_only_observed_suffixes_and_collection_skips_thumbs(gallery, monkeypatch):
    _, requests, _, _, pages, _ = gallery
    entry = "https://gallery.example/plates"
    html = """<img alt="甲" src="/plates/a_thumb.jpg"><img alt="乙" src="/plates/b_thumb.jpg">
        <img alt="丙" src="/plates/c.jpg"><img alt="丁" src="/plates/series-1a.jpg">
        <img alt="戊" src="/plates/series-1b.jpg">"""
    pages[entry] = (html.encode(), "text/html", entry)
    for name in ("a.jpg", "b.jpg", "c.jpg", "series-1a.jpg", "series-1b.jpg"):
        pages[f"https://gallery.example/plates/{name}"] = (_png_bytes(), "image/png", f"https://gallery.example/plates/{name}")

    thumb_free_script = """
import re
from urllib.parse import urlparse
from app.collection import page as parsing
from app.infrastructure import fetch

def collect(ctx):
    entry = ctx["entry_url"]
    scope = {urlparse(entry).hostname or ""}
    blob, _mime, final = fetch._bounded_fetch(entry, scope, 3_000_000, policy="strict", public_only=True)
    yield {"event": "page", "url": final, "cursor": ""}
    links = parsing._Links()
    links.feed(blob.decode("utf-8", "replace"))
    for cand in parsing.select_html_candidates(links, final, hosts=scope):
        clean_url = re.sub(r"_thumb(?=\\.[^.]+$)", "", cand["url"])
        yield {"event": "item", "image_url": clean_url, "page_url": final}
    yield {"event": "done", "next_cursor": "", "exhausted": True}
"""

    def author(prompt, _model, *, entry_url, credentials=None, timeout_seconds=300):
        sandbox.probe_http(entry_url)
        return (
            {
                "status": "ready",
                "strategy_summary": "剥离 _thumb 后缀采集原图",
                "script_code": thumb_free_script,
                "media_hosts": ["gallery.example"],
                "notes": "",
            },
            {"probe_calls": 1, "test_calls": 1},
        )

    monkeypatch.setattr(backend.infrastructure.agent, "run_authoring_agent", author)
    batch_id = _start_discovery(monkeypatch, [entry])
    assert runs.work_once(Event())
    detail = _detail(batch_id)
    assert detail["status"] == "completed", detail
    assert not any("_thumb" in url for url in requests)
    assert {f"{entry}/series-1{variant}.jpg" for variant in "ab"} <= set(requests)
    assert {f"{entry}/{letter}.jpg" for letter in "abc"} <= set(requests)


def test_resume_cancelled_discovery_keeps_failures_and_search_progress(gallery, monkeypatch):
    add_page, requests, _, _, _, _ = gallery
    paused = "https://gallery.example/paused"
    resumed = "https://gallery.example/resumed"
    add_page(paused, [1, 2, 3])
    add_page(resumed, [4, 5, 6])
    batch_id = _start_discovery(monkeypatch, [COLLECTION], target=2)
    saved = [[resumed, resumed, "续搜", "数学"]]
    now = backend.db.now()
    with backend.db.connect() as db:
        db.lock("test")
        db.execute("UPDATE batches SET status='cancelled' WHERE id=?", (batch_id,))
        db.execute("""UPDATE gallery_jobs SET state='cancelled', search_rounds=2, empty_rounds=1, search_page=?
            WHERE batch_id=?""", (json.dumps(saved), batch_id))
        db.execute("INSERT INTO sources(id,name,url,created_at,updated_at) VALUES(?,?,?,?,?)",
                   ("failed-src", "失败图库", "https://failed.example/page", now, now))
        db.execute("INSERT INTO gallery_sources(source_id,canonical_url,state,detail,subject) VALUES(?,?,?,?,?)",
                   ("failed-src", "https://failed.example/page", "failed", "样本不足", "数学"))
        db.execute("""INSERT INTO gallery_candidates(batch_id,url,origin_url,source_id,state,detail)
            VALUES(?,?,?,?,?,?)""", (batch_id, "https://failed.example/page", "https://failed.example/page",
                                      "failed-src", "failed", "样本不足"))
        db.execute("""INSERT INTO batch_sources(id,batch_id,source_id,status,stage,error,updated_at)
            VALUES(?,?,?,?,?,?,?)""", ("bs-failed", batch_id, "failed-src", "failed", "failed", "样本不足", now))
        db.execute("INSERT INTO sources(id,name,url,created_at,updated_at) VALUES(?,?,?,?,?)",
                   ("paused-src", "暂停图库", paused, now, now))
        db.execute("""INSERT INTO gallery_sources(source_id,canonical_url,state,detail,subject,adapter_version,cursor)
            VALUES(?,?,?,?,?,?,?)""", ("paused-src", paused, "failed", "验证已取消，可重新验证", "数学", 0, ""))
        db.execute("""INSERT INTO gallery_candidates(batch_id,url,origin_url,source_id,state,detail)
            VALUES(?,?,?,?,?,?)""", (batch_id, paused, paused, "paused-src", "cancelled", "用户取消来源任务"))
        db.execute("INSERT INTO batch_sources(id,batch_id,source_id,status,updated_at) VALUES(?,?,?,?,?)",
                   ("bs-paused", batch_id, "paused-src", "cancelled", now))
        db.execute("INSERT INTO sources(id,name,url,created_at,updated_at) VALUES(?,?,?,?,?)",
                   ("cursor-src", "断点图库", resumed, now, now))
        db.execute("""INSERT INTO gallery_sources(source_id,canonical_url,state,detail,subject,adapter_version,cursor)
            VALUES(?,?,?,?,?,?,?)""", ("cursor-src", resumed, "failed", "来源任务中断", "数学", 1, '["https://gallery.example/resumed"]'))
        db.execute("""INSERT INTO gallery_candidates(batch_id,url,origin_url,source_id,state,detail)
            VALUES(?,?,?,?,?,?)""", (batch_id, resumed, resumed, "cursor-src", "cancelled", "用户取消来源任务"))
        db.execute("INSERT INTO batch_sources(id,batch_id,source_id,status,progress,updated_at) VALUES(?,?,?,?,?,?)",
                   ("bs-cursor", batch_id, "cursor-src", "cancelled", 60, now))
        assert runs.resume_cancelled_batch(db, batch_id) == "gallery"
        job = db.execute("SELECT state,search_rounds,empty_rounds,search_page FROM gallery_jobs WHERE batch_id=?", (batch_id,)).fetchone()
        assert (job["state"], job["search_rounds"], job["empty_rounds"]) == ("queued", 2, 1)
        assert json.loads(job["search_page"])[0][0] == resumed
        assert tuple(db.execute("SELECT status,error FROM batch_sources WHERE source_id='failed-src'").fetchone()) == ("failed", "样本不足")
        assert tuple(db.execute("SELECT state,detail FROM gallery_candidates WHERE source_id='failed-src'").fetchone()) == ("failed", "样本不足")
        assert db.execute("SELECT state FROM gallery_sources WHERE source_id='paused-src'").fetchone()[0] == "testing"
        assert tuple(db.execute("SELECT state,detail FROM gallery_candidates WHERE source_id='paused-src'").fetchone()) == ("testing", "")
        assert tuple(db.execute("SELECT state,cursor FROM gallery_sources WHERE source_id='cursor-src'").fetchone()) == ("ready", '["https://gallery.example/resumed"]')
        assert db.execute("SELECT state FROM gallery_candidates WHERE source_id='cursor-src'").fetchone()[0] == "collecting"
        assert tuple(db.execute("SELECT status,progress FROM batch_sources WHERE source_id='cursor-src'").fetchone()) == ("queued", 0)
        db.execute("DELETE FROM gallery_candidates WHERE source_id='cursor-src'")
        db.execute("DELETE FROM batch_sources WHERE source_id='cursor-src'")
        db.execute("DELETE FROM gallery_sources WHERE source_id='cursor-src'")
        db.execute("DELETE FROM sources WHERE id='cursor-src'")
        db.commit()
    for _ in range(4):
        runs.work_once(Event())
        if _detail(batch_id)["status"] not in {"queued", "running"}:
            break
    assert not any("failed.example" in url for url in requests)
    statuses = {task["source_id"]: task["status"] for task in _detail(batch_id)["sources"]}
    assert statuses["failed-src"] == "failed"


def _with_anchor(pages, url, href, text):
    html, mime, final = pages[url]
    pages[url] = (f'<a href="{href}">{text}</a>'.encode() + html, mime, final)


def test_incremental_opens_a_column_saved_adapter_did_not_include(gallery, monkeypatch):
    add_page, requests, _, _, pages, _ = gallery
    section = "https://gallery.example/atlas"
    plates = "https://gallery.example/plates"
    add_page(COLLECTION, [1, 2])
    add_page(section, [3])
    _with_anchor(pages, COLLECTION, "/atlas", "图库")
    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    source_id = _detail(batch_id)["sources"][0]["source_id"]
    assert section in requests
    add_page(plates, [4])
    _with_anchor(pages, COLLECTION, "/plates", "专辑")
    requests.clear()
    run = client.post(f"/api/sources/{source_id}/run", json={})
    assert run.status_code == 202, run.text
    assert runs.work_once(Event())
    incremental = _detail(run.json()["id"])
    assert plates in requests
    assert incremental["sources"][0]["collected_count"] == 1
    assert incremental["status"] == "completed"


def test_entry_with_images_still_opens_the_chosen_section(gallery, monkeypatch):
    add_page, requests, _, _, pages, _ = gallery
    section = "https://gallery.example/atlas"
    add_page(COLLECTION, [1, 2])
    add_page(section, [3])
    _with_anchor(pages, COLLECTION, "/atlas", "图库")
    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    detail = _detail(batch_id)
    assert section in requests
    assert detail["sources"][0]["collected_count"] == 3
    assert detail["sources"][0]["status"] == "succeeded"


def test_next_pages_continue_past_the_old_three_page_cap(gallery, monkeypatch):
    add_page, requests, _, _, _, _ = gallery
    urls = [COLLECTION] + [f"{COLLECTION}?page={index}" for index in range(2, 6)]
    for index, url in enumerate(urls):
        add_page(url, [index + 1], more=urls[index + 1] if index + 1 < len(urls) else None)
    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    task = _detail(batch_id)["sources"][0]
    assert task["collected_count"] == 5
    assert task["status"] == "succeeded"
    assert urls[4] in requests


def test_visible_next_link_is_followed_without_rel_next(gallery, monkeypatch):
    add_page, requests, _, _, pages, _ = gallery
    nxt = COLLECTION + "?page=2"
    add_page(COLLECTION, [1])
    add_page(nxt, [2])
    _with_anchor(pages, COLLECTION, "?page=2", "下一页")
    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    assert nxt in requests
    assert _detail(batch_id)["sources"][0]["collected_count"] == 2


def test_unrelated_images_do_not_skip_a_later_section(gallery, monkeypatch):
    add_page, requests, _, _, pages, images = gallery
    section = "https://gallery.example/atlas"
    add_page(COLLECTION, [1, 2, 3, 4, 5])
    add_page(section, [6])
    _with_anchor(pages, COLLECTION, "/atlas", "图库")

    def screen(blob, _context, _settings, *, stage):
        if blob == images[6]:
            return VISION_RELATED
        return {**VISION_RELATED, "relevance": "unrelated", "reason": "首页装饰图", "subject": "", "image_type": ""}

    monkeypatch.setattr(backend.vision.service, "_screen_image", screen)
    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    task = _detail(batch_id)["sources"][0]
    assert section in requests
    assert task["collected_count"] == 1
    assert task["status"] == "succeeded", task["error"]


def test_failed_agent_falls_back_to_a_visible_section_word(gallery, monkeypatch):
    add_page, requests, _, _, pages, _ = gallery
    section = "https://gallery.example/atlas"
    add_page(COLLECTION, [1])
    add_page(section, [2])
    _with_anchor(pages, COLLECTION, "/atlas", "图库")
    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    assert section in requests
    assert _detail(batch_id)["sources"][0]["collected_count"] == 2


def test_gallery_checkpoint_and_resume_do_not_rescan_finished_pages(gallery, monkeypatch):
    from app.jobs import repository, service

    def run_queued_discovery(batch_id):
        queued = repository.list_jobs(limit=2, offset=0, batch_id=batch_id, kind="gallery_discovery", status="queued")["items"]
        assert len(queued) == 1
        service.execute(queued[0]["id"], heartbeat=False)

    add_page, requests, _, _, _, _ = gallery
    page2 = COLLECTION + "?page=2"
    page3 = COLLECTION + "?page=3"
    add_page(COLLECTION, [1, 2], more=page2)
    add_page(page2, [3, 4], more=page3)
    add_page(page3, [5])
    monkeypatch.setattr(gallery_engine, "MAX_GALLERY_PAGES_PER_RUN", 2)
    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    run_queued_discovery(batch_id)
    first = _detail(batch_id)
    assert first["status"] == "partial"
    assert first["discovery"]["accepted_sources"] == 1
    assert first["discovery"]["candidates"][0]["state"] == "partial"
    source_id = first["sources"][0]["source_id"]
    assert first["collected_images"] == 4
    requests.clear()
    retry = client.post(f"/api/v1/batches/{batch_id}/sources/{source_id}/retry")
    assert retry.status_code == 202, retry.text
    queued = repository.list_jobs(limit=2, offset=0, batch_id=batch_id, kind="gallery_source", status="queued")["items"]
    assert len(queued) == 1
    service.execute(queued[0]["id"], heartbeat=False)
    result = _detail(batch_id)
    assert result["status"] == "completed"
    assert result["collected_images"] == 5
    assert page3 in requests and page2 not in requests and COLLECTION not in requests
    with backend.db.connect() as db:
        assert db.execute("SELECT cursor FROM gallery_sources WHERE source_id=?", (source_id,)).fetchone()[0] == ""


def test_incremental_rebuilds_legacy_static_rule_once_then_reports_no_images(gallery, monkeypatch):
    add_page, requests, _, _, pages, _ = gallery
    add_page(COLLECTION, [1])
    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    source_id = _detail(batch_id)["sources"][0]["source_id"]
    with backend.db.connect() as db:
        rule = json.loads(db.execute("SELECT rule FROM gallery_adapters WHERE source_id=?", (source_id,)).fetchone()[0])
        rule["image_urls"] = ["https://gallery.example/assets/1.png"]
        db.execute("UPDATE gallery_adapters SET kind='declarative',rule=? WHERE source_id=?", (json.dumps(rule), source_id))
    section = "https://gallery.example/nested/gallery"
    page2 = section + "?page=2"
    add_page(section, [2, 3], more=page2)
    add_page(page2, [4, 5])
    pages[COLLECTION] = (f'<a href="{section}">Gallery</a>'.encode(), "text/html", COLLECTION)
    validation_calls = []
    original_validate = gallery_engine._validate_gallery

    def validate(*args, **kwargs):
        validation_calls.append(1)
        return original_validate(*args, **kwargs)

    monkeypatch.setattr(gallery_engine, "_validate_gallery", validate)
    run = client.post(f"/api/v1/sources/{source_id}/run", json={})
    assert run.status_code == 202, run.text
    assert runs.work_once(Event())
    assert _detail(run.json()["id"])["collected_images"] == 4
    assert page2 in requests and validation_calls == [1]
    run = client.post(f"/api/v1/sources/{source_id}/run", json={})
    assert runs.work_once(Event())
    unchanged = _detail(run.json()["id"])
    assert unchanged["status"] == unchanged["sources"][0]["status"] == "no_images"
    assert validation_calls == [1]


def test_incremental_fails_if_replacement_adapter_still_does_not_match(gallery, monkeypatch):
    add_page, _, _, _, _, _ = gallery
    add_page(COLLECTION, [1, 2])
    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    source_id = _detail(batch_id)["sources"][0]["source_id"]
    attempts = []
    repairs = []

    def bad_collect(*_args, **_kwargs):
        attempts.append(1)
        raise gallery_engine.AdapterChanged("图库结构变更")

    def repair(*_args, **_kwargs):
        repairs.append(1)
        return source_id

    monkeypatch.setattr(gallery_engine, "_collect_gallery", bad_collect)
    monkeypatch.setattr(gallery_engine, "_validate_gallery", repair)
    run = client.post(f"/api/v1/sources/{source_id}/run", json={})
    assert runs.work_once(Event())
    result = _detail(run.json()["id"])
    assert result["status"] == "completed_with_errors"
    assert result["sources"][0]["status"] == "failed"
    assert len(attempts) == 2 and len(repairs) == 1


def test_gallery_does_not_complete_a_page_with_a_temporary_media_failure(gallery, monkeypatch):
    add_page, requests, _, _, _, _ = gallery
    page2 = COLLECTION + "?page=2"
    add_page(COLLECTION, [1, 2], more=page2)
    add_page(page2, [3])
    failing_url = "https://gallery.example/assets/2.png"
    original_fetch = backend.infrastructure.fetch._bounded_fetch
    media_failures = {"count": 0}

    def temporarily_unavailable(url, *args, **kwargs):
        if url == failing_url and media_failures["count"] < 4:
            media_failures["count"] += 1
            requests.append(url)
            raise ConnectionResetError("temporary media failure")
        return original_fetch(url, *args, **kwargs)

    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", temporarily_unavailable)
    batch_id = _start_discovery(monkeypatch, [COLLECTION])
    assert runs.work_once(Event())
    partial = _detail(batch_id)
    source_id = partial["sources"][0]["source_id"]
    assert partial["status"] == "partial" and partial["collected_images"] == 2
    assert requests.count(failing_url) == 4
    monkeypatch.setattr(backend.infrastructure.fetch, "_bounded_fetch", original_fetch)
    requests.clear()
    run = client.post(f"/api/v1/sources/{source_id}/run", json={})
    assert run.status_code == 202, run.text
    assert runs.work_once(Event())
    result = _detail(run.json()["id"])
    assert result["status"] == "completed" and result["collected_images"] == 1
    assert page2 not in requests and failing_url in requests


def test_gallery_follows_nested_index_and_numbered_detail_pages(gallery, monkeypatch):
    add_page, requests, _, _, pages, _ = gallery
    root = "https://gallery.example/"
    section = root + "GENERAL.html"
    index = root + "CELLHTML/CELLIDX.html"
    first = root + "CELLHTML/CELL001.html"
    second = root + "CELLHTML/CELL002.html"
    pages[root] = (b'<a href="GENERAL.html"><img src="menu.gif" alt="Image archive"></a>', "text/html", root)
    pages[section] = (b'<a href="CELLHTML/CELLIDX.html">Cell structures</a>', "text/html", section)
    pages[index] = (b'<a href="CELL001.html">First example</a><a href="CELL002.html">Second example</a>', "text/html", index)
    add_page(first, [1])
    add_page(second, [2])
    batch_id = _start_discovery(monkeypatch, [root])
    assert runs.work_once(Event())
    detail = _detail(batch_id)
    assert detail["status"] == "completed" and detail["collected_images"] == 2
    assert {section, index, first, second} <= set(requests)
