"""The launch spec of a ``stdio_mcp`` service: its parse,
validation (named refusal codes), canonical form and the pieces other layers read
(the package for the image, the secret names, the JSON the bridge reads). Pure."""

from __future__ import annotations

import json

import pytest

from backend.environments.stdio_mcp_spec import (
    LaunchSpecError,
    canonical_source,
    parse_launch_spec,
    placeholder_names,
)

NPM = """
package: "@scope/server-thing@1.2.3"
command: ["server-thing", "--stdio"]
env:
  GITHUB_TOKEN: "{{ credential.value }}"
"""
PIP = """
package: "mcp-server-time==2025.7.1"
command: ["mcp-server-time"]
"""


def _refused(text: str) -> LaunchSpecError:
    with pytest.raises(LaunchSpecError) as exc_info:
        parse_launch_spec(text)
    return exc_info.value


def test_an_npm_spec_parses():
    spec = parse_launch_spec(NPM)
    assert spec.ecosystem == "npm"
    assert spec.package_name == "@scope/server-thing"
    assert spec.version == "1.2.3"
    assert spec.program == "server-thing"
    assert spec.args == ("--stdio",)
    assert spec.env == {"GITHUB_TOKEN": "{{ credential.value }}"}
    assert spec.config_file is None


def test_a_pip_spec_parses_and_the_manager_is_inferred_from_the_form():
    spec = parse_launch_spec(PIP)
    assert (spec.ecosystem, spec.package_name, spec.version) == (
        "pip",
        "mcp-server-time",
        "2025.7.1",
    )
    assert spec.package == "mcp-server-time==2025.7.1"
    assert spec.env == {}


@pytest.mark.parametrize(
    "package",
    [
        "name",  # no version
        "name@latest",
        "name@^1.2.3",
        "name@~1.2.3",
        "name@1.2",
        "name@1.x",
        "name>=1.0.0",
        "name==1.*",
        "name~=1.0",
        "name==1.0,!=1.0.1",
        "@scope/name",
    ],
)
def test_only_an_exact_pin_is_accepted(package):
    assert _refused(f'package: "{package}"\ncommand: ["x"]').code == "launch_package_not_pinned"


@pytest.mark.parametrize(
    "package",
    [
        "git+https://example.com/x.git@1.0.0",
        "https://example.com/x.tgz",
        "./local@1.0.0",
        "name[extra]==1.0.0",
        "name==1.0.0; python_version>'3'",
        "-rrequirements.txt",
        "foo.whl==1.0.0",
        "pkg@1.0.0.tgz",
    ],
)
def test_a_package_that_is_not_a_registry_name_is_refused(package):
    assert _refused(f'package: "{package}"\ncommand: ["x"]').code in {
        "launch_package_invalid",
        "launch_package_not_pinned",
    }


def test_exactly_one_package():
    assert _refused('package: "a@1.0.0 b@1.0.0"\ncommand: ["a"]').code == "launch_package_multiple"
    assert _refused('package: ["a@1.0.0", "b@1.0.0"]\ncommand: ["a"]').code == (
        "launch_package_multiple"
    )
    assert _refused('package: "a@1.0.0,b@1.0.0"\ncommand: ["a"]').code == "launch_package_multiple"
    assert _refused('command: ["a"]').code == "launch_package_required"


def test_the_reserved_name_collhive_is_refused():
    assert (
        _refused('package: "collhive@1.0.0"\ncommand: ["collhive"]').code
        == "launch_package_invalid"
    )
    assert (
        _refused('package: "CollHive==1.0.0"\ncommand: ["collhive"]').code
        == "launch_package_invalid"
    )


def test_the_command_is_a_list_never_a_shell_string():
    assert _refused('package: "a@1.0.0"\ncommand: "a --x"').code == "launch_command_shell"
    assert _refused('package: "a@1.0.0"\ncommand: []').code == "launch_command_required"
    assert _refused('package: "a@1.0.0"').code == "launch_command_required"


@pytest.mark.parametrize("program", ["sh", "bash", "zsh", "dash", "cmd", "powershell", "env"])
def test_a_shell_is_refused_as_the_program(program):
    assert _refused(f'package: "a@1.0.0"\ncommand: ["{program}", "-c", "x"]').code == (
        "launch_command_shell"
    )


@pytest.mark.parametrize("program", ["npx", "npm", "pip", "pipx", "uv", "uvx", "node", "python3"])
def test_a_package_runner_or_interpreter_is_refused_as_the_program(program):
    assert _refused(f'package: "a@1.0.0"\ncommand: ["{program}", "x"]').code == (
        "launch_command_runner"
    )


