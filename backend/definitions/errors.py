"""Why a definition file was refused.

A refusal is ``{code, field, message}`` like a service's or an environment's:
the admin UI maps on the code, never on the message. ``field`` is a path into the
definition (``tools[0].argv_template``, ``requires.context_api``), a file name
(``service.py``), or None. A message never contains a value from the file: a
definition that carries a secret by mistake must not echo it back.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

DefinitionRefusalCode = Literal[
    # The upload and the archive.
    "file_missing",
    "file_too_large",
    "not_a_zip",
    "zip_encrypted",
    "zip_unsafe_path",
    "zip_directory_entry",
    "zip_symlink",
    "zip_duplicate_file",
    "zip_too_many_files",
    "zip_unknown_file",
    "zip_too_large",
    "zip_ratio_too_high",
    "file_not_utf8",
    # Helper files (the `helpers` list and the `helpers/` folder of a version).
    "helper_file_missing",
    "helper_file_mismatch",
    "helper_file_invalid",
    "definition_file_missing",
    "entry_file_missing",
    "entry_file_unexpected",
    # The YAML and the shape of the definition.
    "yaml_too_large",
    "yaml_invalid",
    "yaml_aliases_unsupported",
    "definition_invalid",
    "unknown_field",
    "forbidden_field",
    # Compatibility.
    "definition_schema_unsupported",
    "context_api_unsupported",
    # An export's query.
    "definition_id_invalid",
    "version_invalid",
    "revision_not_found",
    "export_invalid",
]


@dataclass
class DefinitionError(Exception):
    """A refused definition file: ``code`` (closed set), ``field`` (where, or None)
    and the sentence for a human."""

    code: DefinitionRefusalCode
    field: str | None
    message: str

    def __str__(self) -> str:
        return self.message
