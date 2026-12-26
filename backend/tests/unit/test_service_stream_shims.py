# ruff: noqa: E501 - inline fixture sources
"""``context.stream_frame`` / ``context.stream_text`` (Node: ``streamFrame`` / ``streamText``) in
both service shims, in run mode, against the REAL relay of the channel on the host: what reaches
the relay, what is dropped (rate, size, kinds, JPEG magic, text length), that it never raises
into the tool and never fails the call, and that it does nothing without a channel."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from backend.constants import (
    STREAM_MAX_FPS_MAX,
    STREAM_MAX_FRAME_BYTES_MAX,
    STREAM_SPOOL_BACKLOG_FILES,
    STREAM_SPOOL_BACKLOG_FRAMES,
    STREAM_TEXT_MAX_CHARS,
)
from backend.sandbox_runner.stream_channel import (
    SLOT_DIR,
    SLOT_RING_PREFIX,
    SLOT_SEQ_FIRST,
    SLOT_SUFFIX_LENGTH,
)
from backend.tests.fixtures.stream_channel import LocalRelay, jpeg_of_size

RUNTIME = Path(__file__).resolve().parents[2] / "service_runtime"
PY_SHIM = RUNTIME / "python"
NODE_SHIM = RUNTIME / "node"
NODE = shutil.which("node")
CTX = {"call_id": "c-1", "user": {"id": "u1", "email": "a@b.c", "display_name": "Ann"}}
SPEC = {"max_fps": 10, "max_frame_bytes": 4096, "kinds": ["frame", "text"], "window": 7}

PYTHON_SERVICE = '''
import json, time
from collhive import tool

def jpeg(n):
    return b"\\xff\\xd8\\xff" + b"\\x11" * (n - 5) + b"\\xff\\xd9"

@tool
def run(context, plan: str):
    """Runs the plan."""
    for step in json.loads(plan):
        op = step[0]
        if op == "frame":
            context.stream_frame(jpeg(step[1]))
        elif op == "bytes":
            context.stream_frame(bytes(step[1]))
        elif op == "text":
            context.stream_text(step[1])
        elif op == "sleep":
            time.sleep(step[1])
        elif op == "probe":
            context.log(f"streaming={context.streaming!r}")
            try:
                context.streaming = not context.streaming
            except AttributeError:
                context.log("assignment refused")
            context.log(f"after={context.streaming!r}")
        elif op == "weird":
            context.stream_frame("not bytes")
            context.stream_frame(None)
            context.stream_frame(12)
            context.stream_text(None)
            context.stream_text(object())
    return "done"
'''

NODE_SERVICE = """
import { tool } from "collhive";

const jpeg = (n) => Buffer.concat([Buffer.from([0xff, 0xd8, 0xff]), Buffer.alloc(n - 5, 0x11), Buffer.from([0xff, 0xd9])]);
const sleep = (s) => new Promise((resolve) => setTimeout(resolve, s * 1000));

