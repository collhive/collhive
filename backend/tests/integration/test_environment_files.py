"""Files in and out of execution-environment sessions:
the copy-in of a turn's attachments into /work/in, ``import_attachment``,
and the collection of /work/out after every call, through the real
dispatch, services and database with the runner faked
(``backend/tests/fixtures/environment_sessions.py``).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
import pytest_asyncio
from pydantic_ai import ModelRetry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.constants import (
    ENVIRONMENT_FILE_MAX_BYTES,
    ENVIRONMENT_OUTPUT_MAX_FILES,
    ENVIRONMENT_OUTPUT_MAX_TOTAL_BYTES,
)
from backend.conversations.attachments import AttachmentRef, is_sandbox_only_media_type
from backend.db.constants import AttachmentOrigin, TraceEventType
from backend.db.models.conversations import Conversation, MessageAttachment
from backend.db.models.environments import EnvironmentSessionFile
from backend.environments import dispatch
from backend.environments.context import (
    OutputCollector,
    SessionOwner,
    environment_status_cb,
    output_collector,
    session_owner,
)
from backend.sandbox_runner.schemas import ExecResponse
from backend.services import _conversations_persistence as persistence
from backend.tests.fixtures.environment_sessions import use_runner
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_environment_sessions import (
    ASYNC_URL,
    World,
    _sessions,
    _trace,
    _world,
)
from backend.tests.integration.test_user_personas_service import make_user


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


class FilesWorld(World):
    """A ``World`` whose calls carry the turn's attachment refs and collector."""

    async def attach(
        self,
        files: list[tuple[bytes, str, str | None]],
        *,
        conversation: Conversation | None = None,
    ) -> list[AttachmentRef]:
        """Store *files* as the attachments of a new user message and return the
        refs a turn would carry for them (this turn's, numbered from 0)."""
        conversation = conversation or self.conversation
        message = await persistence.persist_user_message(self.db, conversation, "files")
        await persistence.persist_message_attachments(self.db, message, files, self.user.id)
        ids = (
            (
                await self.db.execute(
                    select(MessageAttachment.id)
                    .where(MessageAttachment.message_id == message.id)
                    .order_by(MessageAttachment.created_at, MessageAttachment.id)
                )
            )
            .scalars()
            .all()
        )
        return [
            AttachmentRef(
                index=i,
                media_type=media_type,
                data=b"" if is_sandbox_only_media_type(media_type) else data,
                filename=filename,
                attachment_id=ids[i],
                data_available=not is_sandbox_only_media_type(media_type),
                byte_size=len(data),
                sandbox_only=is_sandbox_only_media_type(media_type),
            )
            for i, (data, media_type, filename) in enumerate(files)
        ]

    async def call_with(
        self,
        tool: str,
        args: dict | None = None,
        *,
        refs: list[AttachmentRef] | None = None,
        collector: OutputCollector | None = None,
        owner: SessionOwner | None = None,
    ) -> Any:
        async def send(frame: dict) -> None:
            self.frames.append(frame)

        token = environment_status_cb.set(send)
        try:
            with (
                session_owner(owner or self.owner),
                output_collector(collector),
                use_runner(self.runner),
            ):
                return await dispatch.dispatch_environment_tool(
                    self.env.id,
                    tool,
                    args or {},
                    user_id=self.user.id,
                    audit_event_id=self.audit_event_id,
                    seq_ref=self.seq,
                    attachment_refs=refs,
                )
        finally:
            environment_status_cb.reset(token)


async def _files_world(db) -> FilesWorld:
    base = await _world(db)
    w = FilesWorld(base.runner, base.env, base.user, base.conversation)
    w.db = db
    return w


def _sandbox_id(w: FilesWorld) -> str:
    return next(iter(w.runner.sandboxes))


