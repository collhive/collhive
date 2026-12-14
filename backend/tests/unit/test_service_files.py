"""The file bridge's pure parts: which arguments are attachment
tokens, the stdin files map, the validation of the files a call sent, and
their delivery into the turn's collector. Resolution against the database is in
``test_service_file_bridge.py``."""

from __future__ import annotations

import base64

import pytest
from pydantic_ai import ModelRetry

from backend.constants import (
    ENVIRONMENT_OUTPUT_MAX_FILES,
    ENVIRONMENT_OUTPUT_MAX_TOTAL_BYTES,
    SERVICE_CALL_FILES_MAX_BYTES,
    SERVICE_CALL_FILES_MAX_COUNT,
)
from backend.conversations.attachments import AttachmentRef
from backend.environments import service_files as sf
from backend.environments.context import DeliveredFile, OutputCollector


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _raw(name="a.txt", data=b"hello", **extra):
    return {"name": name, "data": _b64(data), **extra}


# --- which arguments name a file ---------------------------------------------------------


def test_only_an_argument_that_is_exactly_a_token_names_a_file():
    args = {
        "a": "<attachment:0>",
        "b": "see <attachment:1>",  # a substring is just text
        "c": 3,
        "d": "<attachment:2> ",  # not exact
        "e": "<attachment:7>",
        "f": None,
    }
    assert sf.token_arguments(args) == {"a": 0, "e": 7}


# --- the stdin files map ----------------------------------------------------------------


def test_the_files_map_is_keyed_by_token_and_carries_name_type_size_and_data():
    f = sf.InputFile(token="<attachment:0>", name="a.txt", media_type="text/plain", data=b"hello")
    assert sf.files_payload([f]) == {
        "<attachment:0>": {
            "name": "a.txt",
            "content_type": "text/plain",
            "size": 5,
            "data": _b64(b"hello"),
        }
    }
    assert sf.files_payload([]) == {}


def test_an_input_file_never_prints_its_bytes():
    f = sf.InputFile(token="<attachment:0>", name="a.txt", media_type="text/plain", data=b"SECRET")
    assert "SECRET" not in repr(f) and "SECRET" not in str(f)


def test_files_read_is_the_token_name_and_size_only():
    f = sf.InputFile(token="<attachment:3>", name="a.txt", media_type="text/plain", data=b"hello")
    assert sf.files_read_summary([f]) == [{"token": "<attachment:3>", "name": "a.txt", "size": 5}]


def test_the_input_total_over_the_limit_is_refused_naming_the_file():
    big = SERVICE_CALL_FILES_MAX_BYTES // 2 + 1
    first = sf.InputFile("<attachment:0>", "one.bin", "application/octet-stream", b"x" * big)
    second_size = big
    with pytest.raises(ModelRetry) as exc:
        sf.check_input_budget([first], "<attachment:1>", "two.bin", second_size)
    text = str(exc.value)
    assert "<attachment:1>" in text and "two.bin" in text and "16 MB" in text


def test_a_single_input_file_over_the_limit_is_refused():
    with pytest.raises(ModelRetry, match="16 MB"):
        sf.check_input_budget([], "<attachment:0>", "huge.bin", SERVICE_CALL_FILES_MAX_BYTES + 1)
    sf.check_input_budget([], "<attachment:0>", "ok.bin", SERVICE_CALL_FILES_MAX_BYTES)


def test_the_unknown_token_refusal_is_the_generic_one():
    refs = [AttachmentRef(index=0, media_type="text/plain", data=b"x", filename="a.txt")]
    with pytest.raises(ModelRetry) as exc:
        sf.find_ref("doc", "<attachment:5>", refs)
    assert "'doc'" in str(exc.value) and "<attachment:0>" in str(exc.value)
    with pytest.raises(ModelRetry, match="No attachments were provided"):
        sf.find_ref("doc", "<attachment:5>", [])
    assert sf.find_ref("doc", "<attachment:0>", refs) is refs[0]


# --- the files a call sent ---------------------------------------------------------------


def test_sent_files_are_decoded_named_and_typed_from_their_bytes():
    sent = sf.parse_sent_files(
        [
            _raw("../../etc/report.txt", b"plain text"),
            _raw("pic.png", b"\x89PNG\r\n\x1a\n" + b"0" * 10, content_type="text/plain"),
            _raw("data.csv", b"a,b\n1,2\n", content_type="text/csv; charset=utf-8"),
            _raw("page.html", b"<html>x", content_type="text/csv"),
        ]
    )
    assert [f.name for f in sent] == ["report.txt", "pic.png", "data.csv", "page.html"]
    assert [f.media_type for f in sent] == ["text/plain", "image/png", "text/csv", "text/html"]
    assert sent[0].data == b"plain text"


def test_a_declared_type_never_overrides_what_the_bytes_say():
    (f,) = sf.parse_sent_files([_raw("x.csv", b"<svg xmlns='x'></svg>", content_type="text/csv")])
    assert f.media_type == "image/svg+xml"
    (g,) = sf.parse_sent_files([_raw("x.bin", b"\x00\x01\x02", content_type="text/csv")])
    assert g.media_type == "application/octet-stream"