export const run = tool(
  { description: "Runs the plan.", parameters: { plan: { type: "string" } } },
  async (context, { plan }) => {
    for (const step of JSON.parse(plan)) {
      const op = step[0];
      if (op === "frame") context.streamFrame(jpeg(step[1]));
      else if (op === "bytes") context.streamFrame(Uint8Array.from(step[1]));
      else if (op === "text") context.streamText(step[1]);
      else if (op === "sleep") await sleep(step[1]);
      else if (op === "probe") {
        context.log(`streaming=${context.streaming}`);
        try {
          context.streaming = !context.streaming;
        } catch {
          context.log("assignment refused");
        }
        context.log(`after=${context.streaming}`);
      }
      else if (op === "weird") {
        context.streamFrame("not bytes");
        context.streamFrame(null);
        context.streamFrame(12);
        context.streamText(null);
        context.streamText({});
      }
    }
    return "done";
  },
);
"""


def run_shim(runtime: str, tmp_path: Path, plan: list, *, env=None, stream=SPEC, context=CTX):
    """Run the tool in the real shim; (document, exit code)."""
    payload: dict = {"tool": "run", "args": {"plan": json.dumps(plan)}, "context": context}
    if stream is not None:
        payload["stream"] = stream
    environment = {k: v for k, v in os.environ.items() if k != "COLLHIVE_STREAM"}
    environment.update(env or {})
    if runtime == "python":
        service = tmp_path / "service.py"
        service.write_text(textwrap.dedent(PYTHON_SERVICE))
        command = [sys.executable, "-m", "collhive._run", str(service)]
        environment["PYTHONPATH"] = str(PY_SHIM)
    else:
        modules = tmp_path / "node_modules"
        modules.mkdir(exist_ok=True)
        if not (modules / "collhive").exists():
            shutil.copytree(NODE_SHIM / "collhive", modules / "collhive")
        service = tmp_path / "service.mjs"
        service.write_text(textwrap.dedent(NODE_SERVICE))
        command = [NODE, str(NODE_SHIM / "run.mjs"), str(service)]
    done = subprocess.run(
        command,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=environment,
        cwd=tmp_path,
        timeout=60,
    )
    lines = done.stdout.strip().splitlines()
    assert len(lines) == 1, (done.stdout, done.stderr)
    return json.loads(lines[0]), done.returncode


RUNTIMES = [
    "python",
    pytest.param("node", marks=pytest.mark.skipif(NODE is None, reason="node is not installed")),
]


def run_with_channel(runtime, tmp_path, plan, **kwargs):
    async def go():
        async with LocalRelay(tmp_path / "ch") as relay:
            outcome = await asyncio.to_thread(
                run_shim, runtime, tmp_path, plan, env=relay.env, **kwargs
            )
            await relay.flush()
            return outcome, list(relay.records), relay.error

    return asyncio.run(go())


def frame_sizes(records) -> list[int]:
    return [len(r.data) for r in records if r.kind == "F"]


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_frames_and_lines_reach_the_channel_stamped_with_the_requests_window(runtime, tmp_path):
    plan = [["text", "start"], ["frame", 900], ["sleep", 0.15], ["frame", 901], ["text", "end"]]
    (document, code), records, error = run_with_channel(runtime, tmp_path, plan)
    assert (code, document["ok"], document["result"]) == (0, True, "done")
    assert error is None and document.get("logs", []) == []  # nothing dropped, nothing logged
    assert frame_sizes(records) == [900, 901]
    assert [r.data for r in records if r.kind == "T"] == [b"start", b"end"]
    assert {r.window for r in records} == {7}


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_frames_over_the_rate_are_dropped_and_the_first_drop_is_logged_once(runtime, tmp_path):
    plan = [["frame", 900]] * 6 + [["sleep", 0.6]] + [["frame", 900]] * 3
    (document, _), records, _ = run_with_channel(
        runtime, tmp_path, plan, stream={**SPEC, "max_fps": 2}
    )
    assert frame_sizes(records) == [900, 900]  # one in the burst, one after the pause
    logs = [line for line in document["logs"] if "live view" in line]
    assert len(logs) == 1 and "rate of 2 a second" in logs[0]


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_a_frame_over_the_size_or_not_a_jpeg_is_dropped(runtime, tmp_path):
    plan = [
        ["frame", 4097],
        ["sleep", 0.15],
        ["bytes", [71, 73, 70, 56, 57]],
        ["sleep", 0.15],
        ["frame", 4096],
    ]
    (document, code), records, _ = run_with_channel(runtime, tmp_path, plan)
    assert code == 0 and frame_sizes(records) == [4096]
    assert len([line for line in document["logs"] if "live view" in line]) == 1


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_a_kind_the_call_may_not_send_is_silently_a_no_op(runtime, tmp_path):
    plan = [["frame", 900], ["text", "hello"]]
    (document, _), records, _ = run_with_channel(
        runtime, tmp_path, plan, stream={**SPEC, "kinds": ["text"]}
    )
    (tmp_path / "again").mkdir()
    assert [r.kind for r in records] == ["T"] and document.get("logs", []) == []
    (document, _), records, _ = run_with_channel(
        runtime, tmp_path / "again", plan, stream={**SPEC, "kinds": ["frame"]}
    )
    assert [r.kind for r in records] == ["F"] and document.get("logs", []) == []


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_a_status_line_is_cleaned_and_cut(runtime, tmp_path):
    long_line = "é" * (STREAM_TEXT_MAX_CHARS + 40)
    plan = [
        ["text", " a\tb\nc "],
        ["sleep", 0.15],
        ["text", long_line],
        ["sleep", 0.15],
        ["text", "   "],
    ]
    _, records, _ = run_with_channel(runtime, tmp_path, plan)
    assert [r.data.decode() for r in records] == ["a b c", "é" * STREAM_TEXT_MAX_CHARS]


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_wrong_arguments_never_raise_into_the_tool(runtime, tmp_path):
    (document, code), records, _ = run_with_channel(runtime, tmp_path, [["weird"]])
    assert (code, document["ok"], document["result"]) == (0, True, "done")
    assert records == []


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_without_a_channel_or_without_a_spec_it_does_nothing(runtime, tmp_path):
    plan = [["frame", 900], ["text", "x"], ["weird"]]
    # No COLLHIVE_STREAM: the call may not stream, whatever the document says.
    (tmp_path / "a").mkdir()
    document, code = run_shim(runtime, tmp_path / "a", plan)
    assert (code, document["ok"], document.get("logs", [])) == (0, True, [])

    # A channel but no `stream` in the document (this request may not stream).
    async def with_directory_but_no_spec():
        async with LocalRelay(tmp_path / "ch") as relay:
            out = await asyncio.to_thread(
                run_shim, runtime, tmp_path / "b", plan, env=relay.env, stream=None
            )
            await relay.flush()
            return out, relay.records

    (tmp_path / "b").mkdir()
    (document, code), records = asyncio.run(with_directory_but_no_spec())
    assert (code, document["ok"], document.get("logs", []), records) == (0, True, [], [])


def _probe_logs(document) -> list[str]:
    return [line for line in document.get("logs", []) if not line.startswith("live view")]


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_context_streaming_is_true_only_with_a_channel_and_a_spec_and_cannot_be_assigned(
    runtime, tmp_path
):
    refused = ["assignment refused"]
    for name in ("on", "nokinds"):
        (tmp_path / name).mkdir()
    # A channel and a spec: true, and an assignment changes nothing.
    (document, code), _records, error = run_with_channel(runtime, tmp_path / "on", [["probe"]])
    assert (code, error) == (0, None)
    assert _probe_logs(document) == [
        "streaming=" + _lit(runtime, True),
        *refused,
        "after=" + _lit(runtime, True),
    ]

    # No channel (the tool has no live view, or it is switched off): false.
    (tmp_path / "none").mkdir()
    document, code = run_shim(runtime, tmp_path / "none", [["probe"]])
    assert code == 0
    assert _probe_logs(document) == [
        "streaming=" + _lit(runtime, False),
        *refused,
        "after=" + _lit(runtime, False),
    ]

    # A channel but no `stream` in the document (this request may not stream): false.
    async def without_spec():
        async with LocalRelay(tmp_path / "ch") as relay:
            return await asyncio.to_thread(
                run_shim, runtime, tmp_path / "nospec", [["probe"]], env=relay.env, stream=None
            )

    (tmp_path / "nospec").mkdir()
    document, code = asyncio.run(without_spec())
    assert code == 0
    assert _probe_logs(document)[0] == "streaming=" + _lit(runtime, False)

    # A spec that allows no kind: no channel in effect, false.
    (document, code), _records, _error = run_with_channel(
        runtime, tmp_path / "nokinds", [["probe"]], stream={**SPEC, "kinds": []}
    )
    assert _probe_logs(document)[0] == "streaming=" + _lit(runtime, False)


def _lit(runtime: str, value: bool) -> str:
    return str(value) if runtime == "python" else str(value).lower()


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_a_dead_relay_does_not_block_the_tool(runtime, tmp_path):
    async def go():
        async with LocalRelay(tmp_path / "ch") as relay:
            os.kill(int((relay.directory / "pid").read_text()), signal.SIGKILL)
            await asyncio.sleep(0.2)
            return await asyncio.wait_for(
                asyncio.to_thread(
                    run_shim, runtime, tmp_path, [["frame", 900], ["text", "x"]], env=relay.env
                ),
                30,
            )

    document, code = asyncio.run(go())
    assert (code, document["ok"]) == (0, True)


def test_the_python_shim_mirrors_the_runners_constants():
    spec = importlib.util.spec_from_file_location("_stream", PY_SHIM / "collhive" / "_stream.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.TEXT_MAX_CHARS == STREAM_TEXT_MAX_CHARS
    assert module.MAX_FPS_CEILING == STREAM_MAX_FPS_MAX
    assert module.MAX_FRAME_BYTES_CEILING == STREAM_MAX_FRAME_BYTES_MAX
    assert module.SPOOL_BACKLOG_FRAMES == STREAM_SPOOL_BACKLOG_FRAMES
    assert module.SPOOL_BACKLOG_FILES == STREAM_SPOOL_BACKLOG_FILES
    assert (module.SLOT_DIR, module.SLOT_RING_PREFIX) == (SLOT_DIR, SLOT_RING_PREFIX)
    assert module.SLOT_SEQ_FIRST == SLOT_SEQ_FIRST
    assert module.SLOT_SUFFIX_LENGTH == SLOT_SUFFIX_LENGTH


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_node_shim_mirrors_the_runners_constants():
    source = (NODE_SHIM / "run.mjs").read_text()
    assert f"const STREAM_TEXT_MAX_CHARS = {STREAM_TEXT_MAX_CHARS};" in source
    assert f"const STREAM_MAX_FPS_CEILING = {STREAM_MAX_FPS_MAX};" in source
    assert "const STREAM_MAX_FRAME_BYTES_CEILING = 2 * 1024 * 1024;" in source
    assert STREAM_MAX_FRAME_BYTES_MAX == 2 * 1024 * 1024
    assert f"const STREAM_SPOOL_BACKLOG_FRAMES = {STREAM_SPOOL_BACKLOG_FRAMES};" in source
    assert f"const STREAM_SPOOL_BACKLOG_FILES = {STREAM_SPOOL_BACKLOG_FILES};" in source
    assert f'const STREAM_SLOT_RING_PREFIX = "{SLOT_RING_PREFIX}";' in source
    assert f'path.join(dir, "{SLOT_DIR}")' in source
    assert f"const STREAM_SLOT_SEQ_FIRST = {SLOT_SEQ_FIRST};" in source
    assert f"const STREAM_SLOT_SUFFIX_LENGTH = {SLOT_SUFFIX_LENGTH};" in source


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_a_status_line_is_scrubbed_of_the_calls_secrets_like_a_log_line(runtime, tmp_path):
    context = {
        **CTX,
        "credential": {"scheme": "bearer", "value": "cred-value-9981"},
        "oauth_token": "oauth-token-4417",
        "secrets": {"API_KEY": "service-secret-5523"},
    }
    plan = [
        ["text", "using service-secret-5523 now"],
        ["sleep", 0.15],
        ["text", "token oauth-token-4417 and cred-value-9981"],
        ["sleep", 0.15],
        ["text", "a service-secre\tt-5523 with a control char inside is not that secret"],
    ]
    _, records, _ = run_with_channel(runtime, tmp_path, plan, context=context)
    lines = [r.data.decode() for r in records]
    assert lines[0] == "using [redacted] now"
    assert lines[1] == "token [redacted] and [redacted]"
    for line in lines:
        for secret in ("service-secret-5523", "oauth-token-4417", "cred-value-9981"):
            assert secret not in line


def stalled_channel(directory: Path):
    """A channel whose relay never reads (it is stopped or paused): the directory a relay makes,
    its bell held open so a writer's open succeeds, and a live pid. Returns the bell's fd."""
    (directory / "spool").mkdir(parents=True)
    (directory / "slot").mkdir()
    os.mkfifo(directory / "bell")
    (directory / "pid").write_text(f"{os.getpid()}\n")
    return os.open(directory / "bell", os.O_RDWR)


def spooled(directory: Path) -> list[str]:
    return sorted(p.name for p in (directory / "spool").iterdir())


def spooled_bytes(directory: Path) -> int:
    return sum(p.stat().st_size for p in (directory / "spool").iterdir())


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_a_shim_drops_instead_of_waiting_when_the_relay_is_behind(runtime, tmp_path):
    channel = tmp_path / "stalled"
    bell = stalled_channel(channel)
    try:
        plan = [
            item for _ in range(15) for item in (["frame", 3000], ["text", "line"], ["sleep", 0.11])
        ]
        env = {"COLLHIVE_STREAM": str(channel)}
        (document, code) = run_shim(runtime, tmp_path, plan, env=env)
    finally:
        os.close(bell)
    # It finished (nothing waited on the relay), and what is pending is a handful, not a flood.
    assert (code, document["ok"]) == (0, True)
    # (the bound is bytes: a few frames of the call's own size, SPEC's 4096, and one record over)
    assert 0 < spooled_bytes(channel) <= STREAM_SPOOL_BACKLOG_FRAMES * 4096 + 3100
    assert any("channel is behind" in line for line in document["logs"])


def test_collhive_stream_drops_instead_of_waiting_when_the_relay_is_behind(tmp_path):
    from backend.sandbox_runner.stream_channel import CLIENT_SCRIPT

    channel = tmp_path / "stalled"
    bell = stalled_channel(channel)
    client = tmp_path / "collhive-stream"
    client.write_text(CLIENT_SCRIPT)
    client.chmod(0o700)
    frame = tmp_path / "f.jpg"
    frame.write_bytes(jpeg_bytes())
    env = {
        **os.environ,
        "COLLHIVE_STREAM": str(channel),
        "COLLHIVE_STREAM_MAX_FRAME_BYTES": "1024",
    }
    try:
        for _ in range(12):  # each returns at once, whatever the relay is doing
            for argv in (["frame", str(frame)], ["text", "hello"]):
                done = subprocess.run([str(client), *argv], env=env, timeout=10, check=False)
                assert done.returncode == 0
        # `frames` keeps reading its input to the end (its writer is never made to wait) and
        # adds nothing past the bound.
        stream = jpeg_bytes() * 40
        done = subprocess.run(
            [str(client), "frames"], input=stream, env=env, timeout=20, check=False
        )
        assert done.returncode == 0
    finally:
        os.close(bell)
    assert 0 < spooled_bytes(channel) <= STREAM_SPOOL_BACKLOG_FRAMES * 1024 + 700


def jpeg_bytes() -> bytes:
    return b"\xff\xd8\xff\xda\x00\x02" + b"\x11" * 600 + b"\xff\xd9"


# --- the latest slot: a full spool never costs the tool's newest frame -------------------

FILL_SPEC = {**SPEC, "max_fps": 30, "max_frame_bytes": 2 * 1024 * 1024}
FIRST_SIZE = 100


def sized_jpeg(size: int) -> bytes:
    return jpeg_of_size(size)  # well-formed, so the splitter reads it back


def write_cli(tmp_path: Path) -> Path:
    from backend.sandbox_runner.stream_channel import CLIENT_SCRIPT

    client = tmp_path / "cli" / "collhive-stream"
    client.parent.mkdir(exist_ok=True)
    client.write_text(CLIENT_SCRIPT)
    client.chmod(0o700)
    return client


async def threaded(function, *arguments):
    """Run a blocking writer in a thread, bounded: a stuck writer fails the test, not the run."""
    try:
        return await asyncio.wait_for(asyncio.to_thread(function, *arguments), 90)
    except TimeoutError:
        raise AssertionError(f"{function.__name__} did not finish in 90 s") from None


def write_frames(runtime: str, relay: LocalRelay, tmp_path: Path, sizes: list[int]) -> None:
    """The frames of these sizes, written in order by *runtime* (a shim, or `collhive-stream`
    with `frame` / `frames`)."""
    env = {**relay.env, "COLLHIVE_STREAM_MAX_FRAME_BYTES": str(2 * 1024 * 1024)}
    if runtime in ("python", "node"):
        plan = [item for size in sizes for item in (["frame", size], ["sleep", 0.04])]
        document, code = run_shim(runtime, tmp_path, plan, env=relay.env, stream=FILL_SPEC)
        assert (code, document["ok"]) == (0, True)
        return
    client = write_cli(tmp_path)
    if runtime == "frame":
        for size in sizes:
            path = tmp_path / "one.jpg"
            path.write_bytes(sized_jpeg(size))
            assert (
                subprocess.run([str(client), "frame", str(path)], env=env, timeout=30).returncode
                == 0
            )
    else:
        # one process, a pipe: each frame is written on its own, a moment apart
        process = subprocess.Popen([str(client), "frames"], stdin=subprocess.PIPE, env=env)
        import time

        for size in sizes:
            process.stdin.write(sized_jpeg(size))
            process.stdin.flush()
            time.sleep(0.1)
        process.stdin.close()
        assert process.wait(timeout=60) == 0


def frame_sizes_of(relay: LocalRelay) -> list[int]:
    from backend.sandbox_runner.stream_channel import JpegSplitter

    splitter = JpegSplitter(2 * 1024 * 1024)
    sizes: list[int] = []
    for record in relay.records:
        if record.kind == "F":
            sizes.append(len(record.data))
        elif record.kind == "S":
            sizes.extend(len(f) for f in splitter.feed(record.data))
    return sizes


WRITERS = [*RUNTIMES, "frame", "frames"]


@pytest.mark.parametrize("runtime", WRITERS)
def test_a_frame_written_while_the_spool_is_full_is_the_one_kept(runtime, tmp_path):
    async def go():
        async with LocalRelay(tmp_path / "ch") as relay:
            spool = relay.directory / "spool"
            # A spool at its file limit that the relay knows nothing about (never rung).
            for index in range(STREAM_SPOOL_BACKLOG_FILES):
                (spool / f"stuck{index}").write_bytes(b"x")
            sizes = [FIRST_SIZE + index for index in range(5)]
            os.kill(relay._process.pid, signal.SIGSTOP)  # a relay that is behind
            await threaded(write_frames, runtime, relay, tmp_path, sizes)
            os.kill(relay._process.pid, signal.SIGCONT)
            await relay.flush()
            return frame_sizes_of(relay), relay.error, list((relay.directory / "slot").iterdir())

    sizes, error, slot_left = asyncio.run(go())
    assert error is None and not slot_left
    # The newest is delivered, last and whole (the older ones were replaced in the slot; a pipe
    # that delivered two frames in one read made one chunk of them, so they come together).
    assert sizes[-1] == FIRST_SIZE + 4 and sizes == sorted(sizes) and len(sizes) <= 2


@pytest.mark.parametrize("runtime", WRITERS)
def test_the_slot_keeps_the_order_the_frames_were_written_in(runtime, tmp_path):
    """Frames fill the spool of a stopped relay, the rest replace one another in the slot, and once
    the relay runs again the frames written later come after the slot's, never before."""

    async def go():
        async with LocalRelay(tmp_path / "ch") as relay:
            process = relay._process
            os.kill(process.pid, signal.SIGSTOP)
            total = STREAM_SPOOL_BACKLOG_FILES + 6
            first = [FIRST_SIZE + index for index in range(total)]
            await threaded(write_frames, runtime, relay, tmp_path, first)
            os.kill(process.pid, signal.SIGCONT)
            await relay.flush()
            after_first = frame_sizes_of(relay)
            later = [FIRST_SIZE + total + index for index in range(3)]
            await threaded(write_frames, runtime, relay, tmp_path, later)
            await relay.flush()
            return first, later, after_first, frame_sizes_of(relay), relay.error

    first, later, after_first, everything, error = asyncio.run(go())
    assert error is None
    assert after_first[-1] == first[-1], "the last frame written is the last one delivered"
    assert after_first == sorted(after_first), "never out of order"
    assert everything == sorted(everything) and everything[-1] == later[-1]
    assert everything[len(after_first) :] == later


