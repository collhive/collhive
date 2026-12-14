"""Pure rules for files in and out of sandboxes:
file-name sanitising and de-duplication, media-type sniffing from bytes, the
wider upload rule, and the attachment marker the model reads.
"""

from __future__ import annotations

import pytest

from backend.constants import (
    ATTACHMENT_SANDBOX_INSTRUCTIONS,
    ENVIRONMENT_ATTACHMENT_MAX_BYTES,
    ENVIRONMENT_FILENAME_MAX_BYTES,
)
from backend.conversations.attachments import (
    AttachmentRef,
    is_sandbox_only_media_type,
    parse_attachment_token,
)
from backend.environments.files import dedupe_name, human_size, in_path, sanitize_filename
from backend.environments.sniff import (
    OCTET_STREAM,
    is_inline_safe,
    sniff_media_type,
)

# --- names ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("part.dxf", "part.dxf"),
        ("../../etc/passwd", "passwd"),
        ("/abs/dir/file.txt", "file.txt"),
        ("C:\\Users\\me\\drawing.dwg", "drawing.dwg"),
        ("a\x00b.txt", "ab.txt"),
        ("tab\tnew\nline.txt", "tabnewline.txt"),
        ("-rf", "rf"),
        ("--help", "help"),
        ("a..b", "a.b"),
        ("....", "file"),
        ("..", "file"),
        (".", "file"),
        ("", "file"),
        (None, "file"),
        ("   ", "file"),
        ("dir/", "file"),
        (".bashrc", ".bashrc"),
        ("Zażółć.txt", "Zażółć.txt"),
    ],
)
def test_sanitize_filename(raw, expected):
    assert sanitize_filename(raw) == expected


def test_a_sanitised_name_never_holds_a_slash_nul_dotdot_or_a_leading_dash():
    for raw in ["a/b", "x\x00y", "..a..", "-a", "--", "-- -", "\x00", "/", "///"]:
        name = sanitize_filename(raw)
        assert "/" not in name
        assert "\x00" not in name
        assert ".." not in name
        assert not name.startswith("-")
        assert name


def test_a_long_name_is_cut_but_keeps_its_extension():
    name = sanitize_filename("x" * 500 + ".dxf")
    assert len(name.encode()) == ENVIRONMENT_FILENAME_MAX_BYTES
    assert name.endswith(".dxf")


def test_a_long_name_is_cut_by_bytes_not_characters():
    """CJK characters are 3 bytes: 200 of them would be 600 bytes and a
    filesystem's NAME_MAX (255 bytes) refuses the file."""
    name = sanitize_filename("图" * 200 + ".dxf")
    assert len(name.encode()) <= ENVIRONMENT_FILENAME_MAX_BYTES
    assert name.endswith(".dxf")
    assert name.removesuffix(".dxf") == "图" * (
        len(name.removesuffix(".dxf"))
    )  # no split character
    assert len(name) > 40
    # Under 200 CHARACTERS but far over 200 bytes: still cut.
    short = sanitize_filename("图" * 100 + ".dxf")
    assert len(short.encode()) <= ENVIRONMENT_FILENAME_MAX_BYTES and short.endswith(".dxf")


def test_unicode_format_characters_are_stripped():
    """U+202E (right-to-left override) shows 'gnp.exe' as 'exe.png'."""
    assert sanitize_filename("\u202egnp.exe") == "gnp.exe"
    assert sanitize_filename("a\u200bb\u2066c\u2069.txt") == "abc.txt"
    assert sanitize_filename("\ufeffname.txt") == "name.txt"
    assert sanitize_filename("\u202e") == "file"


def test_sanitize_filename_accepts_a_fallback():
    assert sanitize_filename(None, fallback="attachment") == "attachment"


def test_dedupe_name():
    assert dedupe_name("a.dxf", []) == "a.dxf"
    assert dedupe_name("a.dxf", ["a.dxf"]) == "a (2).dxf"
    assert dedupe_name("a.dxf", ["a.dxf", "a (2).dxf"]) == "a (3).dxf"
    assert dedupe_name("a.dxf", ["a.dxf", "a (3).dxf"]) == "a (2).dxf"
    assert dedupe_name("noext", ["noext"]) == "noext (2)"
    assert dedupe_name("A.dxf", ["a.dxf"]) == "A.dxf"  # case-sensitive, like the sandbox
    assert dedupe_name(".bashrc", [".bashrc"]) == ".bashrc (2)"


def test_in_path_and_human_size():
    assert in_path("a b.dxf") == "/work/in/a b.dxf"
    assert human_size(0) == "0 B"
    assert human_size(999) == "999 B"
    assert human_size(1024) == "1 KB"
    assert human_size(12 * 1024) == "12 KB"
    assert human_size(int(1.5 * 1024 * 1024)) == "1.5 MB"
    assert human_size(32 * 1024 * 1024) == "32 MB"


