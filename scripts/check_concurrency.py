"""Exercise the disposable acceptance stack with 20 concurrent API clients."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import httpx

from app import db
from app.infrastructure.database import database_url


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:28080")
    args = parser.parse_args()
    if database_url().database != "visual_knowledge_acceptance":
        raise RuntimeError("Use the dedicated acceptance database")
    endpoint = args.base_url.rstrip("/") + "/api/v1"
    with db.connect() as connection:
        prefix = uuid4().hex[:10]
        sources = [f"acceptance-source-{prefix}-{i}" for i in range(4)]
        connection.executemany("INSERT INTO sources(id,name,url,created_at,updated_at) VALUES(?,?,?,?,?)",
                               [(key, key, f"https://acceptance-{i}.example/", db.now(), db.now())
                                for i, key in enumerate(sources)])
    with httpx.Client(base_url=endpoint, timeout=15, trust_env=False) as client:
        for key in sources:
            response = client.post("/batches", json={"kind": "manual", "source_ids": [key]})
            response.raise_for_status()

    # Wait for each collection slot and both vision slots to become active.
    with httpx.Client(base_url=endpoint, timeout=15, trust_env=False) as client:
        for _ in range(60):
            with db.connect() as connection:
                collectors = connection.execute("SELECT count(*) FROM jobs WHERE kind='manual_dispatch' AND status='running'").fetchone()[0]
                vision = connection.execute("SELECT count(*) FROM jobs WHERE kind='vision_auto' AND status='running'").fetchone()[0]
            if collectors == 4 and vision == 2:
                break
            sleep(0.5)
        else:
            raise RuntimeError(f"Expected 4 collection and 2 vision jobs, got {collectors} and {vision}")
        before = client.get("/dashboard").json()["records"]
        record_ids = [row["id"] for row in client.get("/records").json()["items"]]
        assert record_ids
    start = monotonic()
    end = start + 60

    def drive(index):
        with httpx.Client(base_url=endpoint, timeout=15, trust_env=False) as client:
            counts = Counter()
            timings = []
            while monotonic() < end:
                tick = monotonic()
                if index in (0, 1):
                    record_id = record_ids[index % len(record_ids)]
                    response = client.patch(f"/records/{record_id}", json={"discipline": "数学", "subfield": "数学", "image_type": "示意图",
                        "knowledge_point": "人工标注", "description": f"human-{index} " + "并发验收检查人工标注优先保留。" * 4})
                else:
                    response = client.get(("/records", "/dashboard", "/jobs/summary")[index % 3])
                if response.is_error:
                    raise RuntimeError(f"{response.status_code} {response.request.url}: {response.text[:500]}")
                counts[response.request.method] += 1
                timings.append((monotonic() - tick) * 1000)
                sleep(0.1)
            return counts, timings

    with ThreadPoolExecutor(20) as pool:
        results = list(pool.map(drive, range(20)))
    methods = sum((result[0] for result in results), Counter())
    timings = sorted(ms for _, measures in results for ms in measures)
    with httpx.Client(base_url=endpoint, timeout=15, trust_env=False) as client:
        after = client.get("/dashboard").json()["records"]
        record = client.get(f"/records/{record_ids[0]}").json()
        assert record["description"].startswith("human-")
    assert after > before, (before, after)
    print({"seconds": round(monotonic() - start, 2), "requests": sum(methods.values()), "methods": dict(methods),
           "p95_ms": round(timings[int(len(timings) * 0.95)], 1), "records_before": before, "records_after": after})


if __name__ == "__main__":
    main()