def stick(spool: Path, label: str) -> None:
    """A spool at its file limit that the relay knows nothing about (never rung)."""
    for index in range(STREAM_SPOOL_BACKLOG_FILES):
        (spool / f"{label}{index}").write_bytes(b"x")


def unstick(spool: Path, label: str) -> None:
    for index in range(STREAM_SPOOL_BACKLOG_FILES):
        (spool / f"{label}{index}").unlink()


@pytest.mark.parametrize("runtime", WRITERS)
def test_a_frame_goes_to_the_slot_while_it_holds_an_older_one_even_if_the_spool_has_room(
    runtime, tmp_path
):
    async def go():
        async with LocalRelay(tmp_path / "ch") as relay:
            spool = relay.directory / "spool"
            pid = relay._process.pid
            os.kill(pid, signal.SIGSTOP)
            stick(spool, "a")
            await threaded(write_frames, runtime, relay, tmp_path, [FIRST_SIZE])
            unstick(spool, "a")  # the spool has room again, the slot still holds the first
            await threaded(write_frames, runtime, relay, tmp_path, [FIRST_SIZE + 1])
            os.kill(pid, signal.SIGCONT)
            await relay.flush()
            return frame_sizes_of(relay), relay.error

    sizes, error = asyncio.run(go())
    # The second frame replaced the first in the slot; it was not spooled ahead of it.
    assert error is None and sizes == [FIRST_SIZE + 1]


