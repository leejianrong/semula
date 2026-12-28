"""The answering agent can see a parked call's images (ADR-0015, SEM-170): REST, CLI and MCP."""

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client

from semula.cli import main
from tests.support.server import running_server

pytestmark = pytest.mark.integration

PIXELS = b"\x89PNG\r\n\x1a\nnot really a picture"


def park_with_image(url: str, data: bytes = PIXELS) -> str:
    part = {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64," + base64.b64encode(data).decode()},
    }
    httpx.post(
        url + "/v1/chat/completions",
        json={
            "model": "m",
            "messages": [{"role": "user", "content": [{"type": "text", "text": "click"}, part]}],
        },
    )
    return str(httpx.get(url + "/api/v1/pending").json()["pending"][0]["id"])


def test_a_parked_call_lists_its_images_and_the_url_serves_the_bytes(tmp_path: Path) -> None:
    with running_server(tmp_path, mode="record", record_timeout=0.05) as url:
        pid = park_with_image(url)
        listed = httpx.get(url + "/api/v1/pending").json()["pending"][0]
        full = httpx.get(f"{url}/api/v1/pending/{pid}").json()
        for view in (listed, full):
            (ref,) = view["images"]
            assert (ref["message"], ref["part"], ref["media_type"], ref["stored"]) == (
                0,
                1,
                "image/png",
                True,
            )
            assert ref["size"] == len(PIXELS)
        served = httpx.get(url + full["images"][0]["url"])
        assert served.status_code == 200 and served.content == PIXELS
        assert served.headers["content-type"] == "image/png"
        assert served.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in served.headers["content-security-policy"]


def test_an_unknown_or_malformed_hash_is_a_404(tmp_path: Path) -> None:
    with running_server(tmp_path, mode="record") as url:
        for sha in ("0" * 64, "nothex", "%25"):
            assert httpx.get(f"{url}/api/v1/images/{sha}").status_code == 404


def test_the_cli_saves_the_images_and_says_where(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with running_server(tmp_path / "srv", mode="record", record_timeout=0.05) as url:
        pid = park_with_image(url)
        out = tmp_path / "shots"
        assert main(["--url", url, "--json", "show", pid, "--save-images", str(out)]) == 0
        shown = json.loads(capsys.readouterr().out)
        (path,) = [Path(i["path"]) for i in shown["images"]]
        assert path.parent == out and path.suffix == ".png"
        assert path.read_bytes() == PIXELS


def test_the_cli_without_the_flag_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with running_server(tmp_path, mode="record", record_timeout=0.05) as url:
        pid = park_with_image(url)
        assert main(["--url", url, "--json", "show", pid]) == 0
        assert "path" not in json.loads(capsys.readouterr().out)["images"][0]


def test_mcp_get_pending_and_claim_next_return_the_image_as_content(tmp_path: Path) -> None:
    with running_server(tmp_path, mode="record", record_timeout=0.05) as url:
        pid = park_with_image(url)

        async def read() -> tuple[Any, Any]:
            async with Client(url + "/mcp/") as client:
                got = await client.call_tool("get_pending", {"id": pid})
                claimed = await client.call_tool("claim_next", {"lease_seconds": 60})
                return got, claimed

        for result in asyncio.run(read()):
            images = [c for c in result.content if c.type == "image"]
            assert len(images) == 1 and images[0].mime_type == "image/png"
            assert base64.b64decode(images[0].data) == PIXELS
            view = result.structured_content
            assert (view.get("result") or view)["images"][0]["sha256"]


def test_mcp_get_pending_without_images_is_unchanged(tmp_path: Path) -> None:
    with running_server(tmp_path, mode="record", record_timeout=0.05) as url:
        httpx.post(
            url + "/v1/chat/completions",
            json={"model": "m", "messages": [{"role": "user", "content": "plain"}]},
        )
        pid = httpx.get(url + "/api/v1/pending").json()["pending"][0]["id"]

        async def read() -> Any:
            async with Client(url + "/mcp/") as client:
                return await client.call_tool("get_pending", {"id": pid})

        result = asyncio.run(read())
        assert [c.type for c in result.content] == ["text"]
        assert result.data["images"] == []


def test_a_replay_token_cannot_read_a_parked_image_but_a_record_token_can(
    tmp_path: Path,
) -> None:
    from semula.config import Settings
    from semula.db import Database
    from semula.scope import Scope
    from semula.service import Service
    from tests.support.db import fresh_database_url

    db = fresh_database_url(tmp_path)
    service = Service(Database(db), Settings(data_dir=tmp_path, hosted=True))
    service.create_workspace("acme")
    acme = service.for_scope(Scope("acme"))
    replay = acme.create_token("r", "replay")["token"]
    record = acme.create_token("w", "record")["token"]
    with running_server(tmp_path, hosted=True, database_url=db, mode="record") as url:
        asked = f"{url}/api/v1/images/{'0' * 64}"
        assert httpx.get(asked, headers={"Authorization": f"Bearer {replay}"}).status_code == 403
        assert httpx.get(asked, headers={"Authorization": f"Bearer {record}"}).status_code == 404