# --- sniffing: the bytes decide, never the name -------------------------------------------

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
GIF = b"GIF89a" + b"\x00" * 32
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (PNG, "image/png"),
        (JPEG, "image/jpeg"),
        (GIF, "image/gif"),
        (WEBP, "image/webp"),
        (b"RIFF\x24\x00\x00\x00WAVEfmt ", "audio/wav"),
        (b"%PDF-1.7\n", "application/pdf"),
        (b"PK\x03\x04" + b"\x00" * 20, "application/zip"),
        (b"\x1f\x8b\x08" + b"\x00" * 20, "application/gzip"),
        (b"AC1027" + b"\x00" * 20, "image/vnd.dwg"),
        (b"  0\nSECTION\n  2\nHEADER\n", "text/plain"),
        (b"hello world\n", "text/plain"),
        ("zażółć gęślą jaźń".encode(), "text/plain"),
        (b'{"a": 1}', "application/json"),
        (b"[1, 2, 3]", "application/json"),
        (b"{not json", "text/plain"),
        (b'<svg xmlns="http://www.w3.org/2000/svg"/>', "image/svg+xml"),
        (b'<?xml version="1.0"?>\n<svg width="1"/>', "image/svg+xml"),
        (b'<?xml version="1.0"?><root/>', "application/xml"),
        (b"<!DOCTYPE html><html></html>", "text/html"),
        (b"  <HTML><body>x</body></HTML>", "text/html"),
        (b"\x00\x01\x02\x03binary", OCTET_STREAM),
        (b"", OCTET_STREAM),
        (b"\xff\xfe\xfd\xfc\x80\x81" * 10, OCTET_STREAM),
    ],
)
def test_sniff_media_type_from_bytes(data, expected):
    assert sniff_media_type(data) == expected


def test_a_text_file_cut_inside_a_multibyte_character_is_still_text():
    data = ("a" * 8190 + "ż" * 10).encode()
    assert sniff_media_type(data) == "text/plain"


def test_only_raster_images_are_inline_safe():
    for media_type in ("image/png", "image/jpeg", "image/webp", "image/gif"):
        assert is_inline_safe(media_type)
    for media_type in (
        "image/svg+xml",
        "text/html",
        "application/pdf",
        "application/octet-stream",
        "text/plain",
    ):
        assert not is_inline_safe(media_type)


# --- the wider upload rule ---------------------------------------------------------------------


def test_a_sandbox_only_type_is_one_no_model_reads():
    assert is_sandbox_only_media_type("application/dxf")
    assert is_sandbox_only_media_type("application/octet-stream")
    assert is_sandbox_only_media_type("")
    assert not is_sandbox_only_media_type("image/png")
    assert not is_sandbox_only_media_type("application/pdf")
    assert not is_sandbox_only_media_type("text/csv")


def test_the_size_limit_of_a_sandbox_only_file_is_32_mib():
    assert ENVIRONMENT_ATTACHMENT_MAX_BYTES == 32 * 1024 * 1024


# --- tokens and the marker ---------------------------------------------------------------------


def test_parse_attachment_token_is_an_exact_match():
    assert parse_attachment_token("<attachment:0>") == 0
    assert parse_attachment_token("<attachment:17>") == 17
    for bad in ("x<attachment:1>", "<attachment:1> ", "<attachment:-1>", "<attachment:>", 3, None):
        assert parse_attachment_token(bad) is None


def _marker(refs):
    from backend.agents.supervisor import _build_attachment_marker

    return _build_attachment_marker(len([r for r in refs if not r.earlier_turn]), True, refs)


def test_the_marker_for_a_sandbox_only_file_lists_name_size_and_token_but_no_bytes():
    ref = AttachmentRef(
        index=0,
        media_type="application/dxf",
        data=b"",
        filename="part.dxf",
        byte_size=1536 * 1024,
        data_available=False,
        sandbox_only=True,
    )
    marker = _marker([ref])
    assert '<attachment:0>: "part.dxf" (application/dxf, 1.5 MB) [sandbox-only]' in marker
    assert ATTACHMENT_SANDBOX_INSTRUCTIONS in marker
    assert "import_attachment" in marker
    # The bytes-substitution convention is NOT offered for a file with no bytes to give.
    assert "substituted automatically" not in marker


def test_the_marker_keeps_the_202_convention_for_a_readable_file():
    ref = AttachmentRef(index=0, media_type="application/pdf", data=b"x", filename="a.pdf")
    marker = _marker([ref])
    assert '  - <attachment:0>: "a.pdf" (application/pdf)' in marker
    assert "substituted automatically" in marker
    assert ATTACHMENT_SANDBOX_INSTRUCTIONS not in marker


def test_the_marker_names_earlier_attachments_after_this_turns():
    refs = [
        AttachmentRef(index=0, media_type="application/pdf", data=b"x", filename="new.pdf"),
        AttachmentRef(
            index=1,
            media_type="application/dxf",
            data=b"",
            filename="old.dxf",
            byte_size=2048,
            data_available=False,
            earlier_turn=True,
        ),
    ]
    marker = _marker(refs)
    assert marker.index("<attachment:0>") < marker.index("Earlier attachments")
    assert '<attachment:1>: "old.dxf" (application/dxf, 2 KB)' in marker
    assert "[The user attached 1 file(s).]" in marker
    assert ATTACHMENT_SANDBOX_INSTRUCTIONS in marker


def test_the_marker_with_only_earlier_attachments_does_not_claim_a_new_attachment():
    ref = AttachmentRef(
        index=0,
        media_type="application/dxf",
        data=b"",
        filename="old.dxf",
        byte_size=10,
        data_available=False,
        earlier_turn=True,
    )
    from backend.agents.supervisor import _build_attachment_marker

    marker = _build_attachment_marker(0, False, [ref])
    assert "The user attached" not in marker
    assert "Earlier attachments" in marker