# --- copy-in --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_first_call_copies_every_attachment_of_the_turn_into_work_in(db):
    w = await _files_world(db)
    refs = await w.attach(
        [
            (b"dxf-one", "application/dxf", "part.dxf"),
            (b"dxf-two", "application/dxf", "part.dxf"),
            (b"%PDF-1.7 hi", "application/pdf", "spec.pdf"),
        ]
    )

    result = await w.call_with("exec", {"command": "ls /work/in"}, refs=refs)

    sandbox = _sandbox_id(w)
    assert w.runner.files[sandbox]["/work/in/part.dxf"] == b"dxf-one"
    assert w.runner.files[sandbox]["/work/in/part (2).dxf"] == b"dxf-two"
    assert w.runner.files[sandbox]["/work/in/spec.pdf"] == b"%PDF-1.7 hi"
    # The copy ran before the command did.
    assert w.runner.calls.index("write_file") < w.runner.calls.index("exec")
    assert result["note"].startswith("Copied into /work/in: ")
    for entry in ("/work/in/part.dxf (7 B)", "/work/in/part (2).dxf (7 B)", "/work/in/spec.pdf"):
        assert entry in result["note"]
    trace = [(t, p) for t, p in await _trace(db, w.audit_event_id) if "file" in t]
    assert [t for t, _ in trace] == [TraceEventType.ENVIRONMENT_FILE_IN.value] * 3
    [row] = await _sessions(db, w.env.id)
    assert trace[0][1] == {
        "session_id": str(row.id),
        "name": "part.dxf",
        "size": 7,
        "media_type": "application/dxf",
        "source": "turn",
    }


@pytest.mark.asyncio
async def test_the_copy_is_idempotent_per_session_and_attachment(db):
    w = await _files_world(db)
    refs = await w.attach([(b"abc", "application/dxf", "a.dxf")])
    await w.call_with("exec", {"command": "true"}, refs=refs)
    writes = len(w.runner.writes)
    second = await w.call_with("exec", {"command": "true"}, refs=refs)
    third = await w.call_with("read_file", {"path": "in/a.dxf"}, refs=refs)
    assert len(w.runner.writes) == writes
    assert "Copied" not in second.get("note", "")
    assert third["content"] == "abc"
    rows = (await db.execute(select(EnvironmentSessionFile))).scalars().all()
    assert [r.path for r in rows] == ["/work/in/a.dxf"]


@pytest.mark.asyncio
async def test_a_new_session_gets_the_files_again(db):
    w = await _files_world(db)
    refs = await w.attach([(b"abc", "application/dxf", "a.dxf")])
    await w.call_with("exec", {"command": "true"}, refs=refs)
    w.runner.kill(_sandbox_id(w))
    result = await w.call_with("exec", {"command": "true"}, refs=refs)
    assert "Copied into /work/in: /work/in/a.dxf" in result["note"]
    assert w.runner.files[_sandbox_id(w)]["/work/in/a.dxf"] == b"abc"


@pytest.mark.asyncio
async def test_session_start_copies_the_turns_attachments_too(db):
    w = await _files_world(db)
    refs = await w.attach([(b"abc", "application/dxf", "a.dxf")])
    result = await w.call_with("session_start", refs=refs)
    assert result["status"] == "started"
    assert "Copied into /work/in: /work/in/a.dxf" in result["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("given", "landed"),
    [
        ("../../etc/passwd", "passwd"),
        ("-rf", "rf"),
        ("--help.txt", "help.txt"),
        ("a\tb.dxf", "ab.dxf"),
        ("dir/sub/x.dxf", "x.dxf"),
        (None, "attachment"),
        ("..", "attachment"),
    ],
)
async def test_the_copied_name_is_sanitised(db, given, landed):
    w = await _files_world(db)
    refs = await w.attach([(b"abc", "application/dxf", given)])
    await w.call_with("exec", {"command": "true"}, refs=refs)
    assert list(w.runner.files[_sandbox_id(w)]) == [f"/work/in/{landed}"]


@pytest.mark.asyncio
async def test_a_failed_copy_is_reported_not_fatal_and_tried_again(db):
    w = await _files_world(db)
    refs = await w.attach([(b"abc", "application/dxf", "a.dxf")])
    from backend.sandbox_runner.client import SandboxRunnerRequestError

    real = w.runner.write_file

    async def refusing(sandbox_id, path, data):
        raise SandboxRunnerRequestError(413, "the file is larger than 1 bytes")

    w.runner.write_file = refusing  # type: ignore[method-assign]
    result = await w.call_with("exec", {"command": "true"}, refs=refs)
    assert result["exit_code"] == 0
    assert "Could not copy a.dxf into /work/in" in result["note"]
    w.runner.write_file = real  # type: ignore[method-assign]
    again = await w.call_with("exec", {"command": "true"}, refs=refs)
    assert "Copied into /work/in: /work/in/a.dxf" in again["note"]


