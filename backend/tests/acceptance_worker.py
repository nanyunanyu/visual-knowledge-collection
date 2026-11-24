"""Offline external adapters for the Compose concurrency acceptance run."""
import io
import json
import time
from urllib.parse import urlsplit

from PIL import Image

from app.infrastructure import agent, fetch
from app.vision import service as vision
from app.jobs.celery_app import celery
from app.jobs.repository import before_external_call


def fake_agent(prompt, _model, *, schema):
    before_external_call()
    if schema is agent.DISPATCH_SCHEMA:
        return {"source_order": [row["source_id"] for row in json.loads(prompt.splitlines()[-1])], "summary": "acceptance"}
    raise AssertionError("Unexpected agent action")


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


def fake_vision(_context, stage, _settings, _usage, **_kwargs):
    before_external_call()
    if stage == "recognition":
        return {"subject": "数学", "image_type": "示意图", "reason": "acceptance", "relevance": "related"}
    # Hold each slot long enough that four concurrent vision jobs stay visible to the acceptance check.
    time.sleep(3)
    return {"discipline": "数学与自然科学", "subfield": "数学", "image_type": "示意图",
            "knowledge_point": "acceptance", "description": "offline"}


agent._run_codex = fake_agent
fetch._bounded_fetch = fake_fetch
vision._vision_call = fake_vision