@pytest.mark.parametrize("runtime", WRITERS)
def test_a_stale_slot_ring_never_delivers_a_newer_frame_ahead_of_the_spool(runtime, tmp_path):
    """The relay is blocked in the middle of delivering the slot's frame while the bell holds the
    ring of a frame that replaced it; the writer then spools frames and fills the spool again,
    parking a newer one. Whatever the order of the rings, delivery is the order written."""
    big = 400 * 1024

    async def go():
        async with LocalRelay(tmp_path / "ch") as relay:
            spool, slot = relay.directory / "spool", relay.directory / "slot"
            pid = relay._process.pid
            os.kill(pid, signal.SIGSTOP)
            stick(spool, "a")
            await threaded(write_frames, runtime, relay, tmp_path, [big, big + 1])
            relay.pause_reading()
            # The relay is stopped: what the writers left is exactly known. One file in the
            # slot, the newer frame whole, and the bell holds the two rings written (a stale one
            # and its replacement: `slot-` + 13 digits + 8 characters + newline each).
            files = sorted(slot.iterdir())
            assert [f.stat().st_size for f in files] == [len(f"F {big + 1} 0\n") + big + 1], (
                f"the slot does not hold the newer frame alone\n{relay.describe()}"
            )
            assert relay.bell_pending() == 2 * len("slot-") + 2 * 21 + 2, (
                f"the bell does not hold the two rings\n{relay.describe()}"
            )
            os.kill(pid, signal.SIGCONT)
            # The relay takes the slot's frame and is stuck writing it: `taken` exists only while
            # it copies it, so it being there proves the relay is mid-delivery (blocked on the pipe,
            # which the fixture made the smallest the kernel allows).
            for _ in range(200):
                if (relay.directory / "taken").exists() and not list(slot.iterdir()):
                    break
                await asyncio.sleep(0.05)
            assert (relay.directory / "taken").exists(), (
                f"the relay is not mid-delivery\n{relay.describe()}"
            )
            assert not relay.records, (
                f"the relay delivered a frame it should be stuck writing\n{relay.describe()}"
            )
            unstick(spool, "a")
            await threaded(write_frames, runtime, relay, tmp_path, [300, 301])
            stick(spool, "b")
            await threaded(write_frames, runtime, relay, tmp_path, [400, 401])
            relay.resume_reading()
            await relay.flush()
            return frame_sizes_of(relay), relay.error

    sizes, error = asyncio.run(go())
    assert error is None
    assert sizes == [big + 1, 300, 301, 401]