# --- import_attachment ----------------------------------------------------------------------


def _earlier(ref: AttachmentRef, index: int) -> AttachmentRef:
    return AttachmentRef(
        index=index,
        media_type=ref.media_type,
        data=b"",
        filename=ref.filename,
        attachment_id=ref.attachment_id,
        data_available=False,
        byte_size=ref.byte_size,
        earlier_turn=True,
    )


@pytest.mark.asyncio
async def test_import_attachment_copies_an_earlier_file(db):
    w = await _files_world(db)
    old = await w.attach([(b"old-bytes", "application/dxf", "old.dxf")])
    new = await w.attach([(b"n", "application/dxf", "new.dxf")])
    refs = [*new, _earlier(old[0], 1)]

    result = await w.call_with("import_attachment", {"attachment": "<attachment:1>"}, refs=refs)

    assert result == {
        "status": "imported",
        "path": "/work/in/old.dxf",
        "size_bytes": 9,
        # this turn's own attachment came along with the first call
        "note": "Copied into /work/in: /work/in/new.dxf (1 B).",
    }
    assert w.runner.files[_sandbox_id(w)]["/work/in/old.dxf"] == b"old-bytes"
    trace = [p for t, p in await _trace(db, w.audit_event_id) if t == "environment_file_in"]
    sources = [(p["name"], p["source"]) for p in trace]
    assert ("old.dxf", "import") in sources and ("new.dxf", "turn") in sources


@pytest.mark.asyncio
async def test_import_attachment_takes_an_optional_path_under_work_in(db):
    w = await _files_world(db)
    old = await w.attach([(b"data", "application/dxf", "old.dxf")])
    refs = [_earlier(old[0], 0)]

    result = await w.call_with(
        "import_attachment", {"attachment": "<attachment:0>", "path": "cad/part.dxf"}, refs=refs
    )
    assert result["path"] == "/work/in/cad/part.dxf"
    assert w.runner.files[_sandbox_id(w)]["/work/in/cad/part.dxf"] == b"data"

    # Another file may not take the path.
    other = await w.attach([(b"other", "application/dxf", "o.dxf")])
    refs = [_earlier(old[0], 0), _earlier(other[0], 1)]
    with pytest.raises(ModelRetry, match="already used"):
        await w.call_with(
            "import_attachment",
            {"attachment": "<attachment:1>", "path": "/work/in/cad/part.dxf"},
            refs=refs,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path", ["../out/x", "/work/out/x", "/etc/passwd", "a/../../x", "/work/in", "/work/inx/y"]
)
async def test_import_attachment_refuses_a_path_outside_work_in(db, path):
    w = await _files_world(db)
    old = await w.attach([(b"data", "application/dxf", "old.dxf")])
    with pytest.raises(ModelRetry, match="not under /work/in"):
        await w.call_with(
            "import_attachment",
            {"attachment": "<attachment:0>", "path": path},
            refs=[_earlier(old[0], 0)],
        )
    assert w.runner.created == []  # refused before any session started


@pytest.mark.asyncio
async def test_importing_twice_reports_the_file_is_already_there(db):
    w = await _files_world(db)
    old = await w.attach([(b"data", "application/dxf", "old.dxf")])
    refs = [_earlier(old[0], 0)]
    await w.call_with("import_attachment", {"attachment": "<attachment:0>"}, refs=refs)
    writes = len(w.runner.writes)
    again = await w.call_with("import_attachment", {"attachment": "<attachment:0>"}, refs=refs)
    assert again["status"] == "already_present"
    assert again["path"] == "/work/in/old.dxf"
    assert len(w.runner.writes) == writes


