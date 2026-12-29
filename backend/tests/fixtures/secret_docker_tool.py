"""The tool and the probe commands of the Docker-only secret stdin test, kept free of Docker
imports so that a unit test can check them without a daemon."""

from __future__ import annotations

from backend.schemas.execution_environments import EnvironmentToolSpec

PASSWORD = "correct-horse-battery-staple-4711"
ORIGIN = "https://example.com"
# The tool reads its stdin document, reports only how long it was, and stays alive for a while so
# that another process of the sandbox can look for it.
_READ_STDIN = 'echo "read $(cat | wc -c) bytes"; sleep 8'
# The pattern's last character is a bracket class, so a probe's own command line (which holds the
# pattern, not the value) never matches it.
_PATTERN = PASSWORD[:-1] + "[" + PASSWORD[-1] + "]"
# As ANOTHER uid: the value in any process's command line (which every uid can read). Its
# environment and /work are not readable by this uid, so they are not what it proves.
_PROBE = f'grep -l -a -E "{_PATTERN}" /proc/[0-9]*/cmdline 2>/dev/null; echo probe-done'
# As the sandbox's OWN uid (the tool's), which CAN read the tool's environment, /work and /tmp:
# the value in any process's environment, under /work or under /tmp. It first proves it can read
# what it looks at (the tool's own environment, both directories), printing a marker for each, so
# a probe that could read nothing cannot pass for one that found nothing.
_OWN_PROBE = (
    "for p in /proc/[0-9]*; do "
    'if tr "\\0" " " < "$p/cmdline" 2>/dev/null | grep -q "slee[p] 8"; then '
    '[ -n "$(head -c 1 "$p/environ" 2>/dev/null)" ] && echo environ-readable; fi; done; '
    "[ -r /work ] && [ -x /work ] && echo work-readable; "
    "[ -r /tmp ] && [ -x /tmp ] && echo tmp-readable; "
    f'grep -l -a -E "{_PATTERN}" /proc/[0-9]*/environ 2>/dev/null; '
    f'grep -r -l -a -E "{_PATTERN}" /work /tmp 2>/dev/null; echo probe-done'
)
_OWN_MARKERS = {"environ-readable", "work-readable", "tmp-readable", "probe-done"}
# True once the tool's command (`sleep 8`) runs; the bracket keeps the probe from matching itself.
_TOOL_RUNNING = (
    'for p in /proc/[0-9]*/cmdline; do tr "\\0" " " < "$p" 2>/dev/null; echo; done '
    '| grep -c "slee[p] 8"'
)
_OTHER_UID = "23456:23456"
_OWN_UID = "65534:65534"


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