def write_one(runtime: str, relay: LocalRelay, tmp_path: Path, size: int, label: str) -> None:
    """One writer process (its own directory), as one of several at once."""
    directory = tmp_path / label
    directory.mkdir()
    write_frames(runtime, relay, directory, [size])


@pytest.mark.parametrize("runtime", WRITERS)
def test_concurrent_writers_never_empty_the_slot_or_each_others_frames(runtime, tmp_path):
    """Several writers park at once while the relay is blocked: none removes another's frame
    (a writer removes only older ones), so the slot is never left empty, and what is delivered
    last is one of the newest batch."""

    async def go():
        async with LocalRelay(tmp_path / "ch") as relay:
            spool, slot = relay.directory / "spool", relay.directory / "slot"
            pid = relay._process.pid
            os.kill(pid, signal.SIGSTOP)
            stick(spool, "a")
            await threaded(write_frames, runtime, relay, tmp_path, [FIRST_SIZE])
            empty_after, newest_batch = 0, []
            for round_ in range(6):
                batch = [1000 + round_ * 10 + index for index in range(4)]
                await asyncio.gather(
                    *(
                        threaded(write_one, runtime, relay, tmp_path, size, f"w{size}")
                        for size in batch
                    )
                )
                empty_after += not list(slot.iterdir())
                newest_batch = batch
            os.kill(pid, signal.SIGCONT)
            await relay.flush()
            return frame_sizes_of(relay), relay.error, empty_after, newest_batch

    sizes, error, empty_after, newest_batch = asyncio.run(go())
    assert error is None and empty_after == 0, "a writer emptied the slot"
    assert sizes and sizes[-1] in newest_batch