@pytest.mark.asyncio
async def test_import_attachment_refuses_another_conversations_attachment(db):
    w = await _files_world(db)
    other_user = await make_user(db)
    other_conversation = Conversation(user_id=other_user.id)
    db.add(other_conversation)
    await db.flush()
    stranger_world = await _files_world(db)
    foreign = await stranger_world.attach(
        [(b"secret", "application/dxf", "secret.dxf")], conversation=other_conversation
    )
    # A ref naming a foreign attachment (however it got there) is not honoured.
    ref = _earlier(foreign[0], 0)
    with pytest.raises(ModelRetry, match="not available in this conversation"):
        await w.call_with("import_attachment", {"attachment": "<attachment:0>"}, refs=[ref])
    assert all(
        b"secret" not in data for files in w.runner.files.values() for data in files.values()
    )

    # The same user's OTHER conversation is not this one either.
    mine_elsewhere = Conversation(user_id=w.user.id)
    db.add(mine_elsewhere)
    await db.flush()
    other_mine = await w.attach(
        [(b"mine", "application/dxf", "m.dxf")], conversation=mine_elsewhere
    )
    with pytest.raises(ModelRetry, match="not available in this conversation"):
        await w.call_with(
            "import_attachment", {"attachment": "<attachment:0>"}, refs=[_earlier(other_mine[0], 0)]
        )
    assert all(b"mine" not in data for files in w.runner.files.values() for data in files.values())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token", ["<attachment:9>", "attachment:0", "x<attachment:0>", "<attachment:0>x", "/work/in/a"]
)
async def test_import_attachment_refuses_a_bad_token(db, token):
    w = await _files_world(db)
    refs = await w.attach([(b"data", "application/dxf", "a.dxf")])
    with pytest.raises(ModelRetry):
        await w.call_with("import_attachment", {"attachment": token}, refs=refs)


@pytest.mark.asyncio
async def test_import_attachment_with_no_attachments_says_so(db):
    w = await _files_world(db)
    with pytest.raises(ModelRetry, match="no attachments to import"):
        await w.call_with("import_attachment", {"attachment": "<attachment:0>"}, refs=[])


@pytest.mark.asyncio
async def test_import_attachment_is_refused_in_an_automation_run(db):
    w = await _files_world(db)
    run_owner = SessionOwner(automation_run_id=uuid.uuid4())
    with pytest.raises(ModelRetry, match="only inside a conversation"):
        await w.call_with("import_attachment", {"attachment": "<attachment:0>"}, owner=run_owner)
    assert w.runner.created == []


@pytest.mark.asyncio
async def test_import_attachment_takes_no_unknown_argument(db):
    w = await _files_world(db)
    refs = await w.attach([(b"data", "application/dxf", "a.dxf")])
    with pytest.raises(ModelRetry, match="Unknown argument"):
        await w.call_with(
            "import_attachment", {"attachment": "<attachment:0>", "bytes": "x"}, refs=refs
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("exec", {"command": "<attachment:0>"}),
        ("write_file", {"path": "a.txt", "content": "<attachment:0>"}),
        ("convert", {"input": "<attachment:0>", "width": 5}),
    ],
)
async def test_a_token_in_any_other_environment_tool_is_refused_never_substituted(db, tool, args):
    w = await _files_world(db)
    refs = await w.attach([(b"data", "application/dxf", "a.dxf")])
    with pytest.raises(ModelRetry, match="only import_attachment takes"):
        await w.call_with(tool, args, refs=refs)
    assert w.runner.created == [] and w.runner.execs == []


# --- collection of /work/out -----------------------------------------------------------------


def _write_out(w: FilesWorld, name: str, data: bytes) -> None:
    w.runner.put(_sandbox_id(w), f"/work/out/{name}", data)


