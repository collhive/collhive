"""The launch spec of a ``stdio_mcp`` service.

For ``runtime = 'stdio_mcp'`` a service's ``source`` is not code but this small YAML
document, which names an EXISTING stdio MCP server that CollHive's bridge
(``backend/service_runtime/mcp``) starts inside the service sandbox, once per call::

    package: "@scope/name@1.2.3"            # or "name==1.2.3" (pip): one exact pin
    command: ["server-bin", "--fixed", "arg"]   # the program is a bin of that package
    env: {GITHUB_TOKEN: "{{ credential.value }}"}
    config_file:                            # optional
      template: "..."
      filename: server.json                 # optional, a plain file name
      path_in: {env: CONFIG_PATH}           # or {arg_placeholder: true}

Pure and database-free (the sandbox runner and the services share it). Everything is
validated at save with NAMED refusal codes (``launch_*``, listed in
``ServiceRefusalCode``): an exact pin only and exactly one package, the package manager
inferred from the form, no shell, the program a plain bin name, templates from a closed
placeholder set, and no placeholder in the command except ``{{ config_file }}`` (a
credential never reaches argv, which every other uid of the sandbox can read).

``canonical_source`` is what the service stores: the same document re-written with its
keys in a fixed order, so the hash, the diff and the Versions tab do not depend on how it
was typed (comments do not survive). The bridge reads ``LaunchSpec.to_launch_json()``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import yaml

from backend.environments.image import (
    RESERVED_PACKAGE_NAME,
    SpecError,
    check_npm_specs,
    check_pip_specs,
    npm_spec_name,
    pip_spec_name,
)

#: The launch JSON's version (the bridge refuses one it does not know).
LAUNCH_JSON_VERSION = 1
LAUNCH_ENV_MAX_ENTRIES = 50
LAUNCH_COMMAND_MAX_ITEMS = 33  # the program and 32 arguments
LAUNCH_ARG_MAX_CHARS = 1024
LAUNCH_ENV_VALUE_MAX_CHARS = 8 * 1024
LAUNCH_CONFIG_TEMPLATE_MAX_CHARS = 64 * 1024
DEFAULT_CONFIG_FILENAME = "config"

#: Environment names a service may not set: the bridge and the sandbox own them.
RESERVED_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "LD_AUDIT",
        "PROXYCHAINS_CONF_FILE",
        "PROXYCHAINS_QUIET_MODE",
        "PROXYCHAINS_SOCKS5_HOST",
    }
)

_SHELLS = frozenset(
    {"sh", "bash", "zsh", "dash", "ksh", "csh", "tcsh", "fish", "cmd", "cmd.exe", "powershell",
     "pwsh", "env", "busybox"}
)  # fmt: skip
_RUNNERS = re.compile(
    r"(?i)(?:npx|npm|pnpm|yarn|bunx|bun|pip[0-9.]*|pipx|uv|uvx|node|nodejs|deno|"
    r"python[0-9.]*|py)(?:\.exe)?"
)
_PROGRAM_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}")
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_FILENAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}")
_SECRET_NAME = r"[A-Z][A-Z0-9_]{0,63}"
_SECRET_RE = re.compile(_SECRET_NAME)

#: The closed placeholder set (decision 2026-11-03).
FIXED_PLACEHOLDERS = frozenset(
    {
        "credential.value",
        "credential.username",
        "credential.password",
        "oauth_token",
        "user.id",
        "user.email",
        "config_file",
    }
)
CONFIG_FILE_PLACEHOLDER = "config_file"
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([^{}]*?)\s*\}\}")

_ALLOWED_PACKAGE_CHARS = re.compile(r"[A-Za-z0-9@/._~+=!<>^*,\s-]*")
_NPM_EXACT_RE = re.compile(
    r"(?P<name>(?:@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]*)"
    r"@(?P<version>(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?(?:\+[0-9A-Za-z][0-9A-Za-z.-]*)?)"
)
_PIP_EXACT_RE = re.compile(
    r"(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)=="
    r"(?P<version>[0-9][0-9A-Za-z.+!_-]{0,63})"
)
_PIP_OPERATOR_RE = re.compile(r"[=!<>~]")


@dataclass
class LaunchSpecError(Exception):
    """A refused launch spec: ``code`` (a ``launch_*`` refusal code), ``field`` (a path
    into the document, ``env.TOKEN``, ``command[1]``) and a sentence for a human. The
    message never echoes a value of ``env`` or ``config_file``."""

    code: str
    field: str | None
    message: str

    def __str__(self) -> str:
        return self.message


@dataclass(frozen=True)
class ConfigFile:
    template: str
    filename: str = DEFAULT_CONFIG_FILENAME
    path_in_env: str | None = None
    arg_placeholder: bool = False


@dataclass(frozen=True)
class LaunchSpec:
    package: str
    ecosystem: str  # "npm" | "pip"
    package_name: str
    version: str
    program: str
    args: tuple[str, ...]
    env: dict[str, str]
    config_file: ConfigFile | None

    @property
    def command(self) -> list[str]:
        return [self.program, *self.args]

    def secret_names(self) -> list[str]:
        """The ``secrets.NAME`` placeholders the env and the config template use, sorted."""
        return sorted(
            {n[len("secrets.") :] for n in placeholder_names(self) if n.startswith("secrets.")}
        )

    def to_launch_json(self) -> dict[str, Any]:
        """What the bridge reads from ``/work/launch.json``: the templates are NOT
        rendered (the values arrive per call, on stdin)."""
        config = None
        if self.config_file is not None:
            config = {
                "template": self.config_file.template,
                "filename": self.config_file.filename,
                "path_in": (
                    {"env": self.config_file.path_in_env}
                    if self.config_file.path_in_env is not None
                    else {"arg_placeholder": True}
                ),
            }
        return {
            "v": LAUNCH_JSON_VERSION,
            "ecosystem": self.ecosystem,
            "package": self.package,
            "program": self.program,
            "args": list(self.args),
            "env": dict(self.env),
            "config_file": config,
        }

    def to_document(self) -> dict[str, Any]:
        """The canonical document (key order is the YAML's)."""
        document: dict[str, Any] = {"package": self.package, "command": _FlowList(self.command)}
        if self.env:
            document["env"] = {k: self.env[k] for k in sorted(self.env)}
        if self.config_file is not None:
            config: dict[str, Any] = {"template": self.config_file.template}
            if self.config_file.filename != DEFAULT_CONFIG_FILENAME:
                config["filename"] = self.config_file.filename
            config["path_in"] = (
                {"env": self.config_file.path_in_env}
                if self.config_file.path_in_env is not None
                else {"arg_placeholder": True}
            )
            document["config_file"] = config
        return document


# --- the YAML ------------------------------------------------------------------------------


class _Loader(yaml.SafeLoader):
    """``SafeLoader`` that refuses a key written twice and anchors/aliases, and reads
    no timestamps (a launch spec holds none)."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if not isinstance(key, str):
                raise yaml.constructor.ConstructorError(
                    None, None, "a key is not text", key_node.start_mark
                )
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, "a key appears twice", key_node.start_mark
                )
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


_Loader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


class _Dumper(yaml.SafeDumper):
    pass


def _represent_str(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    # A multi-line config template reads as a block; PyYAML falls back to a quoted
    # scalar when the text cannot be a block (trailing spaces, control characters).
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


class _FlowList(list):
    """A list written on one line (``command: ["server-bin", "--flag"]``)."""


_Dumper.add_representer(str, _represent_str)
_Dumper.add_representer(
    _FlowList,
    lambda dumper, value: dumper.represent_sequence(
        "tag:yaml.org,2002:seq", list(value), flow_style=True
    ),
)


def _invalid(message: str, field: str | None = None) -> LaunchSpecError:
    return LaunchSpecError("launch_spec_invalid", field, message)


def _load(text: str) -> Any:
    try:
        for event in yaml.parse(text, Loader=_Loader):
            if isinstance(event, yaml.AliasEvent):
                raise _invalid("YAML anchors and aliases are not supported in a launch spec.")
        return yaml.load(text, Loader=_Loader)  # noqa: S506 - _Loader is a SafeLoader
    except LaunchSpecError:
        raise
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
        where = f" near line {mark.line + 1}" if mark is not None else ""
        raise _invalid(f"The launch spec is not valid YAML{where}.") from None
    except (RecursionError, ValueError, OverflowError):
        raise _invalid("The launch spec is not valid YAML.") from None


# --- templates -----------------------------------------------------------------------------


def template_placeholders(text: str, field: str) -> list[str]:
    """The placeholders in *text*, in order. ``LaunchSpecError`` (``launch_template_invalid``)
    for one outside the closed set or for unbalanced ``{{`` / ``}}`` - the message names
    the field and the problem, never the value."""
    names: list[str] = []
    for match in _PLACEHOLDER_RE.finditer(text):
        name = match.group(1)
        if name in FIXED_PLACEHOLDERS or (
            name.startswith("secrets.") and _SECRET_RE.fullmatch(name[len("secrets.") :])
        ):
            names.append(name)
            continue
        raise LaunchSpecError(
            "launch_template_invalid",
            field,
            f"{field}: a placeholder is not one of credential.value, credential.username, "
            "credential.password, oauth_token, secrets.NAME (NAME in capitals), user.id, "
            "user.email or config_file.",
        )
    rest = _PLACEHOLDER_RE.sub("", text)
    if "{{" in rest or "}}" in rest:
        raise LaunchSpecError(
            "launch_template_invalid", field, f"{field}: a '{{{{' or '}}}}' is not closed."
        )
    return names


def placeholder_names(spec: LaunchSpec) -> set[str]:
    """Every credential-like placeholder the spec's env and config template use
    (``config_file`` is structural and not listed)."""
    found: set[str] = set()
    texts = list(spec.env.values())
    if spec.config_file is not None:
        texts.append(spec.config_file.template)
    for text in texts:
        found.update(
            name
            for name in template_placeholders(text, "template")
            if name != CONFIG_FILE_PLACEHOLDER
        )
    return found


# --- the package -----------------------------------------------------------------------------


def _parse_package(raw: Any) -> tuple[str, str, str, str]:
    """(package, ecosystem, name, version) of the one exact pin."""
    if isinstance(raw, list):
        raise LaunchSpecError(
            "launch_package_multiple", "package", "Name exactly one package, as a single text."
        )
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise LaunchSpecError(
            "launch_package_required",
            "package",
            'Name the package, pinned to one exact version: "name@1.2.3" (npm) or '
            '"name==1.2.3" (pip).',
        )
    if not isinstance(raw, str):
        raise _invalid("package must be text.", "package")
    package = raw.strip()
    if not _ALLOWED_PACKAGE_CHARS.fullmatch(package):
        raise LaunchSpecError(
            "launch_package_invalid",
            "package",
            "The package is a registry name and an exact version, nothing else (no URL, "
            "path, extras or markers).",
        )
    parts = package.split()
    if len(parts) > 1 or re.search(r",[A-Za-z0-9@]", package):
        raise LaunchSpecError(
            "launch_package_multiple", "package", "Name exactly one package, not several."
        )
    npm = _NPM_EXACT_RE.fullmatch(package)
    pip = _PIP_EXACT_RE.fullmatch(package)
    if npm is None and pip is None:
        looks_like_url = "/" in package.split("@", 1)[0] and not package.startswith("@")
        if looks_like_url or package.startswith((".", "-", "~")):
            raise LaunchSpecError(
                "launch_package_invalid",
                "package",
                "The package is a registry name and an exact version, nothing else (no URL, "
                "path or option).",
            )
        raise LaunchSpecError(
            "launch_package_not_pinned",
            "package",
            'The package must be pinned to one exact version ("name@1.2.3" for npm, '
            '"name==1.2.3" for pip): a range, a tag such as "latest" or a missing version '
            "is refused, so an upgrade is always your decision.",
        )
    ecosystem, match = ("npm", npm) if npm is not None else ("pip", pip)
    assert match is not None
    name, version = match.group("name"), match.group("version")
    try:
        if ecosystem == "npm":
            check_npm_specs([package])
            reserved = npm_spec_name(package)
        else:
            check_pip_specs([package])
            reserved = pip_spec_name(package)
    except SpecError as exc:
        raise LaunchSpecError("launch_package_invalid", "package", str(exc)) from None
    if reserved == RESERVED_PACKAGE_NAME:
        raise LaunchSpecError(
            "launch_package_invalid",
            "package",
            f"{RESERVED_PACKAGE_NAME!r} is reserved for CollHive's service runtime.",
        )
    if ecosystem == "pip" and _PIP_OPERATOR_RE.search(version):
        raise LaunchSpecError("launch_package_not_pinned", "package", "Pin one exact version.")
    return package, ecosystem, name, version


# --- the command -------------------------------------------------------------------------------


def _parse_command(raw: Any) -> tuple[str, tuple[str, ...]]:
    if isinstance(raw, str):
        raise LaunchSpecError(
            "launch_command_shell",
            "command",
            "The command is a list, the program first and then its arguments "
            '(["server-bin", "--flag"]); a text would need a shell, and there is none.',
        )
    if raw is None or raw == []:
        raise LaunchSpecError(
            "launch_command_required",
            "command",
            "Give the command as a list: the package's bin name, then its fixed arguments.",
        )
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise _invalid("command must be a list of texts.", "command")
    if len(raw) > LAUNCH_COMMAND_MAX_ITEMS:
        raise _invalid(
            f"command has at most {LAUNCH_COMMAND_MAX_ITEMS - 1} arguments after the program.",
            "command",
        )
    program = raw[0]
    if program.lower() in _SHELLS:
        raise LaunchSpecError(
            "launch_command_shell",
            "command[0]",
            "A shell cannot be the program: name the package's own bin.",
        )
    if _RUNNERS.fullmatch(program):
        raise LaunchSpecError(
            "launch_command_runner",
            "command[0]",
            "The program is the package's own bin, not a package runner or an interpreter "
            "(npx, npm, pip, uvx, node, python...): the package is installed into the image "
            "when it is built, never fetched at call time.",
        )
    if not _PROGRAM_RE.fullmatch(program):
        raise LaunchSpecError(
            "launch_command_program_invalid",
            "command[0]",
            "The program is a plain bin name (letters, digits, '.', '_', '-', '+', '@'), "
            "not a path and not a template.",
        )
    args = tuple(raw[1:])
    for index, arg in enumerate(raw):
        field = f"command[{index}]"
        if "\x00" in arg:
            raise _invalid(f"{field} contains a NUL character.", field)
        if len(arg) > LAUNCH_ARG_MAX_CHARS:
            raise _invalid(f"{field} is longer than {LAUNCH_ARG_MAX_CHARS} characters.", field)
        if index == 0:
            continue
        for name in template_placeholders(arg, field):
            if name != CONFIG_FILE_PLACEHOLDER:
                raise LaunchSpecError(
                    "launch_command_placeholder",
                    field,
                    f"{field}: only {{{{ config_file }}}} may appear in the command. A "
                    "credential in the command line would be readable by every process of "
                    "the sandbox: pass it in env or in the config file.",
                )
    return program, args


# --- env and the config file ---------------------------------------------------------------


def _parse_env(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise LaunchSpecError(
            "launch_env_invalid", "env", "env maps variable names to texts (templates)."
        )
    if len(raw) > LAUNCH_ENV_MAX_ENTRIES:
        raise LaunchSpecError(
            "launch_env_invalid", "env", f"env has at most {LAUNCH_ENV_MAX_ENTRIES} variables."
        )
    env: dict[str, str] = {}
    for name, value in raw.items():
        field = f"env.{name}"
        if not isinstance(name, str) or not _ENV_NAME_RE.fullmatch(name):
            raise LaunchSpecError(
                "launch_env_invalid",
                "env",
                "A variable name is letters, digits and '_', starting with a letter or '_'.",
            )
        if name in RESERVED_ENV_NAMES:
            raise LaunchSpecError(
                "launch_env_reserved", field, f"{name} is set by CollHive and cannot be changed."
            )
        if not isinstance(value, str):
            raise LaunchSpecError(
                "launch_env_invalid", field, f"{field} must be text (write numbers in quotes)."
            )
        if "\x00" in value or len(value) > LAUNCH_ENV_VALUE_MAX_CHARS:
            raise LaunchSpecError(
                "launch_env_invalid",
                field,
                f"{field} must not hold a NUL character or exceed "
                f"{LAUNCH_ENV_VALUE_MAX_CHARS} characters.",
            )
        template_placeholders(value, field)
        env[name] = value
    return env


def _config_invalid(message: str) -> LaunchSpecError:
    return LaunchSpecError("launch_config_file_invalid", "config_file", message)


def _parse_config_file(raw: Any) -> ConfigFile | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise _config_invalid("config_file is a mapping with a template and path_in.")
    unknown = sorted(set(raw) - {"template", "filename", "path_in"})
    if unknown:
        raise _config_invalid(f"config_file has no key {unknown[0]!r}.")
    template = raw.get("template")
    if not isinstance(template, str) or not template.strip():
        raise _config_invalid("config_file.template is required: the text of the file.")
    if "\x00" in template or len(template) > LAUNCH_CONFIG_TEMPLATE_MAX_CHARS:
        raise _config_invalid(
            "config_file.template must not hold a NUL character or exceed "
            f"{LAUNCH_CONFIG_TEMPLATE_MAX_CHARS} characters."
        )
    if CONFIG_FILE_PLACEHOLDER in template_placeholders(template, "config_file.template"):
        raise _config_invalid("config_file.template cannot use {{ config_file }} itself.")
    filename = raw.get("filename", DEFAULT_CONFIG_FILENAME)
    if not isinstance(filename, str) or not _FILENAME_RE.fullmatch(filename):
        raise _config_invalid(
            "config_file.filename is a plain file name (letters, digits, '.', '_', '-'), "
            "not a path and not hidden."
        )
    path_in = raw.get("path_in")
    if not isinstance(path_in, dict) or not path_in:
        raise _config_invalid(
            "config_file.path_in says how the server learns the path: {env: NAME} or "
            "{arg_placeholder: true}."
        )
    unknown = sorted(set(path_in) - {"env", "arg_placeholder"})
    if unknown or ("env" in path_in) == ("arg_placeholder" in path_in):
        raise _config_invalid(
            "config_file.path_in is exactly one of {env: NAME} or {arg_placeholder: true}."
        )
    if "env" in path_in:
        name = path_in["env"]
        if not isinstance(name, str) or not _ENV_NAME_RE.fullmatch(name):
            raise _config_invalid("config_file.path_in.env is a variable name.")
        if name in RESERVED_ENV_NAMES:
            raise _config_invalid(f"{name} is set by CollHive and cannot hold the path.")
        return ConfigFile(template=template, filename=filename, path_in_env=name)
    if path_in["arg_placeholder"] is not True:
        raise _config_invalid("config_file.path_in.arg_placeholder must be true.")
    return ConfigFile(template=template, filename=filename, arg_placeholder=True)


# --- the whole ----------------------------------------------------------------------------------


def parse_launch_spec(text: str) -> LaunchSpec:
    """Parse and validate *text*. ``LaunchSpecError`` for the first problem."""
    if "\x00" in text:
        raise _invalid("The launch spec must not contain a NUL character.")
    document = _load(text)
    if not isinstance(document, dict):
        raise _invalid(
            "The launch spec is a YAML mapping with package, command, and optionally env and "
            "config_file."
        )
    unknown = sorted(set(document) - {"package", "command", "env", "config_file"})
    if unknown:
        raise _invalid(f"The launch spec has no key {unknown[0]!r}.", unknown[0])
    package, ecosystem, name, version = _parse_package(document.get("package"))
    program, args = _parse_command(document.get("command"))
    env = _parse_env(document.get("env"))
    config = _parse_config_file(document.get("config_file"))

    command_uses_path = any(
        CONFIG_FILE_PLACEHOLDER in template_placeholders(a, "command") for a in args
    )
    env_uses_path = [
        n for n, v in env.items() if CONFIG_FILE_PLACEHOLDER in template_placeholders(v, f"env.{n}")
    ]
    if config is None:
        if command_uses_path or env_uses_path:
            raise _config_invalid(
                "{{ config_file }} is used, but there is no config_file section to write."
            )
    else:
        if config.arg_placeholder and not command_uses_path:
            raise _config_invalid(
                "config_file.path_in.arg_placeholder needs {{ config_file }} in the command."
            )
        if config.path_in_env is not None and config.path_in_env in env:
            raise _config_invalid(
                f"{config.path_in_env} is set by config_file.path_in; remove it from env."
            )
        if command_uses_path and not config.arg_placeholder:
            raise _config_invalid(
                "{{ config_file }} in the command needs config_file.path_in.arg_placeholder: true."
            )
    return LaunchSpec(
        package=package,
        ecosystem=ecosystem,
        package_name=name,
        version=version,
        program=program,
        args=args,
        env=env,
        config_file=config,
    )


def canonical_source(text: str) -> str:
    """The stored form of a valid spec (``LaunchSpecError`` if it is not valid)."""
    return dump_spec(parse_launch_spec(text))


def dump_spec(spec: LaunchSpec) -> str:
    return yaml.dump(
        spec.to_document(),
        Dumper=_Dumper,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
        width=100,
    )


def image_packages(spec: LaunchSpec) -> tuple[list[str], list[str]]:
    """The (pip_packages, npm_packages) lists the image build installs for *spec*: the
    one package, in its ecosystem's list."""
    return ([spec.package], []) if spec.ecosystem == "pip" else ([], [spec.package])


def launch_json_bytes(source: str) -> bytes:
    """``/work/launch.json`` for *source*: the spec as the bridge reads it."""
    return json.dumps(parse_launch_spec(source).to_launch_json(), sort_keys=True).encode()


@lru_cache(maxsize=512)
def program_of(source: str) -> str | None:
    """The spec's program, or None when *source* is not a valid spec. Cached: the image
    hash of a stdio MCP service reads it on every hash computation (the manifest path)."""
    try:
        return parse_launch_spec(source).program
    except LaunchSpecError:
        return None