def test_collhive_stream_keeps_a_slow_small_frame_whole_while_the_channel_is_full(tmp_path):
    """A frame written in small pieces (4 KiB, 20 ms apart: more reads than a count of 8) is one
    chunk, so when the spool is full it is parked whole and is the one kept."""
    import time

    async def go():
        async with LocalRelay(tmp_path / "ch") as relay:
            stick(relay.directory / "spool", "a")
            os.kill(relay._process.pid, signal.SIGSTOP)
            client = write_cli(tmp_path)
            env = {**relay.env, "COLLHIVE_STREAM_MAX_FRAME_BYTES": str(2 * 1024 * 1024)}
            process = subprocess.Popen([str(client), "frames"], stdin=subprocess.PIPE, env=env)
            process.stdin.write(sized_jpeg(500))
            process.stdin.flush()
            time.sleep(0.2)
            last = sized_jpeg(40 * 1024)
            for start in range(0, len(last), 4096):
                process.stdin.write(last[start : start + 4096])
                process.stdin.flush()
                time.sleep(0.02)
            process.stdin.close()
            assert process.wait(timeout=60) == 0
            os.kill(relay._process.pid, signal.SIGCONT)
            await relay.flush()
            return frame_sizes_of(relay), relay.error

    sizes, error = asyncio.run(go())
    assert error is None and sizes[-1] == 40 * 1024


