"""The image blob store behind a parked call (ADR-0015, SEM-169)."""

import base64
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa

from semula import canonical, schema
from semula.config import Settings
from semula.db import Database
from semula.scope import Scope
from semula.service import Service
from tests.integration.conftest import make_client, parked
from tests.support.db import fresh_database_url

pytestmark = pytest.mark.integration


def shot(data: bytes, part: int = 1) -> canonical.ImagePart:
    return canonical.ImagePart(0, part, "image/png", data)


def make(tmp_path: Path, **settings: object) -> Service:
    return Service(Database(fresh_database_url(tmp_path)), Settings(data_dir=tmp_path, **settings))  # type: ignore[arg-type]


def req(text: str) -> canonical.CanonicalRequest:
    return canonical.from_openai({"messages": [{"role": "user", "content": text}]})


def blobs(service: Service) -> int:
    return len(service.db.rows(sa.select(schema.image_blob.c.sha256)))


def test_a_parked_call_keeps_its_images_once_by_hash(tmp_path: Path) -> None:
    service = make(tmp_path)
    service.open_pending(req("a"), "default", [shot(b"one"), shot(b"one", 2)])
    service.open_pending(req("b"), "default", [shot(b"one")])
    assert blobs(service) == 1
    assert service.get_image(shot(b"one").sha256) == {
        "media_type": "image/png",
        "size": 3,
        "data": b"one",
    }


def test_the_parked_call_keeps_hashes_and_places_not_bytes(tmp_path: Path) -> None:
    service = make(tmp_path)
    pid = service.open_pending(req("a"), "default", [shot(b"one")])
    row = service.db.one(sa.select(schema.pending.c.images, schema.pending.c.canonical_request))
    assert row is not None
    assert shot(b"one").sha256 in row["images"] and '"stored": true' in row["images"]
    assert b"one" not in row["images"].encode() and pid


def test_a_call_with_no_images_keeps_none(tmp_path: Path) -> None:
    service = make(tmp_path)
    service.open_pending(req("a"))
    assert service.db.one(sa.select(schema.pending.c.images)) == {"images": None}
    assert blobs(service) == 0


def test_the_server_switch_keeps_no_bytes_but_the_call_still_parks(tmp_path: Path) -> None:
    service = make(tmp_path, images=False)
    service.open_pending(req("a"), "default", [shot(b"one")])
    assert blobs(service) == 0
    row = service.db.one(sa.select(schema.pending.c.images))
    assert row is not None and '"stored": false' in row["images"]


def test_the_project_switch_keeps_no_bytes(tmp_path: Path) -> None:
    service = make(tmp_path)
    service.update_project("default", settings={"store_images": False})
    service.open_pending(req("a"), "default", [shot(b"one")])
    assert blobs(service) == 0


def test_an_image_not_used_for_the_retention_window_is_swept(tmp_path: Path) -> None:
    service = make(tmp_path, image_retention_days=7)
    service.open_pending(req("a"), "default", [shot(b"old"), shot(b"new", 2)])
    old = (datetime.now(UTC) - timedelta(days=8)).isoformat(timespec="milliseconds")
    service.db.execute(
        sa.update(schema.image_blob)
        .where(schema.image_blob.c.sha256 == shot(b"old").sha256)
        .values(last_used_at=old.replace("+00:00", "Z"))
    )
    assert service.prune_images() == 1
    assert service.get_image(shot(b"old").sha256) is None
    assert service.get_image(shot(b"new").sha256) is not None


def test_another_workspace_cannot_read_an_image_by_hash(tmp_path: Path) -> None:
    service = make(tmp_path)
    service.create_workspace("a")
    service.create_workspace("b")
    a, b = service.for_scope(Scope("a")), service.for_scope(Scope("b"))
    a.open_pending(req("x"), "default", [shot(b"secret")])
    assert b.get_image(shot(b"secret").sha256) is None
    b.open_pending(req("y"), "default", [shot(b"secret")])
    assert blobs(service) == 2  # not shared: no workspace learns another holds the image


def data_url(data: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(data).decode()


def with_image(data: bytes) -> dict[str, object]:
    part = {"type": "image_url", "image_url": {"url": data_url(data)}}
    return {
        "model": "m",
        "messages": [{"role": "user", "content": [{"type": "text", "text": "go"}, part]}],
    }


async def test_a_request_with_an_image_parks_and_stores_it(tmp_path: Path) -> None:
    async with make_client(tmp_path, mode="record", record_timeout=0.5) as client:
        reply = await client.post("/v1/chat/completions", json=with_image(b"pixels"))
        assert reply.status_code in (200, 504, 408, 424)
        service = client._transport.app.state.service  # type: ignore[attr-defined]
        assert blobs(service) == 1


async def test_an_image_over_the_limit_is_refused_before_anything_parks(tmp_path: Path) -> None:
    async with make_client(tmp_path, mode="record", image_max_bytes=10) as client:
        reply = await client.post("/v1/chat/completions", json=with_image(b"x" * 100))
        assert reply.status_code == 413
        assert reply.json()["error"]["code"] == "semula_image_limit"
        assert (await client.get("/api/v1/pending")).json()["pending"] == []


async def test_a_malformed_image_is_a_400(tmp_path: Path) -> None:
    async with make_client(tmp_path, mode="record") as client:
        body = with_image(b"x")
        body["messages"][0]["content"][1]["image_url"]["url"] = "data:image/png;base64,@@"  # type: ignore[index]
        reply = await client.post("/v1/chat/completions", json=body)
        assert reply.status_code == 400
        assert reply.json()["error"]["code"] == "semula_bad_image"


def _unused(_: httpx.AsyncClient, __: object = parked) -> None: ...


async def test_too_many_images_in_one_request_is_refused_before_anything_parks(
    tmp_path: Path,
) -> None:
    async with make_client(tmp_path, mode="record", image_max_count=2) as client:
        part = {"type": "image_url", "image_url": {"url": data_url(b"x")}}
        content = [{"type": "text", "text": "go"}, part, part, part]
        body = {"model": "m", "messages": [{"role": "user", "content": content}]}
        reply = await client.post("/v1/chat/completions", json=body)
        assert reply.status_code == 413
        assert "SEMULA_IMAGE_MAX_COUNT" in reply.json()["error"]["message"]
        assert (await client.get("/api/v1/pending")).json()["pending"] == []


async def test_an_export_carries_no_image_bytes_only_the_keys(tmp_path: Path) -> None:
    import asyncio
    import json

    pixels = b"\x89PNG\r\n\x1a\nthese bytes must not be exported"
    async with make_client(tmp_path, mode="record", record_timeout=5.0) as client:
        call = asyncio.create_task(client.post("/v1/chat/completions", json=with_image(pixels)))
        for _ in range(100):
            parked_calls = (await client.get("/api/v1/pending")).json()["pending"]
            if parked_calls:
                break
            await asyncio.sleep(0.01)
        pid = parked_calls[0]["id"]
        await client.post(f"/api/v1/pending/{pid}/answer", json={"content": "a form"})
        await call
        service = client._transport.app.state.service  # type: ignore[attr-defined]
        assert blobs(service) == 1  # the bytes are kept while the call is parked...

        exported = json.dumps((await client.get("/api/v1/projects/default/export")).json())
        assert base64.b64encode(pixels).decode() not in exported  # ...but never exported
        assert "these bytes" not in exported
        (entry,) = (await client.get("/api/v1/projects/default/export")).json()["entries"]
        (message,) = entry["request"]["messages"]
        assert len(message["images"]) == 1 and message["content"] == "go\n[image_url]"
