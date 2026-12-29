"""The tool and the probe commands of the Docker-only secret stdin test, kept free of Docker
imports so that a unit test can check them without a daemon."""

from __future__ import annotations

from backend.schemas.execution_environments import EnvironmentToolSpec

PASSWORD = "correct-horse-battery-staple-4711"
ORIGIN = "https://example.com"
# The tool reads its stdin document, reports only how long it was, and stays alive for a while so
# that another process of the sandbox can look for it.
_READ_STDIN = 'echo "read $(cat | wc -c) bytes"; sleep 8'
# What another uid looks for: the value in any process's command line or environment, and in /work.
# The pattern's last character is a bracket class, so the probe's own command line (which holds the
# pattern, not the value) never matches it.
_PATTERN = PASSWORD[:-1] + "[" + PASSWORD[-1] + "]"
_PROBE = (
    f'grep -l -a -E "{_PATTERN}" /proc/[0-9]*/cmdline /proc/[0-9]*/environ 2>/dev/null; '
    f'grep -r -l -a -E "{_PATTERN}" /work 2>/dev/null; echo probe-done'
)
# True once the tool's command (`sleep 8`) runs; the bracket keeps the probe from matching itself.
_TOOL_RUNNING = (
    'for p in /proc/[0-9]*/cmdline; do tr "\\0" " " < "$p" 2>/dev/null; echo; done '
    '| grep -c "slee[p] 8"'
)
_OTHER_UID = "23456:23456"


def _sign_in() -> EnvironmentToolSpec:
    return EnvironmentToolSpec(
        name="sign_in",
        description="Sign in with the typed password",
        input_schema={
            "type": "object",
            "properties": {"password": {"type": "string", "x-collhive-secret": True}},
            "required": ["password"],
        },
        argv_template=["sh", "-c", _READ_STDIN],
        timeout_seconds=30,
    )
