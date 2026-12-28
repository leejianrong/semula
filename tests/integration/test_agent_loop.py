"""A computer-use loop with a new screenshot every turn (ADR-0015, SEM-173): recorded once, it
replays turn by turn whatever the screenshots are, and one conversation exports on its own."""

import asyncio
import base64
from pathlib import Path
from typing import Any

import httpx
import pytest

from semula import exchange
from tests.integration.conftest import make_client
from tests.integration.test_replay import record_answer

pytestmark = pytest.mark.integration

TURNS = 6
GOAL = "Open the settings page."


def shot(label: str) -> dict[str, Any]:
    url = "data:image/jpeg;base64," + base64.b64encode(f"screen {label}".encode()).decode()
    return {"type": "image_url", "image_url": {"url": url}}


def loop_messages(turn: int, screens: str) -> list[dict[str, Any]]:
    """What the agent sends at ``turn``: its goal, every earlier screenshot with the action it
    took, and the new screenshot. ``screens`` names this run's screenshots."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "You control a computer. Reply with one JSON action."}
    ]
    for earlier in range(turn):
        text = GOAL if earlier == 0 else "Next."
        content = [{"type": "text", "text": text}, shot(f"{screens}-{earlier}")]
        messages.append({"role": "user", "content": content})
        messages.append({"role": "assistant", "content": f'{{"action": "step-{earlier}"}}'})
    messages.append(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": GOAL if turn == 0 else "Next."},
                shot(f"{screens}-{turn}"),
            ],
        }
    )
    return messages


def body(turn: int, screens: str) -> dict[str, Any]:
    return {"model": "m", "messages": loop_messages(turn, screens)}


async def record_loop(client: httpx.AsyncClient) -> None:
    for turn in range(TURNS):
        await record_answer(
            client, body(turn, "recorded"), {"content": f'{{"action": "step-{turn}"}}'}
        )


async def test_a_recorded_loop_replays_in_order_with_new_screenshots_every_turn(
    record: httpx.AsyncClient,
) -> None:
    await record_loop(record)
    for turn in range(TURNS):
        reply = await record.post("/v1/chat/completions", json=body(turn, "a-new-run"))
        assert reply.status_code == 200, f"turn {turn}: {reply.text}"
        assert reply.json()["choices"][0]["message"]["content"] == f'{{"action": "step-{turn}"}}'
    assert (await record.get("/api/v1/pending")).json()["pending"] == []  # nothing was missed


async def test_the_loop_is_one_conversation_and_exports_alone_in_turn_order(
    record: httpx.AsyncClient, tmp_path: Path
) -> None:
    await record_loop(record)
    # another conversation in the same project, which must not come along
    await record_answer(
        record,
        {"model": "m", "messages": [{"role": "user", "content": "unrelated"}]},
        {"content": "x"},
    )
    groups = (await record.get("/api/v1/conversations", params={"min_size": 2})).json()
    (group,) = [g for g in groups["conversations"] if g["size"] == TURNS]
    call = group["calls"][-1]["id"]

    bundle = (
        await record.get("/api/v1/projects/default/export", params={"conversation": call})
    ).json()
    assert len(bundle["entries"]) == TURNS
    ids = [e["id"] for e in bundle["entries"]]
    assert ids == sorted(ids)
    last = [m["content"] for m in bundle["entries"][-1]["request"]["messages"]]
    assert last[-1].startswith("Next.") and bundle["entries"][0]["request"]["messages"][1][
        "content"
    ].startswith(GOAL)
    answers = [e["responses"][0] for e in bundle["entries"]]
    assert [a["message"]["content"] for a in answers] == [
        f'{{"action": "step-{t}"}}' for t in range(TURNS)
    ]

    # committed to a directory, loaded into a fresh server, it replays the same loop
    exchange.write_bundle(bundle, tmp_path / "committed")
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    async with make_client(fresh, mode="replay") as other:
        loaded = exchange.read_bundle(tmp_path / "committed")
        imported = await other.post("/api/v1/import", json={"bundle": loaded})
        assert imported.status_code == 200, imported.text
        for turn in range(TURNS):
            reply = await other.post("/v1/chat/completions", json=body(turn, "yet-another"))
            assert reply.status_code == 200, f"turn {turn}: {reply.text}"
            content = reply.json()["choices"][0]["message"]["content"]
            assert content == f'{{"action": "step-{turn}"}}'


async def test_an_unknown_conversation_is_a_404(record: httpx.AsyncClient) -> None:
    reply = await record.get("/api/v1/projects/default/export", params={"conversation": "nope"})
    assert reply.status_code == 404 and reply.json()["error"]["code"] == "conversation_not_found"


def _unused(_: object = asyncio) -> None: ...