@pytest.mark.parametrize(
    "raw, fragment",
    [
        ("nope", "list"),
        ([1], "object"),
        ([{"name": "a", "data": 5}], "base64"),
        ([{"name": "", "data": ""}], "name"),
        ([{"name": 3, "data": ""}], "name"),
        ([{"name": "a.txt", "data": "!!!not base64!!!"}], "base64"),
        ([{"name": "a.txt", "data": _b64(b"x"), "content_type": 5}], "content_type"),
    ],
)
def test_a_malformed_files_part_is_refused(raw, fragment):
    with pytest.raises(sf.SentFilesRefused, match=fragment):
        sf.parse_sent_files(raw)


def test_more_files_than_one_call_may_send_are_refused():
    raw = [_raw(f"f{i}.txt") for i in range(SERVICE_CALL_FILES_MAX_COUNT + 1)]
    with pytest.raises(sf.SentFilesRefused, match=str(SERVICE_CALL_FILES_MAX_COUNT)):
        sf.parse_sent_files(raw)


def test_a_file_over_the_per_call_limit_is_refused_by_name_before_it_is_decoded():
    oversize = "A" * ((SERVICE_CALL_FILES_MAX_BYTES // 3 + 10) * 4)
    with pytest.raises(sf.SentFilesRefused) as exc:
        sf.parse_sent_files([{"name": "huge.bin", "data": oversize}])
    assert "huge.bin" in str(exc.value) and "16 MB" in str(exc.value)


def test_the_call_total_over_the_limit_is_refused_naming_the_file_that_crossed_it():
    half = b"x" * (SERVICE_CALL_FILES_MAX_BYTES // 2)
    with pytest.raises(sf.SentFilesRefused) as exc:
        sf.parse_sent_files([_raw("a.bin", half), _raw("b.bin", half), _raw("c.bin", b"y")])
    assert "c.bin" in str(exc.value)


def test_an_empty_file_is_allowed():
    (f,) = sf.parse_sent_files([_raw("empty.txt", b"")])
    assert f.data == b"" and f.size == 0


def test_the_name_in_a_refusal_is_sanitised_and_clipped():
    with pytest.raises(sf.SentFilesRefused) as exc:
        sf.parse_sent_files([{"name": "x" * 500 + "\n‮.txt", "data": "!!"}])
    assert "\n" not in str(exc.value) and "‮" not in str(exc.value)
    assert len(str(exc.value)) < 500


# --- delivery into the turn's collector ---------------------------------------------------


def test_delivery_adds_the_files_to_the_collector_and_summarises_them():
    collector = OutputCollector()
    sent = sf.parse_sent_files(
        [_raw("a.txt", b"abc"), _raw("b.csv", b"1,2\n", content_type="text/csv")]
    )
    delivered = sf.deliver(sent, collector)
    assert [(f.name, f.media_type, f.data) for f in collector.files] == [
        ("a.txt", "text/plain", b"abc"),
        ("b.csv", "text/csv", b"1,2\n"),
    ]
    assert all(isinstance(f, DeliveredFile) for f in delivered)
    assert sf.sent_summary(delivered) == [
        {"name": "a.txt", "size": 3, "content_type": "text/plain"},
        {"name": "b.csv", "size": 4, "content_type": "text/csv"},
    ]


def test_delivery_is_all_or_nothing_against_the_turns_file_count():
    collector = OutputCollector(
        files=[DeliveredFile("old.txt", "text/plain", b"x")] * (ENVIRONMENT_OUTPUT_MAX_FILES - 1)
    )
    sent = sf.parse_sent_files([_raw("a.txt"), _raw("b.txt")])
    with pytest.raises(sf.SentFilesRefused) as exc:
        sf.deliver(sent, collector)
    assert "b.txt" in str(exc.value) and str(ENVIRONMENT_OUTPUT_MAX_FILES) in str(exc.value)
    assert len(collector.files) == ENVIRONMENT_OUTPUT_MAX_FILES - 1  # nothing was added


def test_delivery_is_all_or_nothing_against_the_turns_byte_budget():
    left = 10
    collector = OutputCollector(
        files=[
            DeliveredFile(
                "old.bin",
                "application/octet-stream",
                b"x" * (ENVIRONMENT_OUTPUT_MAX_TOTAL_BYTES - left),
            )
        ]
    )
    sent = sf.parse_sent_files([_raw("a.bin", b"1234567"), _raw("b.bin", b"1234567")])
    with pytest.raises(sf.SentFilesRefused, match="b.bin"):
        sf.deliver(sent, collector)
    assert len(collector.files) == 1


def test_delivery_without_a_collector_is_refused():
    with pytest.raises(sf.SentFilesRefused, match="nowhere"):
        sf.deliver(sf.parse_sent_files([_raw()]), None)


def test_the_note_names_the_delivered_files():
    delivered = sf.deliver(sf.parse_sent_files([_raw("a.txt", b"abc")]), OutputCollector())
    note = sf.delivery_note(delivered)
    assert "a.txt" in note and "3 B" in note and "user" in note
