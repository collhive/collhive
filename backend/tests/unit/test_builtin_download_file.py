"""``download_file`` (decision 2026-10-20): the handler's own
rules, without a database — type allowlist, content_type derivation and
conflict, text and base64 bodies, the size limit (checked before decoding),
strict base64, the turn's file budget — and the registry/manifest sync."""

from __future__ import annotations

import base64
import zipfile
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

import pytest

from backend.builtin_tools import media_types
from backend.builtin_tools.base import BuiltinToolContext
from backend.builtin_tools.download_file import DownloadFileSettings, download_file
from backend.builtin_tools.errors import BuiltinToolError
from backend.builtin_tools.registry import REGISTRY, builtin_manifest, get_spec
from backend.constants import (
    BUILTIN_DOWNLOAD_MAX_FILE_MB_DEFAULT,
    BYTES_PER_MB,
    ENVIRONMENT_OUTPUT_MAX_FILES,
)
from backend.db.constants import BuiltinTool
from backend.environments.context import OutputCollector

pytestmark = pytest.mark.asyncio

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def _ctx(max_mb: int = BUILTIN_DOWNLOAD_MAX_FILE_MB_DEFAULT, collector="new") -> BuiltinToolContext:
    return BuiltinToolContext(
        user_id=uuid4(),
        settings=DownloadFileSettings(max_file_mb=max_mb),
        collector=OutputCollector() if collector == "new" else collector,
    )


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


async def test_text_file_is_collected_with_its_derived_type():
    ctx = _ctx()
    result = await download_file(
        ctx, {"filename": "report", "extension": "CSV", "content": "a,b\n1,2\n"}
    )
    assert result["status"] == "delivered"
    assert result["filename"] == "report.csv"
    assert result["media_type"] == "text/csv"
    [file] = ctx.collector.files
    assert (file.name, file.media_type, file.data) == ("report.csv", "text/csv", b"a,b\n1,2\n")


async def test_extension_in_the_filename_and_a_leading_dot_are_tolerated():
    ctx = _ctx()
    await download_file(ctx, {"filename": "notes.txt", "extension": ".txt", "content": "hi"})
    assert ctx.collector.files[0].name == "notes.txt"


async def test_a_path_in_the_filename_is_reduced_to_a_name():
    ctx = _ctx()
    await download_file(ctx, {"filename": "../../etc/passwd", "extension": "txt", "content": "x"})
    assert ctx.collector.files[0].name == "passwd.txt"


@pytest.mark.parametrize("filename", ["", "   ", "..", None, 5])
async def test_a_bad_filename_is_refused(filename):
    with pytest.raises(BuiltinToolError):
        await download_file(_ctx(), {"filename": filename, "extension": "txt", "content": "x"})


async def test_content_type_matching_the_extension_is_accepted_with_parameters():
    ctx = _ctx()
    await download_file(
        ctx,
        {
            "filename": "r",
            "extension": "csv",
            "content": "a",
            "content_type": "Text/CSV; charset=utf-8",
        },
    )
    assert ctx.collector.files[0].media_type == "text/csv"


async def test_conflicting_content_type_is_refused_and_names_the_right_one():
    ctx = _ctx()
    with pytest.raises(BuiltinToolError, match="text/csv"):
        await download_file(
            ctx,
            {"filename": "r", "extension": "csv", "content": "a", "content_type": "text/html"},
        )
    assert ctx.collector.files == []


async def test_unknown_extension_is_refused_listing_the_supported_ones():
    with pytest.raises(BuiltinToolError, match="not supported.*csv"):
        await download_file(_ctx(), {"filename": "r", "extension": "exe", "content": "a"})


@pytest.mark.parametrize("extension", ["c/sv", "csv;", "", "a" * 11])
async def test_a_malformed_extension_is_refused(extension):
    with pytest.raises(BuiltinToolError):
        await download_file(_ctx(), {"filename": "r", "extension": extension, "content": "a"})


