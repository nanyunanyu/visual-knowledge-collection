"""Offline external adapters for the Compose concurrency acceptance run."""
import io
import json
import time
from urllib.parse import urlsplit

from PIL import Image

from app.collection import sandbox
from app.infrastructure import agent, fetch
from app.vision import service as vision
from app.jobs.celery_app import celery
from app.jobs.repository import before_external_call
from sandbox_runner import executor


def fake_agent(prompt, _model, *, schema):
    before_external_call()
    if schema is agent.DISPATCH_SCHEMA:
        return {"source_order": [row["source_id"] for row in json.loads(prompt.splitlines()[-1])], "summary": "acceptance"}
    raise AssertionError("Unexpected agent action")


def fake_authoring(_prompt, _model, *, entry_url, **_kwargs):
    before_external_call()
    script = (
        "from urllib.parse import urljoin\n"
        "def collect(ctx):\n"
        "    for index in range(40):\n"
        "        yield {'event': 'item', 'image_url': urljoin(ctx['entry_url'], f'/{index}-sample.png'), 'stable_id': str(index)}\n"
        "    yield {'event': 'done', 'next_cursor': '', 'exhausted': True}\n"
    )
    return {
        "status": "ready",
        "strategy_summary": "acceptance script",
        "script_code": script,
        "media_hosts": [urlsplit(entry_url).hostname or ""],
        "notes": "",
    }, {"probe_calls": 1, "test_calls": 1}


def fake_fetch(url, *_args, **_kwargs):
    parsed = urlsplit(url)
    source = int(parsed.hostname.split("-")[1].split(".")[0])
    if parsed.path == "/":
        links = "".join(f'<img src="/{index}-sample.png">' for index in range(40))
        return links.encode(), "text/html", url
    index = int(parsed.path.removesuffix("-sample.png")[1:])
    time.sleep(1.75)
    stream = io.BytesIO()
    image = Image.effect_noise((480, 320), 45).convert("RGB")
    image.putpixel((0, 0), (source, index, 0))
    image.save(stream, format="PNG")
    return stream.getvalue(), "image/png", url


def fake_probe_http(url, **_kwargs):
    return {"url": url, "final_url": url, "status": 200, "content_type": "text/html", "links": [], "html_digest": ""}


def fake_run_script(script_code, *, entry_url, cursor="", max_pages=2, max_items=10, max_events=5000, mode="trial",
                    max_image_bytes=20*1024*1024, headers=None, cookies="", timeout_seconds=90, verify_trial_samples=True):
    return executor.run_collection_script(
        script_code,
        entry_url=entry_url,
        cursor=cursor,
        max_pages=max_pages,
        max_items=max_items,
        max_events=max_events,
        mode=mode,
        max_image_bytes=max_image_bytes,
        headers=headers,
        cookies=cookies,
        timeout_seconds=timeout_seconds,
        verify_trial_samples=False,
    )


def fake_fetch_media(url, **_kwargs):
    blob, mime, final = fake_fetch(url)
    return blob, mime, final


def fake_vision(_context, stage, _settings, _usage, **_kwargs):
    before_external_call()
    if stage == "recognition":
        return {"subject": "数学", "image_type": "示意图", "reason": "acceptance", "relevance": "related"}
    # Hold each slot long enough that four concurrent vision jobs stay visible to the acceptance check.
    time.sleep(3)
    return {"discipline": "数学与自然科学", "subfield": "数学", "image_type": "示意图",
            "knowledge_point": "acceptance", "description": "offline"}


agent._run_codex = fake_agent
agent.run_authoring_agent = fake_authoring
fetch._bounded_fetch = fake_fetch
sandbox.probe_http = fake_probe_http
sandbox.run_script = fake_run_script
sandbox.fetch_media = fake_fetch_media
vision._vision_call = fake_vision
