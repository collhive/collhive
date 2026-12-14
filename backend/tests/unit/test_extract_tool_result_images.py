"""Unit tests for extract_tool_result_images in backend/agents/supervisor.py.

Pure function — no DB, no async, no fixtures required.
"""

import pytest

from backend.agents.tool_results import extract_tool_result_images

# ---------------------------------------------------------------------------
# 1. Single image block — data + mimeType propagated
# ---------------------------------------------------------------------------


def test_single_image_block_returns_data_and_mime():
    tool_result = {
        "content": [
            {"type": "image", "data": "aGVsbG8=", "mimeType": "image/jpeg"},
        ]
    }
    result = extract_tool_result_images(tool_result)
    assert result == [{"data": "aGVsbG8=", "media_type": "image/jpeg"}]


# ---------------------------------------------------------------------------
# 2. Text-only result → []
# ---------------------------------------------------------------------------


def test_text_only_result_returns_empty():
    tool_result = {
        "content": [
            {"type": "text", "text": "hello world"},
        ]
    }
    assert extract_tool_result_images(tool_result) == []


# ---------------------------------------------------------------------------
# 3. Mixed image + text — only images returned, in order
# ---------------------------------------------------------------------------


def test_mixed_image_and_text_returns_only_images_in_order():
    tool_result = {
        "content": [
            {"type": "text", "text": "before"},
            {"type": "image", "data": "aW1nMQ==", "mimeType": "image/png"},
            {"type": "text", "text": "between"},
            {"type": "image", "data": "aW1nMg==", "mimeType": "image/webp"},
            {"type": "text", "text": "after"},
        ]
    }
    result = extract_tool_result_images(tool_result)
    assert result == [
        {"data": "aW1nMQ==", "media_type": "image/png"},
        {"data": "aW1nMg==", "media_type": "image/webp"},
    ]


# ---------------------------------------------------------------------------
# 4. Multiple image blocks — all returned in order
# ---------------------------------------------------------------------------


def test_multiple_image_blocks_all_returned_in_order():
    tool_result = {
        "content": [
            {"type": "image", "data": "Zmlyc3Q=", "mimeType": "image/png"},
            {"type": "image", "data": "c2Vjb25k", "mimeType": "image/jpeg"},
            {"type": "image", "data": "dGhpcmQ=", "mimeType": "image/gif"},
        ]
    }
    result = extract_tool_result_images(tool_result)
    assert len(result) == 3
    assert result[0]["data"] == "Zmlyc3Q="
    assert result[1]["data"] == "c2Vjb25k"
    assert result[2]["data"] == "dGhpcmQ="


# ---------------------------------------------------------------------------
# 5. Image block missing mimeType → defaults to "image/png"
# ---------------------------------------------------------------------------


def test_missing_mime_type_defaults_to_image_png():
    tool_result = {
        "content": [
            {"type": "image", "data": "bm9taW1l"},
            # no "mimeType" key
        ]
    }
    result = extract_tool_result_images(tool_result)
    assert result == [{"data": "bm9taW1l", "media_type": "image/png"}]


def test_empty_mime_type_defaults_to_image_png():
    """mimeType present but empty string → falsy → falls back to 'image/png'."""
    tool_result = {
        "content": [
            {"type": "image", "data": "bm9taW1l", "mimeType": ""},
        ]
    }
    result = extract_tool_result_images(tool_result)
    assert result == [{"data": "bm9taW1l", "media_type": "image/png"}]


# ---------------------------------------------------------------------------
# 6. Image block with empty / missing data → skipped
# ---------------------------------------------------------------------------


def test_image_block_with_empty_data_is_skipped():
    tool_result = {
        "content": [
            {"type": "image", "data": "", "mimeType": "image/png"},
        ]
    }
    assert extract_tool_result_images(tool_result) == []


def test_image_block_with_missing_data_is_skipped():
    tool_result = {
        "content": [
            {"type": "image", "mimeType": "image/png"},
            # no "data" key
        ]
    }
    assert extract_tool_result_images(tool_result) == []


def test_image_block_with_none_data_is_skipped():
    """data=None is not a non-empty string, so it must be skipped."""
    tool_result = {
        "content": [
            {"type": "image", "data": None, "mimeType": "image/png"},
        ]
    }
    assert extract_tool_result_images(tool_result) == []


# ---------------------------------------------------------------------------
# 7. Non-dict input → []; dict without list content → []
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_input", ["a string", 42, None, 3.14, True, []])
def test_non_dict_input_returns_empty(bad_input):
    assert extract_tool_result_images(bad_input) == []


def test_dict_without_content_key_returns_empty():
    assert extract_tool_result_images({"type": "image"}) == []


def test_dict_with_non_list_content_returns_empty():
    assert extract_tool_result_images({"content": "not a list"}) == []
    assert extract_tool_result_images({"content": {"type": "image"}}) == []
    assert extract_tool_result_images({"content": None}) == []
