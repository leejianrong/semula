"""Pulling images out of a request body (ADR-0015)."""

import base64

import pytest

from semula import canonical
from semula.errors import SemulaError

pytestmark = pytest.mark.unit


def url(data: bytes, media: str = "image/jpeg") -> str:
    return f"data:{media};base64,{base64.b64encode(data).decode()}"


def body(*parts: object) -> dict[str, object]:
    return {"messages": [{"role": "user", "content": [{"type": "text", "text": "go"}, *parts]}]}


def image(u: str) -> dict[str, object]:
    return {"type": "image_url", "image_url": {"url": u}}


def test_a_data_image_comes_back_with_its_place_type_and_bytes() -> None:
    [found] = canonical.extract_images(body(image(url(b"\xff\xd8shot"))))
    assert (found.message, found.part, found.media_type, found.data) == (
        0,
        1,
        "image/jpeg",
        b"\xff\xd8shot",
    )
    assert len(found.sha256) == 64


def test_the_same_bytes_have_the_same_hash() -> None:
    a, b = canonical.extract_images(
        body(
            image(url(b"x")),
            image(
                url(b"x"),
            ),
        )
    )
    assert a.sha256 == b.sha256


def test_a_remote_url_is_neither_fetched_nor_returned() -> None:
    assert canonical.extract_images(body(image("https://example.com/a.png"))) == []


def test_text_only_and_string_content_have_no_images() -> None:
    assert canonical.extract_images({"messages": [{"role": "user", "content": "hi"}]}) == []
    assert canonical.extract_images({}) == []


@pytest.mark.parametrize(
    "bad",
    ["data:image/png;base64,@@@", "data:image/png,rawbytes", "data:text/plain;base64,aGk="],
)
def test_a_malformed_data_url_is_a_400_that_names_the_part(bad: str) -> None:
    with pytest.raises(SemulaError) as caught:
        canonical.extract_images(body(image(bad)))
    assert caught.value.status == 400
    assert caught.value.code == "semula_bad_image"
    assert caught.value.param == "messages[0].content[1]"


def test_an_image_over_the_limit_is_a_413_naming_the_limit() -> None:
    with pytest.raises(SemulaError) as caught:
        canonical.extract_images(body(image(url(b"x" * 100))), max_bytes=50)
    assert caught.value.status == 413
    assert caught.value.code == "semula_image_limit"
    assert "50" in caught.value.message


def test_more_images_than_the_count_limit_is_a_413_naming_it() -> None:
    parts = [image(url(bytes([n]))) for n in range(4)]
    assert len(canonical.extract_images(body(*parts), max_count=4)) == 4
    with pytest.raises(SemulaError) as caught:
        canonical.extract_images(body(*parts), max_count=3)
    assert caught.value.status == 413 and "SEMULA_IMAGE_MAX_COUNT" in caught.value.message
    assert caught.value.param == "messages[0].content[4]"


def test_images_over_the_total_for_one_request_are_a_413_naming_it() -> None:
    parts = [image(url(b"x" * 40)), image(url(b"y" * 40))]
    assert len(canonical.extract_images(body(*parts), max_total=80)) == 2
    with pytest.raises(SemulaError) as caught:
        canonical.extract_images(body(*parts), max_total=79)
    assert caught.value.status == 413
    assert "SEMULA_IMAGE_MAX_REQUEST_BYTES" in caught.value.message
