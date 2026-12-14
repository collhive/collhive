"""Unit tests for _tool_result_for_prompt — pure function, no DB or async needed."""

from backend.agents.tool_results import tool_result_for_prompt as _tool_result_for_prompt


class TestImageBlockStripped:
    """Image blocks have their data replaced by a placeholder."""

    def test_image_data_replaced_with_placeholder(self) -> None:
        long_data = "A" * 9000
        tool_result = {
            "content": [
                {
                    "type": "image",
                    "data": long_data,
                    "mimeType": "image/png",
                }
            ],
            "isError": False,
        }
        result = _tool_result_for_prompt(tool_result)

        # Original base64 blob must be absent
        assert long_data not in result
        # Placeholder must mention the mimeType
        assert "image/png" in result
        # Placeholder must mention the block type
        assert "image" in result
        # Placeholder must mention the character count
        assert "9000" in result
        # Top-level isError must be preserved
        assert "isError" in result

    def test_placeholder_char_count_is_exact(self) -> None:
        data = "B" * 42
        tool_result = {"content": [{"type": "image", "data": data, "mimeType": "image/jpeg"}]}
        result = _tool_result_for_prompt(tool_result)
        assert "42" in result
        assert data not in result


class TestTextBlockPreserved:
    """Text blocks pass through unchanged."""

    def test_text_block_content_preserved(self) -> None:
        tool_result = {
            "content": [{"type": "text", "text": "42 objects in scene"}],
            "isError": False,
        }
        result = _tool_result_for_prompt(tool_result)
        assert "42 objects in scene" in result

    def test_text_block_without_data_field_untouched(self) -> None:
        tool_result = {
            "content": [{"type": "text", "text": "hello world"}],
        }
        result = _tool_result_for_prompt(tool_result)
        assert "hello world" in result


class TestMixedContent:
    """One image + one text block: text preserved, image data stripped."""

    def test_mixed_blocks(self) -> None:
        image_data = "C" * 1234
        tool_result = {
            "content": [
                {"type": "image", "data": image_data, "mimeType": "image/webp"},
                {"type": "text", "text": "scene description here"},
            ],
            "isError": False,
        }
        result = _tool_result_for_prompt(tool_result)

        # Image data must be stripped
        assert image_data not in result
        # Image placeholder must be present
        assert "image/webp" in result
        assert "1234" in result
        # Text content must survive
        assert "scene description here" in result


class TestNonDictFallback:
    """Non-dict inputs fall back to str()."""

    def test_plain_string(self) -> None:
        assert _tool_result_for_prompt("hello") == "hello"

    def test_integer(self) -> None:
        assert _tool_result_for_prompt(42) == "42"

    def test_list(self) -> None:
        assert _tool_result_for_prompt([1, 2, 3]) == "[1, 2, 3]"

    def test_none(self) -> None:
        assert _tool_result_for_prompt(None) == "None"


class TestDictWithoutListContent:
    """Dicts that lack a list 'content' fall back to str()."""

    def test_dict_without_content_key(self) -> None:
        tool_result = {"foo": "bar"}
        assert _tool_result_for_prompt(tool_result) == str({"foo": "bar"})

    def test_dict_with_non_list_content(self) -> None:
        tool_result = {"content": "not a list"}
        assert _tool_result_for_prompt(tool_result) == str({"content": "not a list"})

    def test_dict_with_none_content(self) -> None:
        tool_result = {"content": None}
        assert _tool_result_for_prompt(tool_result) == str({"content": None})


class TestBlockWithDataButNoTypeMimeType:
    """A block with a 'data' field but no 'type' or 'mimeType' still strips the data."""

    def test_minimal_block_with_data_only(self) -> None:
        blob = "D" * 500
        tool_result = {
            "content": [{"data": blob}],
        }
        result = _tool_result_for_prompt(tool_result)

        # Original blob must be gone
        assert blob not in result
        # Placeholder is present (uses "binary" default for type, "unknown" for mime)
        assert "500" in result