@pytest.mark.asyncio
async def test_new_files_in_work_out_are_collected_sniffed_and_moved(db):
    w = await _files_world(db)
    collector = OutputCollector()
    await w.call_with("session_start", collector=collector)
    # The extension lies in both directions: the bytes decide.
    _write_out(w, "plan.txt", PNG)
    _write_out(w, "chart.png", SVG)
    _write_out(w, "notes.md", b"# hello\n")
    _write_out(w, "blob.bin", b"\x00\x01\x02\x03")

    result = await w.call_with("exec", {"command": "true"}, collector=collector)

    got = {f.name: f.media_type for f in collector.files}
    assert got == {
        "plan.txt": "image/png",
        "chart.png": "image/svg+xml",
        "notes.md": "text/plain",
        "blob.bin": "application/octet-stream",
    }
    assert {f.name: f.data for f in collector.files}["plan.txt"] == PNG
    sandbox = _sandbox_id(w)
    assert not [
        p for p in w.runner.files[sandbox] if p.startswith("/work/out/") and "/.delivered/" not in p
    ]
    delivered_paths = {p for p in w.runner.files[sandbox] if "/.delivered/" in p}
    # each delivery has a directory of its own: .delivered/<id>/<name>
    assert {p.rsplit("/", 1)[1] for p in delivered_paths} == set(got)
    assert all(p.count("/") == 5 for p in delivered_paths)
    assert result["note"].startswith("Delivered to the user with your answer: ")
    assert "plan.txt (" in result["note"] and "blob.bin (" in result["note"]
    assert {d["name"]: d["media_type"] for d in result["delivered"]} == got
    trace = [p for t, p in await _trace(db, w.audit_event_id) if t == "environment_file_out"]
    assert {p["name"] for p in trace} == set(got)
    assert all(p["source"] == "turn" and p["session_id"] for p in trace)
    by_name = {p["name"]: p for p in trace}
    assert by_name["plan.txt"]["media_type"] == "image/png"
    assert by_name["plan.txt"]["size"] == len(PNG)


@pytest.mark.asyncio
async def test_a_collected_file_is_not_collected_twice(db):
    w = await _files_world(db)
    collector = OutputCollector()
    await w.call_with("session_start", collector=collector)
    _write_out(w, "a.txt", b"one")
    await w.call_with("exec", {"command": "true"}, collector=collector)
    second = await w.call_with("exec", {"command": "true"}, collector=collector)
    assert [f.name for f in collector.files] == ["a.txt"]
    assert "Delivered" not in second.get("note", "")
    assert "delivered" not in second
    # The same name written again with other content is a new file.
    _write_out(w, "a.txt", b"two!")
    await w.call_with("exec", {"command": "true"}, collector=collector)
    assert [f.data for f in collector.files] == [b"one", b"two!"]


@pytest.mark.asyncio
async def test_a_file_that_cannot_be_moved_is_never_delivered_not_even_once(db):
    """Moved first, read from the moved copy, delivered only after a
    successful move — across three turns a stuck file is neither delivered
    nor re-delivered, and the note says why."""
    w = await _files_world(db)
    await w.call_with("session_start")
    _write_out(w, "stuck.txt", b"x")
    w.runner.fail_moves = True
    notes = []
    for _turn in range(3):
        collector = OutputCollector()
        result = await w.call_with("exec", {"command": "true"}, collector=collector)
        assert collector.files == []
        notes.append(result.get("note", ""))
    assert all("stuck.txt" in n and "could not be moved" in n for n in notes)
    assert "/work/out/stuck.txt" in w.runner.files[_sandbox_id(w)]
    # Once the move works, the same file is delivered exactly once.
    w.runner.fail_moves = False
    collector = OutputCollector()
    await w.call_with("exec", {"command": "true"}, collector=collector)
    await w.call_with("exec", {"command": "true"}, collector=collector)
    assert [f.name for f in collector.files] == ["stuck.txt"]


@pytest.mark.asyncio
async def test_a_stray_delivered_file_is_not_a_deliverable(db):
    w = await _files_world(db)
    collector = OutputCollector()
    await w.call_with("session_start", collector=collector)
    _write_out(w, ".delivered", b"i am a file")
    result = await w.call_with("exec", {"command": "true"}, collector=collector)
    assert collector.files == [] and "delivered" not in result


@pytest.mark.asyncio
async def test_no_collector_means_nothing_is_listed(db):
    w = await _files_world(db)
    await w.call_with("session_start")
    _write_out(w, "a.txt", b"x")
    result = await w.call_with("exec", {"command": "true"})
    assert w.runner.listings == []
    assert "delivered" not in result
    assert "/work/out/a.txt" in w.runner.files[_sandbox_id(w)]