# --- the slot cleanup itself: a writer removes only the files of a smaller sequence number ---

SEQ = 1000000000005
PLANTED = {
    f"{SEQ - 2}aaaaaaaa": True,  # smaller: removed
    f"{SEQ - 1}bbbbbbbb": True,  # smaller: removed
    f"{SEQ}cccccccc": False,  # equal (another writer's, concurrent): stays
    f"{SEQ + 2}dddddddd": False,  # larger (a newer frame): stays
    "junk": False,  # not a slot file: stays
    "xx12345678": False,  # no digits in front of the suffix: stays
    "short": False,
}


def plant(slots: Path) -> None:
    slots.mkdir()
    for name in PLANTED:
        (slots / name).write_bytes(b"x")


def test_the_python_shim_removes_only_the_older_slot_files(tmp_path):
    spec = importlib.util.spec_from_file_location("_stream", PY_SHIM / "collhive" / "_stream.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    plant(tmp_path / "slot")
    module.Stream._forget_older(str(tmp_path / "slot"), SEQ)
    assert sorted(p.name for p in (tmp_path / "slot").iterdir()) == sorted(
        name for name, removed in PLANTED.items() if not removed
    )


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_node_shim_removes_only_the_older_slot_files(tmp_path):
    source = (NODE_SHIM / "run.mjs").read_text()
    begin = source.index("// slot-cleanup:begin")
    end = source.index("// slot-cleanup:end")
    program = tmp_path / "cleanup.mjs"
    program.write_text(
        'import fs from "node:fs";\nimport path from "node:path";\n'
        f"const STREAM_SLOT_SUFFIX_LENGTH = {SLOT_SUFFIX_LENGTH};\n"
        + source[begin:end]
        + f"\nforgetOlder(process.argv[2], {SEQ});\n"
    )
    plant(tmp_path / "slot")
    done = subprocess.run(
        [NODE, str(program), str(tmp_path / "slot")], capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, done.stderr
    assert sorted(p.name for p in (tmp_path / "slot").iterdir()) == sorted(
        name for name, removed in PLANTED.items() if not removed
    )
