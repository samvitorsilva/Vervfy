import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _service_block(contents: str, kind: str) -> str:
    match = re.search(
        rf"(?ms)^  - type: {re.escape(kind)}\n(.*?)(?=^  - type:|\Z)",
        contents,
    )
    assert match is not None
    return match.group(1)


def test_render_keeps_async_upload_infrastructure_off_the_free_blueprint():
    contents = (ROOT / "render.yaml").read_text(encoding="utf-8")
    api = _service_block(contents, "web")
    services = re.findall(r"(?ms)^  - type: (\w+)\n(.*?)(?=^  - type:|\Z)", contents)

    assert not any(kind == "worker" for kind, _block in services)
    assert not any("name: vervfy-upload-redis" in block for _, block in services)
    assert all("plan: free" in block for _, block in services)
    assert 'key: VERVFY_ASYNC_UPLOADS\n        value: "0"' in api
    assert 'key: VERVFY_UPLOAD_WORKER_ENABLED\n        value: "0"' in api
    assert 'key: VERVFY_UPLOAD_QUEUE_DURABLE\n        value: "0"' in api
    assert 'key: VERVFY_UPLOAD_QUEUE_RECOVERY_READY\n        value: "0"' in api
    assert "VERVFY_UPLOAD_QUEUE_REDIS_URL" not in api
    assert "VERVFY_UPLOAD_WORKER_DATABASE_URL" not in api

def test_existing_free_redis_is_only_a_non_durable_shared_service():
    contents = (ROOT / "render.yaml").read_text(encoding="utf-8")
    keyvalues = re.findall(
        r"(?ms)^  - type: keyvalue\n(.*?)(?=^  - type:|\Z)", contents
    )
    current = next(block for block in keyvalues if "name: vervfy-redis" in block)

    assert "plan: free" in current
    assert "maxmemoryPolicy: allkeys-lru" in current
    assert "persistenceMode:" not in current
    assert "name: vervfy-upload-redis" not in contents