@pytest.mark.parametrize(
    "program", ["/usr/bin/x", "../x", "bin/x", "x y", "-x", "", "x;y", "$HOME"]
)
def test_the_program_is_a_plain_bin_name(program):
    assert _refused(f'package: "a@1.0.0"\ncommand: ["{program}"]').code in {
        "launch_command_program_invalid",
        "launch_command_required",
    }


def test_command_values_hold_no_placeholder_except_the_config_file_path():
    for template in (
        "{{ credential.value }}",
        "{{ oauth_token }}",
        "{{ secrets.KEY }}",
        "{{ user.id }}",
    ):
        error = _refused(f'package: "a@1.0.0"\ncommand: ["a", "--token={template}"]')
        assert error.code == "launch_command_placeholder"
        assert error.field == "command[1]"
    spec = parse_launch_spec(
        'package: "a@1.0.0"\ncommand: ["a", "--config", "{{ config_file }}"]\n'
        'config_file: {template: "x", path_in: {arg_placeholder: true}}'
    )
    assert spec.args == ("--config", "{{ config_file }}")


def test_the_program_itself_holds_no_placeholder():
    assert _refused('package: "a@1.0.0"\ncommand: ["{{ config_file }}"]').code in {
        "launch_command_program_invalid",
        "launch_command_placeholder",
    }


@pytest.mark.parametrize(
    "template",
    [
        "{{ credential.token }}",
        "{{ credential }}",
        "{{ secrets.lower }}",
        "{{ secrets. }}",
        "{{ user.name }}",
        "{{ env.HOME }}",
        "{{ 1 + 1 }}",
        "{{ credential.value | upper }}",
        "{{ credential.value",
        "credential.value }}",
    ],
)
def test_templates_use_only_the_closed_placeholder_set(template):
    error = _refused(f'package: "a@1.0.0"\ncommand: ["a"]\nenv: {{K: "{template}"}}')
    assert error.code == "launch_template_invalid"
    assert error.field == "env.K"


def test_every_closed_placeholder_is_accepted_in_env():
    text = """
package: "a@1.0.0"
command: ["a"]
env:
  A: "{{ credential.value }}"
  B: "{{credential.username}}"
  C: "{{ credential.password }}"
  D: "{{ oauth_token }}"
  E: "{{ secrets.API_KEY }}"
  F: "{{ user.id }}"
  G: "{{ user.email }}"
  H: "pre-{{ user.id }}-{{ user.email }}-post"
  I: literal
"""
    spec = parse_launch_spec(text)
    assert placeholder_names(spec) == {
        "credential.value",
        "credential.username",
        "credential.password",
        "oauth_token",
        "secrets.API_KEY",
        "user.id",
        "user.email",
    }


def test_env_names_and_reserved_names():
    assert _refused('package: "a@1.0.0"\ncommand: ["a"]\nenv: {"1BAD": x}').code == (
        "launch_env_invalid"
    )
    assert (
        _refused('package: "a@1.0.0"\ncommand: ["a"]\nenv: {"A=B": x}').code == "launch_env_invalid"
    )
    assert _refused('package: "a@1.0.0"\ncommand: ["a"]\nenv: [A]').code == "launch_env_invalid"
    assert _refused('package: "a@1.0.0"\ncommand: ["a"]\nenv: {A: 1}').code == "launch_env_invalid"
    for name in (
        "PATH",
        "HOME",
        "TMPDIR",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "PROXYCHAINS_CONF_FILE",
    ):
        assert _refused(f'package: "a@1.0.0"\ncommand: ["a"]\nenv: {{{name}: x}}').code == (
            "launch_env_reserved"
        )
    many = "\n".join(f"  K{i}: v" for i in range(60))
    assert (
        _refused(f'package: "a@1.0.0"\ncommand: ["a"]\nenv:\n{many}').code == "launch_env_invalid"
    )


def test_the_config_file():
    spec = parse_launch_spec(
        """
package: "a@1.0.0"
command: ["a"]
config_file:
  template: '{"token": "{{ credential.value }}", "who": "{{ user.email }}"}'
  filename: server.json
  path_in: {env: SERVER_CONFIG}
"""
    )
    assert spec.config_file is not None
    assert spec.config_file.path_in_env == "SERVER_CONFIG"
    assert spec.config_file.arg_placeholder is False
    assert spec.config_file.filename == "server.json"
    assert placeholder_names(spec) == {"credential.value", "user.email"}