async def test_binary_file_via_base64():
    ctx = _ctx()
    await download_file(
        ctx,
        {"filename": "pic", "extension": "png", "content": _b64(PNG), "encoding": "base64"},
    )
    [file] = ctx.collector.files
    assert (file.media_type, file.data) == ("image/png", PNG)


async def test_a_binary_extension_requires_base64():
    with pytest.raises(BuiltinToolError, match="base64"):
        await download_file(_ctx(), {"filename": "pic", "extension": "png", "content": "x"})


async def test_binary_bytes_must_really_be_that_format():
    with pytest.raises(BuiltinToolError, match="not a valid .png"):
        await download_file(
            _ctx(),
            {
                "filename": "pic",
                "extension": "png",
                "content": _b64(b"just text"),
                "encoding": "base64",
            },
        )


async def test_xlsx_is_confirmed_by_the_zip_container():
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/workbook.xml", "<x/>")
    ctx = _ctx()
    await download_file(
        ctx,
        {
            "filename": "t",
            "extension": "xlsx",
            "content": _b64(buf.getvalue()),
            "encoding": "base64",
        },
    )
    assert ctx.collector.files[0].media_type.endswith("spreadsheetml.sheet")


async def test_base64_is_validated_strictly():
    for bad in ["not base64!!", "QUJD=", "QUJ", "data:text/plain;base64,QUJD", "QU\x00JD"]:
        with pytest.raises(BuiltinToolError, match="not valid base64"):
            await download_file(
                _ctx(),
                {"filename": "a", "extension": "txt", "content": bad, "encoding": "base64"},
            )


async def test_base64_line_breaks_are_dropped_first():
    ctx = _ctx()
    await download_file(
        ctx,
        {"filename": "a", "extension": "txt", "content": "QUJD\nREVG\r\n", "encoding": "base64"},
    )
    assert ctx.collector.files[0].data == b"ABCDEF"


async def test_unknown_encoding_is_refused():
    with pytest.raises(BuiltinToolError, match="encoding"):
        await download_file(
            _ctx(), {"filename": "a", "extension": "txt", "content": "x", "encoding": "hex"}
        )


async def test_empty_content_is_refused():
    with pytest.raises(BuiltinToolError, match="empty"):
        await download_file(_ctx(), {"filename": "a", "extension": "txt", "content": ""})


async def test_default_limit_is_25_mb():
    assert DownloadFileSettings().max_file_mb == 25
    ctx = _ctx()
    ok = "a" * (25 * BYTES_PER_MB)
    await download_file(ctx, {"filename": "big", "extension": "txt", "content": ok})
    with pytest.raises(BuiltinToolError) as err:
        await download_file(_ctx(), {"filename": "big", "extension": "txt", "content": ok + "a"})
    assert str(err.value) == "file too large: 25.1 MB, limit 25 MB"


async def test_the_limit_setting_is_respected_not_just_the_default():
    ctx = _ctx(max_mb=1)
    await download_file(ctx, {"filename": "ok", "extension": "txt", "content": "a" * BYTES_PER_MB})
    with pytest.raises(BuiltinToolError, match="file too large: 1.1 MB, limit 1 MB"):
        await download_file(
            ctx, {"filename": "no", "extension": "txt", "content": "a" * (BYTES_PER_MB + 1)}
        )
    assert [f.name for f in ctx.collector.files] == ["ok.txt"]


async def test_multibyte_text_is_measured_in_bytes_not_characters():
    # 600k two-byte characters = 1.14 MB > the 1 MB limit.
    with pytest.raises(BuiltinToolError, match="file too large"):
        await download_file(
            _ctx(max_mb=1),
            {"filename": "u", "extension": "txt", "content": "é" * 600_000},
        )


