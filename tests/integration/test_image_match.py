"""An image in a prompt and what it counts for when matching (ADR-0015, SEM-172)."""

import asyncio

import httpx
import pytest

from tests.integration.conftest import make_client
from tests.integration.test_project_settings import patch
from tests.integration.test_replay import record_answer

pytestmark = pytest.mark.integration


def call(url: str, text: str = "What is on the screen?") -> dict[str, object]:
    part = {"type": "image_url", "image_url": {"url": url}}
    content = [{"type": "text", "text": text}, part]
    return {"model": "m", "messages": [{"role": "user", "content": content}]}


FIRST = "data:image/png;base64,AAAA"
SECOND = "data:image/png;base64,BBBB"


async def test_by_default_a_new_screenshot_with_the_same_words_replays(
    record: httpx.AsyncClient,
) -> None:
    await record_answer(record, call(FIRST), {"content": "a login form"})
    again = await record.post("/v1/chat/completions", json=call(SECOND))
    assert again.status_code == 200
    assert again.json()["choices"][0]["message"]["content"] == "a login form"


async def test_in_exact_mode_only_the_same_image_replays(record: httpx.AsyncClient) -> None:
    await record_answer(record, call(FIRST), {"content": "a login form"})
    assert (await patch(record, "default", {"image_match": "exact"})).status_code == 200

    same = await record.post("/v1/chat/completions", json=call(FIRST))
    assert same.json()["choices"][0]["message"]["content"] == "a login form"  # re-keyed, not lost

    # another image is a miss: it parks (record mode) instead of replaying
    other = asyncio.create_task(record.post("/v1/chat/completions", json=call(SECOND)))
    for _ in range(100):
        parked = (await record.get("/api/v1/pending")).json()["pending"]
        if parked:
            break
        await asyncio.sleep(0.01)
    assert len(parked) == 1
    await record.post(f"/api/v1/pending/{parked[0]['id']}/answer", json={"content": "a form"})
    assert (await other).json()["choices"][0]["message"]["content"] == "a form"


async def test_switching_back_to_ignore_makes_other_images_replay_again(
    record: httpx.AsyncClient,
) -> None:
    await patch(record, "default", {"image_match": "exact"})
    await record_answer(record, call(FIRST), {"content": "a login form"})
    await patch(record, "default", {"image_match": "ignore"})
    again = await record.post("/v1/chat/completions", json=call(SECOND))
    assert again.json()["choices"][0]["message"]["content"] == "a login form"


async def test_exact_mode_is_visible_in_the_settings(tmp_path: object) -> None:
    async with make_client(tmp_path, mode="replay") as client:  # type: ignore[arg-type]
        assert (await patch(client, "default", {"image_match": "exact"})).status_code == 200
        shown = (await client.get("/api/v1/projects/default")).json()["settings"]
        assert shown["image_match"] == "exact"
        assert (await patch(client, "default", {"image_match": "fuzzy"})).status_code == 422