@pytest.mark.parametrize(
    "block",
    [
        "config_file: {template: x}",  # no path_in
        "config_file: {path_in: {env: X}}",  # no template
        "config_file: {template: x, path_in: {env: X, arg_placeholder: true}}",  # both
        "config_file: {template: x, path_in: {}}",
        "config_file: {template: x, path_in: {env: PATH}}",  # reserved
        "config_file: {template: x, path_in: {env: 1X}}",
        # No {{ config_file }} in the command.
        "config_file: {template: x, path_in: {arg_placeholder: true}}",
        "config_file: {template: '{{ config_file }}', path_in: {env: X}}",  # self reference
        "config_file: {template: x, filename: ../x, path_in: {env: X}}",
        "config_file: {template: x, filename: '.hidden', path_in: {env: X}}",
        "config_file: {template: '', path_in: {env: X}}",
        "config_file: {template: x, path_in: {env: X}, extra: 1}",
    ],
)
def test_a_bad_config_file_is_refused(block):
    assert _refused(f'package: "a@1.0.0"\ncommand: ["a"]\n{block}').code == (
        "launch_config_file_invalid"
    )


def test_the_config_file_path_in_env_must_not_also_be_an_env_entry():
    text = (
        'package: "a@1.0.0"\ncommand: ["a"]\nenv: {X: y}\n'
        "config_file: {template: x, path_in: {env: X}}"
    )
    assert _refused(text).code == "launch_config_file_invalid"


def test_a_config_file_placeholder_needs_a_config_file():
    assert _refused('package: "a@1.0.0"\ncommand: ["a", "{{ config_file }}"]').code == (
        "launch_config_file_invalid"
    )
    assert _refused('package: "a@1.0.0"\ncommand: ["a"]\nenv: {X: "{{ config_file }}"}').code == (
        "launch_config_file_invalid"
    )


def test_a_config_file_path_may_be_used_inside_an_env_value():
    spec = parse_launch_spec(
        'package: "a@1.0.0"\ncommand: ["a"]\nenv: {URL: "file:{{ config_file }}"}\n'
        "config_file: {template: x, path_in: {env: X}}"
    )
    assert spec.env["URL"] == "file:{{ config_file }}"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "- a\n- b",
        "just a string",
        "package: [",
        "package: &a x@1.0.0\ncommand: [*a]",
        'package: "a@1.0.0"\npackage: "b@1.0.0"\ncommand: ["a"]',
        'package: "a@1.0.0"\ncommand: ["a"]\nsurprise: 1',
        'package: 7\ncommand: ["a"]',
    ],
)
def test_malformed_yaml_or_shape_is_refused(text):
    assert _refused(text).code in {"launch_spec_invalid", "launch_package_required"}


def test_a_nul_in_a_value_is_refused():
    assert _refused('package: "a@1.0.0"\ncommand: ["a", "x\\0y"]').code == "launch_spec_invalid"


def test_limits_on_the_command():
    args = ", ".join('"x"' for _ in range(40))
    assert _refused(f'package: "a@1.0.0"\ncommand: ["a", {args}]').code == "launch_spec_invalid"


def test_the_canonical_source_is_stable_ordered_and_reparses_to_the_same_spec():
    messy = """
# a comment that does not survive
env: {B: "{{ user.id }}", A: x}
command: ["server-thing",   "--stdio"]
package:   '@scope/server-thing@1.2.3'
"""
    canonical = canonical_source(messy)
    assert canonical.splitlines()[0].startswith("package:")
    assert "comment" not in canonical
    assert canonical_source(canonical) == canonical
    assert parse_launch_spec(canonical) == parse_launch_spec(messy)
    keys = [line.split(":")[0] for line in canonical.splitlines() if line and line[0].isalpha()]
    assert keys == ["package", "command", "env"]


def test_the_bridge_json():
    spec = parse_launch_spec(NPM)
    document = spec.to_launch_json()
    assert document == {
        "v": 1,
        "ecosystem": "npm",
        "package": "@scope/server-thing@1.2.3",
        "program": "server-thing",
        "args": ["--stdio"],
        "env": {"GITHUB_TOKEN": "{{ credential.value }}"},
        "config_file": None,
    }
    json.dumps(document)


def test_secret_names_come_from_env_and_the_config_template():
    spec = parse_launch_spec(
        """
package: "a@1.0.0"
command: ["a"]
env: {K: "{{ secrets.ONE }}"}
config_file: {template: "{{ secrets.TWO }} {{ secrets.ONE }}", path_in: {env: C}}
"""
    )
    assert spec.secret_names() == ["ONE", "TWO"]