@pytest.mark.asyncio
async def test_at_most_ten_files_are_delivered_and_the_rest_are_reported(db):
    w = await _files_world(db)
    collector = OutputCollector()
    await w.call_with("session_start", collector=collector)
    for i in range(ENVIRONMENT_OUTPUT_MAX_FILES + 2):
        _write_out(w, f"f{i:02d}.txt", b"x")

    result = await w.call_with("exec", {"command": "true"}, collector=collector)

    assert len(collector.files) == ENVIRONMENT_OUTPUT_MAX_FILES
    assert "Not delivered:" in result["note"] and "(left in /work/out)" in result["note"]
    assert "f10.txt" in result["note"] and "f11.txt" in result["note"]
    assert f"no more than {ENVIRONMENT_OUTPUT_MAX_FILES} files" in result["note"]
    assert len(result["delivered"]) == ENVIRONMENT_OUTPUT_MAX_FILES
    # The skipped ones stay where they are, and are reported once.
    sandbox = _sandbox_id(w)
    assert "/work/out/f10.txt" in w.runner.files[sandbox]
    again = await w.call_with("exec", {"command": "true"}, collector=collector)
    assert "Not delivered" not in again.get("note", "")


@pytest.mark.asyncio
async def test_a_file_over_the_per_file_limit_is_skipped_with_a_note(db):
    w = await _files_world(db)
    collector = OutputCollector()
    await w.call_with("session_start", collector=collector)
    _write_out(w, "huge.bin", b"\x00" * (ENVIRONMENT_FILE_MAX_BYTES + 1))
    _write_out(w, "ok.txt", b"fine")

    result = await w.call_with("exec", {"command": "true"}, collector=collector)

    assert [f.name for f in collector.files] == ["ok.txt"]
    assert "huge.bin" in result["note"] and "over the 32 MB limit" in result["note"]
    assert ("read_file", "huge.bin") not in [(c, p) for c, p in []]
    assert not [r for r in w.runner.reads if r[1].endswith("huge.bin")]  # never read


@pytest.mark.asyncio
async def test_a_file_at_exactly_the_per_file_limit_is_delivered(db):
    w = await _files_world(db)
    collector = OutputCollector()
    await w.call_with("session_start", collector=collector)
    _write_out(w, "edge.bin", b"\x00" * ENVIRONMENT_FILE_MAX_BYTES)
    await w.call_with("exec", {"command": "true"}, collector=collector)
    assert [f.name for f in collector.files] == ["edge.bin"]


@pytest.mark.asyncio
async def test_files_over_the_total_limit_are_skipped(db):
    w = await _files_world(db)
    collector = OutputCollector()
    await w.call_with("session_start", collector=collector)
    size = 30 * 1024 * 1024  # each within 32 MiB; three exceed 64 MiB together
    for name in ("a.bin", "b.bin", "c.bin"):
        _write_out(w, name, b"\x00" * size)

    result = await w.call_with("exec", {"command": "true"}, collector=collector)

    assert [f.name for f in collector.files] == ["a.bin", "b.bin"]
    assert collector.total_bytes <= ENVIRONMENT_OUTPUT_MAX_TOTAL_BYTES
    assert "c.bin" in result["note"] and "total per answer" in result["note"]
    assert "/work/out/c.bin" in w.runner.files[_sandbox_id(w)]  # left in place


@pytest.mark.asyncio
async def test_collection_is_per_collector(db):
    """A new turn (a new collector) delivers what an earlier turn skipped."""
    w = await _files_world(db)
    first = OutputCollector()
    await w.call_with("session_start", collector=first)
    for i in range(ENVIRONMENT_OUTPUT_MAX_FILES + 1):
        _write_out(w, f"f{i:02d}.txt", b"x")
    await w.call_with("exec", {"command": "true"}, collector=first)
    assert len(first.files) == ENVIRONMENT_OUTPUT_MAX_FILES
    second = OutputCollector()
    result = await w.call_with("exec", {"command": "true"}, collector=second)
    assert [f.name for f in second.files] == ["f10.txt"]
    assert "Delivered to the user" in result["note"]


@pytest.mark.asyncio
async def test_session_end_delivers_what_is_in_work_out_first(db):
    w = await _files_world(db)
    collector = OutputCollector()
    await w.call_with("session_start", collector=collector)
    _write_out(w, "final.txt", b"bye")
    result = await w.call_with("session_end", collector=collector)
    assert result["status"] == "ended"
    assert [f.name for f in collector.files] == ["final.txt"]
    assert "final.txt" in result["note"]


