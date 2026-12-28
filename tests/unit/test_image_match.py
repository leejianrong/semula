"""What an image counts for when matching (ADR-0015, SEM-172)."""

import pytest

from semula import canonical
from semula.canonical import FingerprintConfig

pytestmark = pytest.mark.unit

IGNORE = FingerprintConfig(image_match="ignore")
EXACT = FingerprintConfig(image_match="exact")


def request(url: str, text: str = "go", extra: str = "") -> canonical.CanonicalRequest:
    parts = [{"type": "text", "text": text}, {"type": "image_url", "image_url": {"url": url}}]
    messages = [{"role": "user", "content": parts}]
    if extra:
        messages.append({"role": "assistant", "content": extra})
    return canonical.from_openai({"messages": messages})


A, B = "data:image/png;base64,AAAA", "data:image/png;base64,BBBB"


def test_by_default_another_image_with_the_same_words_is_the_same_request() -> None:
    for config in (None, IGNORE):
        assert canonical.exact_fingerprint(request(A), config) == canonical.exact_fingerprint(
            request(B), config
        )
        assert canonical.normalised_fingerprint(
            request(A), config
        ) == canonical.normalised_fingerprint(request(B), config)
        assert canonical.shape(request(A), config) == canonical.shape(request(B), config)


def test_the_ignore_fingerprint_is_the_one_recordings_made_before_image_keys_have() -> None:
    """Pinned: a change here would orphan every recording that has an image in it."""
    assert (
        canonical.exact_fingerprint(request(A), IGNORE)
        == "e65ea966f42742e7172be631c9880b674c7eefdad63993946b807614620eb0af"
    )


def test_in_exact_mode_another_image_is_another_request_everywhere() -> None:
    assert canonical.exact_fingerprint(request(A), EXACT) != canonical.exact_fingerprint(
        request(B), EXACT
    )
    assert canonical.normalised_fingerprint(request(A), EXACT) != canonical.normalised_fingerprint(
        request(B), EXACT
    )
    assert canonical.shape(request(A), EXACT) != canonical.shape(request(B), EXACT)


def test_in_exact_mode_the_same_image_is_the_same_request() -> None:
    assert canonical.exact_fingerprint(request(A), EXACT) == canonical.exact_fingerprint(
        request(A), EXACT
    )


def test_an_image_is_keyed_by_where_it_sits_so_tail_n_forgets_old_screenshots() -> None:
    config = FingerprintConfig(image_match="exact", tail_n=1)
    older = canonical.exact_fingerprint(request(A, extra="ok"), config)
    assert older == canonical.exact_fingerprint(request(B, extra="ok"), config)


def test_the_key_names_the_image_but_holds_no_pixels() -> None:
    (message,) = request(A).messages
    assert len(message["images"]) == 1 and "AAAA" not in message["images"][0]
    assert message["content"] == "go\n[image_url]"