async def test_an_oversize_base64_body_is_refused_before_it_is_decoded():
    # 2 MB of decoded bytes against a 1 MB limit; b64decode must never run.
    body = _b64(b"\x00" * (2 * BYTES_PER_MB))
    with patch("backend.builtin_tools.download_file.base64.b64decode") as decode:
        with pytest.raises(BuiltinToolError, match="file too large: 2.0 MB, limit 1 MB"):
            await download_file(
                _ctx(max_mb=1),
                {"filename": "z", "extension": "zip", "content": body, "encoding": "base64"},
            )
    decode.assert_not_called()


async def test_base64_size_estimate_is_exact_at_the_boundary():
    ctx = _ctx(max_mb=1)
    exact = b"\x01" * BYTES_PER_MB
    await download_file(
        ctx, {"filename": "e", "extension": "txt", "content": _b64(exact), "encoding": "base64"}
    )
    assert len(ctx.collector.files[0].data) == BYTES_PER_MB
    with pytest.raises(BuiltinToolError, match="file too large"):
        await download_file(
            ctx,
            {
                "filename": "f",
                "extension": "txt",
                "content": _b64(exact + b"x"),
                "encoding": "base64",
            },
        )


async def test_a_refused_call_stores_nothing():
    ctx = _ctx(max_mb=1)
    for args in (
        {"filename": "a", "extension": "txt", "content": "a" * (2 * BYTES_PER_MB)},
        {"filename": "a", "extension": "exe", "content": "x"},
        {"filename": "a", "extension": "csv", "content": "x", "content_type": "text/html"},
    ):
        with pytest.raises(BuiltinToolError):
            await download_file(ctx, args)
    assert ctx.collector.files == []


async def test_without_a_collector_the_call_is_refused():
    with pytest.raises(BuiltinToolError, match="cannot be handed over here"):
        await download_file(
            _ctx(collector=None), {"filename": "a", "extension": "txt", "content": "x"}
        )


async def test_the_turn_file_budget_is_enforced():
    ctx = _ctx()
    for i in range(ENVIRONMENT_OUTPUT_MAX_FILES):
        await download_file(ctx, {"filename": f"f{i}", "extension": "txt", "content": "x"})
    with pytest.raises(BuiltinToolError, match="too many files"):
        await download_file(ctx, {"filename": "more", "extension": "txt", "content": "x"})


async def test_settings_are_range_checked_and_closed():
    for bad in (0, 65, -1):
        with pytest.raises(ValueError):
            DownloadFileSettings(max_file_mb=bad)
    with pytest.raises(ValueError):
        DownloadFileSettings.model_validate({"max_file_mb": 5, "extra": 1})
    assert DownloadFileSettings(max_file_mb=64).max_file_mb == 64


async def test_registry_and_manifest_cover_exactly_the_enum():
    assert set(REGISTRY) == set(BuiltinTool)
    for tool, spec in REGISTRY.items():
        assert spec.name == tool
        assert get_spec(tool.value) is spec
    manifest = builtin_manifest()
    assert [t["name"] for t in manifest["tools"]] == [t.value for t in BuiltinTool]
    for entry in manifest["tools"]:
        assert (
            entry["annotations"]["readOnlyHint"] is REGISTRY[BuiltinTool(entry["name"])].read_only
        )
        assert (
            entry["annotations"]["destructiveHint"]
            is REGISTRY[BuiltinTool(entry["name"])].destructive
        )
        assert entry["inputSchema"]["type"] == "object"
    assert get_spec("not_a_tool") is None


async def test_download_file_is_read_only_so_a_read_only_ceiling_allows_it():
    assert REGISTRY[BuiltinTool.DOWNLOAD_FILE].read_only is True


async def test_the_allowlist_is_consistent():
    for ext, ft in media_types.ALLOWED_FILE_TYPES.items():
        assert ext == ext.lower() and "." not in ext
        assert ft.media_type == ft.media_type.lower()
        assert bool(ft.sniffed_as) == ft.binary