@pytest.mark.asyncio
async def test_a_destroyed_sandbox_delivers_nothing(db):
    w = await _files_world(db)
    collector = OutputCollector()
    await w.call_with("session_start", collector=collector)
    _write_out(w, "a.txt", b"x")
    w.runner.exec_outcome = "sandbox_destroyed"
    await w.call_with("exec", {"command": "x"}, collector=collector)
    assert collector.files == []


@pytest.mark.asyncio
async def test_collection_covers_every_tool_not_only_exec(db):
    w = await _files_world(db)
    collector = OutputCollector()
    await w.call_with("session_start", collector=collector)
    w.runner.exec_result = lambda argv: (
        w.runner.put(_sandbox_id(w), "/work/out/converted.png", PNG)
        or ExecResponse(outcome="completed", exit_code=0, stdout="", stderr="")
    )
    result = await w.call_with("convert", {"input": "a.png", "width": 5}, collector=collector)
    assert [f.name for f in collector.files] == ["converted.png"]
    assert result["delivered"][0]["media_type"] == "image/png"
    # write_file into /work/out is delivered too.
    await w.call_with("write_file", {"path": "out/w.txt", "content": "hi"}, collector=collector)
    assert "w.txt" in [f.name for f in collector.files]


@pytest.mark.asyncio
async def test_the_delivered_name_is_sanitised(db):
    w = await _files_world(db)
    collector = OutputCollector()
    await w.call_with("session_start", collector=collector)
    _write_out(w, "-rf..txt", b"x")
    await w.call_with("exec", {"command": "true"}, collector=collector)
    assert [f.name for f in collector.files] == ["rf.txt"]


@pytest.mark.asyncio
async def test_a_listing_failure_delivers_nothing_and_does_not_fail_the_call(db):
    w = await _files_world(db)
    collector = OutputCollector()
    await w.call_with("session_start", collector=collector)
    from backend.sandbox_runner.client import SandboxRunnerUnavailableError

    async def broken(sandbox_id, path):
        raise SandboxRunnerUnavailableError("down")

    w.runner.list_files = broken  # type: ignore[method-assign]
    result = await w.call_with("exec", {"command": "true"}, collector=collector)
    assert result["exit_code"] == 0 and collector.files == []


def test_the_stored_origin_values():
    assert {o.value for o in AttachmentOrigin} == {"upload", "sandbox_output"}


@pytest.mark.asyncio
async def test_read_file_of_a_binary_file_returns_text_without_nul(db):
    """An attachment in /work/in may be binary; the result is stored as JSON
    in the trace, which Postgres refuses with a NUL in it."""
    w = await _files_world(db)
    refs = await w.attach([(b"AC1027\x00\x01\x02binary\x00", "application/dxf", "a.dwg")])
    result = await w.call_with("read_file", {"path": "in/a.dwg"}, refs=refs)
    assert "\x00" not in result["content"]
    assert result["content"].startswith("AC1027")
    assert result["size_bytes"] == 16


@pytest.mark.asyncio
async def test_import_with_a_path_copies_an_already_copied_attachment_there_too(db):
    w = await _files_world(db)
    old = await w.attach([(b"data", "application/dxf", "old.dxf")])
    refs = [_earlier(old[0], 0)]
    first = await w.call_with("import_attachment", {"attachment": "<attachment:0>"}, refs=refs)
    assert first["path"] == "/work/in/old.dxf"
    second = await w.call_with(
        "import_attachment", {"attachment": "<attachment:0>", "path": "cad/part.dxf"}, refs=refs
    )
    assert second["status"] == "imported" and second["path"] == "/work/in/cad/part.dxf"
    files = w.runner.files[_sandbox_id(w)]
    assert files["/work/in/old.dxf"] == b"data" and files["/work/in/cad/part.dxf"] == b"data"
    # The first record is kept: a plain import still finds the first copy.
    third = await w.call_with("import_attachment", {"attachment": "<attachment:0>"}, refs=refs)
    assert third["status"] == "already_present" and third["path"] == "/work/in/old.dxf"
    # Writing it again to the same explicit path is allowed (a rewrite).
    again = await w.call_with(
        "import_attachment", {"attachment": "<attachment:0>", "path": "cad/part.dxf"}, refs=refs
    )
    assert again["status"] == "imported"
    # ... but a path another attachment holds is refused.
    other = await w.attach([(b"other", "application/dxf", "o.dxf")])
    with pytest.raises(ModelRetry, match="already used"):
        await w.call_with(
            "import_attachment",
            {"attachment": "<attachment:1>", "path": "old.dxf"},
            refs=[_earlier(old[0], 0), _earlier(other[0], 1)],
        )


