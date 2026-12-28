"""The canonical request and its fingerprints (ADR-0007).

Everything the matcher sees is a ``CanonicalRequest``, never the wire body, so a
Responses or Anthropic adapter later only has to produce one of these.

Two fingerprints are computed:

* ``exact``: the messages and tools as sent. Tier 1.
* ``normalised``: the same after scrubbing timestamps, UUIDs and absolute paths
  and collapsing whitespace. Tier 2.

``model``, ``temperature``, ``top_p``, ``max_tokens``, ``stream``, ``user`` and
``seed`` are never read, so they are ignored by construction (ADR-0007 default).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .errors import SemulaError

_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"
)
_UUID = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_UNIX_PATH = re.compile(r"(?<![\w:/.])/(?:[\w.@+~-]+/)+[\w.@+~-]+")
_WIN_PATH = re.compile(r"\b[A-Za-z]:\\(?:[^\\\s\"'<>|]+\\)*[^\\\s\"'<>|]+")
_SPACE = re.compile(r"\s+")
_WORD = re.compile(r"\w+")


REDACTED = "[REDACTED]"

# Obvious credentials, redacted from stored requests unless a project turns this off.
BUILTIN_REDACTIONS = (
    r"\bsk-[A-Za-z0-9_-]{20,}",  # OpenAI, Anthropic and compatible API keys
    r"\bAKIA[0-9A-Z]{16}\b",  # AWS access key ids
    r"\bgh[pousr]_[A-Za-z0-9]{36,}\b",  # GitHub tokens
    r"\bxox[baprs]-[A-Za-z0-9-]{10,}",  # Slack tokens
    r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}",  # Authorization header values pasted into a prompt
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----",
    r"\bsmla_[a-z]+_[A-Za-z0-9]{32}\b",  # a semula API token (ADR-0010)
)


@dataclass(frozen=True)
class FingerprintConfig:
    """Per-project matching settings (ADR-0007).

    ``redactions`` are secrets: they are replaced by ``[REDACTED]`` in what is stored, and by
    the same text when fingerprinting, so a live request, its stored copy and a later re-key
    all agree and the secret never has to be kept to match on it.
    """

    tail_n: int | None = None
    extra_scrubs: tuple[str, ...] = ()
    include_params: tuple[str, ...] = ()
    redactions: tuple[str, ...] = ()
    # What an image in a message counts for (ADR-0015): "ignore" (the default) matches on the
    # words alone; "exact" also needs the same images, in the same places.
    image_match: str = "ignore"


IGNORABLE_PARAMS = ("model", "temperature", "top_p", "max_tokens", "stream", "user", "seed")


@dataclass(frozen=True)
class CanonicalRequest:
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] = field(default_factory=list)
    params: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return _dumps({"messages": self.messages, "tools": self.tools, "params": self.params})

    @classmethod
    def from_json(cls, raw: str) -> CanonicalRequest:
        data = json.loads(raw)
        return cls(
            messages=data["messages"], tools=data.get("tools", []), params=data.get("params", {})
        )


def scrub(text: str, config: FingerprintConfig | None = None) -> str:
    """Replace values that change between runs of the same logical prompt."""
    text = redact_text(text, config.redactions if config else ())
    text = _UUID.sub("[UUID]", text)
    text = _TIMESTAMP.sub("[TIMESTAMP]", text)
    text = _WIN_PATH.sub("[FILE_PATH]", text)
    text = _UNIX_PATH.sub("[FILE_PATH]", text)
    for pattern in config.extra_scrubs if config else ():
        text = re.sub(pattern, "[SCRUBBED]", text)
    return _SPACE.sub(" ", text).strip()


def redact_text(text: str, patterns: tuple[str, ...]) -> str:
    for pattern in patterns:
        text = re.sub(pattern, REDACTED, text)
    return text


def redact_request(req: CanonicalRequest, config: FingerprintConfig | None) -> CanonicalRequest:
    """A copy safe to store: every string in the messages and tools is redacted. Fingerprints
    are taken from the original, so matching is unaffected."""
    if not config or not config.redactions:
        return req
    patterns = config.redactions

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            return redact_text(value, patterns)
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        return value

    return CanonicalRequest(walk(req.messages), walk(req.tools), req.params)


@dataclass(frozen=True)
class ImagePart:
    """One ``data:`` image taken from a request (ADR-0015). ``message`` and ``part`` say where it
    sat, so a reader can put it back beside the text it came with."""

    message: int
    part: int
    media_type: str
    data: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


_DATA_URL = re.compile(
    r"data:(?P<type>[\w.+-]+/[\w.+-]+)?(?P<params>(?:;[^,;]+)*?);base64,(?P<body>.*)\Z", re.S
)


def extract_images(
    body: Mapping[str, Any],
    max_bytes: int | None = None,
    max_count: int | None = None,
    max_total: int | None = None,
) -> list[ImagePart]:
    """The ``data:`` images in a Chat Completions body, in order. An ``http(s)`` URL is not
    fetched and not returned (ADR-0015: no SSRF). A malformed ``data:`` URL is a 400; an image
    over ``max_bytes`` once decoded, more than ``max_count`` images, or more than ``max_total``
    bytes in all is a 413 that names the limit."""
    found: list[ImagePart] = []
    total = 0
    for mi, message in enumerate(body.get("messages") or []):
        content = message.get("content") if isinstance(message, Mapping) else None
        if not isinstance(content, list):
            continue
        for pi, part in enumerate(content):
            if not isinstance(part, Mapping) or part.get("type") != "image_url":
                continue
            ref = part.get("image_url")
            url = ref.get("url") if isinstance(ref, Mapping) else ref
            if not isinstance(url, str) or not url.startswith("data:"):
                continue
            if max_count is not None and len(found) >= max_count:
                raise SemulaError(
                    413,
                    "semula_image_limit",
                    f"The request has more than {max_count} images (SEMULA_IMAGE_MAX_COUNT).",
                    param=f"messages[{mi}].content[{pi}]",
                )
            image = _decode_image(url, mi, pi, max_bytes)
            total += len(image.data)
            if max_total is not None and total > max_total:
                raise SemulaError(
                    413,
                    "semula_image_limit",
                    f"The request's images are over {max_total} bytes in all "
                    "(SEMULA_IMAGE_MAX_REQUEST_BYTES).",
                    param=f"messages[{mi}].content[{pi}]",
                )
            found.append(image)
    return found


def _decode_image(url: str, message: int, part: int, max_bytes: int | None) -> ImagePart:
    where = f"messages[{message}].content[{part}]"
    matched = _DATA_URL.match(url)
    if not matched:
        raise SemulaError(
            400, "semula_bad_image", f"{where} is not a base64 data: URL.", param=where
        )
    media_type = (matched.group("type") or "image/png").lower()
    if not media_type.startswith("image/"):
        raise SemulaError(
            400, "semula_bad_image", f"{where} is {media_type}, not an image.", param=where
        )
    encoded = matched.group("body")
    if max_bytes is not None and len(encoded) * 3 // 4 > max_bytes + 3:
        raise _too_large(where, max_bytes)
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise SemulaError(
            400, "semula_bad_image", f"{where} is not valid base64.", param=where
        ) from None
    if max_bytes is not None and len(data) > max_bytes:
        raise _too_large(where, max_bytes)
    return ImagePart(message, part, media_type, data)


def _too_large(where: str, max_bytes: int) -> SemulaError:
    return SemulaError(
        413,
        "semula_image_limit",
        f"{where} is over the image size limit of {max_bytes} bytes (SEMULA_IMAGE_MAX_BYTES).",
        param=where,
    )


def from_openai(body: Mapping[str, Any]) -> CanonicalRequest:
    """Build a canonical request from a Chat Completions body."""
    messages = [_message(m) for m in body.get("messages", [])]
    tools = [_canonical_json(t) for t in body.get("tools") or []]
    tools.sort(key=_tool_name)
    params = {k: body[k] for k in IGNORABLE_PARAMS if k in body}
    return CanonicalRequest(messages=messages, tools=tools, params=params)


def exact_fingerprint(req: CanonicalRequest, config: FingerprintConfig | None = None) -> str:
    return _digest(_payload(req, _tail(req.messages, config), config))


def normalised_fingerprint(req: CanonicalRequest, config: FingerprintConfig | None = None) -> str:
    messages = [
        {**m, "content": scrub(m["content"], config)} if isinstance(m.get("content"), str) else m
        for m in _tail(req.messages, config)
    ]
    return _digest(_payload(req, messages, config))


def lexical_tokens(req: CanonicalRequest, config: FingerprintConfig | None = None) -> list[str]:
    """Lower-cased words of the scrubbed message text, in order, for lexical matching.

    Uses the same scrubbers and ``tail_n`` as the fingerprints, so noise that is ignored when
    hashing is ignored when indexing too. Identifiers such as ``user_id`` stay one token.
    """
    words: list[str] = []
    for message in _tail(req.messages, config):
        content = message.get("content")
        if isinstance(content, str):
            words.extend(_WORD.findall(scrub(content, config).lower()))
    return words


def embedding_text(req: CanonicalRequest, config: FingerprintConfig | None = None) -> str:
    """What gets embedded: the last message with text, scrubbed and redacted like everything
    else. Not the whole conversation: a system prompt shared by every call would make all of
    them look alike, and long text is slow to embed."""
    for message in reversed(_tail(req.messages, config)):
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return scrub(content, config)[:1500]
    return ""


PREVIEW_CHARS = 120


def preview_text(req: CanonicalRequest, config: FingerprintConfig | None = None) -> str:
    """A short line saying which prompt this was, for the call log: the last message with text,
    redacted (never scrubbed, so a person reads what was actually asked), whitespace collapsed,
    cut to ``PREVIEW_CHARS``. Redaction runs on the whole message *before* the cut, so a secret
    that straddles the cut is replaced whole rather than half shown."""
    for message in reversed(req.messages):
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            text = _SPACE.sub(" ", redact_text(content, config.redactions if config else ()))
            text = text.strip()
            return text if len(text) <= PREVIEW_CHARS else text[: PREVIEW_CHARS - 1] + "…"
    return ""


def roles_of(req: CanonicalRequest, config: FingerprintConfig | None = None) -> list[str]:
    """Who speaks, in order (after ``tail_n``). Two conversations with different turns are
    different questions however many words they share."""
    return [m.get("role", "") for m in _tail(req.messages, config)]


def shape(req: CanonicalRequest, config: FingerprintConfig | None = None) -> str:
    """The conversation's skeleton: who speaks in what order, which tools are on offer, and the
    request params the project says must match.

    Two requests with different shapes never share a lexical auto-serve, however alike their words.
    """
    roles = roles_of(req, config)
    params = {k: req.params.get(k) for k in sorted(config.include_params)} if config else {}
    shape_of: dict[str, Any] = {"roles": roles, "tools": req.tools, "params": params}
    if config and config.image_match == "exact":  # a near-match with other images is not the same
        shape_of["images"] = [m.get("images") for m in _tail(req.messages, config)]
    return _dumps(shape_of)


def _payload(
    req: CanonicalRequest, messages: list[dict[str, Any]], config: FingerprintConfig | None
) -> dict[str, Any]:
    if not (config and config.image_match == "exact"):  # ignored: the same key as before images
        messages = [{k: v for k, v in m.items() if k != "images"} for m in messages]
    payload: dict[str, Any] = {"messages": messages, "tools": req.tools}
    if config and config.include_params:
        payload["params"] = {k: req.params.get(k) for k in sorted(config.include_params)}
    return payload


def _tail(messages: list[dict[str, Any]], config: FingerprintConfig | None) -> list[dict[str, Any]]:
    if config and config.tail_n:
        return messages[-config.tail_n :]
    return messages


def _message(raw: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"role": raw.get("role", ""), "content": _content(raw.get("content"))}
    for key in ("name", "tool_call_id"):
        if raw.get(key) is not None:
            out[key] = raw[key]
    if keys := _image_keys(raw.get("content")):
        out["images"] = keys
    if raw.get("tool_calls"):
        out["tool_calls"] = [_canonical_json(c) for c in raw["tool_calls"]]
    return out


def _image_keys(content: Any) -> list[str]:
    """One short key per image part of a message, in order: the hash of the part's URL as sent,
    so the same image is the same key whether its bytes were stored or not and with no decoding.
    Kept beside the text; only ``image_match: exact`` lets it into a fingerprint."""
    if not isinstance(content, list):
        return []
    keys: list[str] = []
    for part in content:
        if isinstance(part, Mapping) and part.get("type") == "image_url":
            ref = part.get("image_url")
            url = ref.get("url") if isinstance(ref, Mapping) else ref
            keys.append(hashlib.sha256(str(url).encode()).hexdigest()[:32])
    return keys


def _content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for part in content:
        if isinstance(part, Mapping) and part.get("type") == "text":
            parts.append(str(part.get("text", "")))
        elif isinstance(part, Mapping):
            parts.append(f"[{part.get('type', 'part')}]")
        else:
            parts.append(str(part))
    return "\n".join(parts)


def _tool_name(tool: Mapping[str, Any]) -> str:
    fn = tool.get("function")
    return str(fn.get("name", "")) if isinstance(fn, Mapping) else str(tool.get("name", ""))


def _canonical_json(value: Any) -> Any:
    return json.loads(_dumps(value))


def _dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_dumps(value).encode()).hexdigest()