@pytest.mark.asyncio
async def test_read_conversation_attachment_is_scoped_to_the_owner_and_the_conversation(db):
    from backend.services import environment_files as svc

    w = await _files_world(db)
    [ref] = await w.attach([(b"mine", "application/dxf", "m.dxf")])
    ok = await svc.read_conversation_attachment(
        conversation_id=w.conversation.id, user_id=w.user.id, attachment_id=ref.attachment_id
    )
    assert ok is not None and ok.data == b"mine"
    other_user = await make_user(db)
    # Same conversation id, someone else's user id: nothing.
    assert (
        await svc.read_conversation_attachment(
            conversation_id=w.conversation.id,
            user_id=other_user.id,
            attachment_id=ref.attachment_id,
        )
        is None
    )
    # The owner's right id with another conversation: nothing.
    elsewhere = Conversation(user_id=w.user.id)
    db.add(elsewhere)
    await db.flush()
    assert (
        await svc.read_conversation_attachment(
            conversation_id=elsewhere.id, user_id=w.user.id, attachment_id=ref.attachment_id
        )
        is None
    )


@pytest.mark.asyncio
async def test_copying_onto_a_message_takes_only_the_owners_own_attachments(db):
    from backend.services import environment_files as svc

    w = await _files_world(db)
    [mine] = await w.attach([(b"mine", "text/plain", "m.txt")])
    stranger = await make_user(db)
    their_conv = Conversation(user_id=stranger.id)
    db.add(their_conv)
    await db.flush()
    theirs_msg = await persistence.persist_user_message(db, their_conv, "x")
    [theirs] = await persistence.persist_message_attachments(
        db, theirs_msg, [(b"theirs", "text/plain", "t.txt")], stranger.id
    )
    target = await persistence.persist_assistant_message(db, w.conversation, "reply")
    copies = await svc.copy_attachments_to_message(
        db,
        attachment_ids=[mine.attachment_id, theirs.id],
        message_id=target.id,
        user_id=w.user.id,
    )
    await db.flush()
    assert [c.filename for c in copies] == ["m.txt"]


@pytest.mark.asyncio
async def test_a_command_that_prints_nul_does_not_poison_the_trace_row(db):
    w = await _files_world(db)
    w.runner.exec_result = lambda argv: ExecResponse(
        outcome="completed", exit_code=0, stdout="a\x00b", stderr="c\x00d"
    )
    result = await w.call_with("exec", {"command": "printf"})
    assert "\x00" not in result["stdout"] and "\x00" not in result["stderr"]
    assert result["stdout"].startswith("a") and result["stdout"].endswith("b")


def test_a_sandbox_only_or_earlier_token_is_never_substituted_into_another_tool():
    """The bytes of such a ref are not held — it must be refused, never
    substituted as an empty base64 string."""
    from backend.agents.groups.base import _substitute_attachment_tokens

    sandbox_only = AttachmentRef(
        index=0,
        media_type="application/dxf",
        data=b"",
        filename="a.dxf",
        data_available=False,
        sandbox_only=True,
    )
    earlier = AttachmentRef(
        index=1,
        media_type="application/pdf",
        data=b"",
        filename="old.pdf",
        data_available=False,
        earlier_turn=True,
    )
    for token in ("<attachment:0>", "<attachment:1>"):
        with pytest.raises(ModelRetry, match="execution environment"):
            _substitute_attachment_tokens({"content": token}, [sandbox_only, earlier])
    readable = AttachmentRef(index=2, media_type="text/plain", data=b"hi", filename="a.txt")
    out = _substitute_attachment_tokens({"content": "<attachment:2>"}, [readable])
    assert out == {"content": "aGk="}
