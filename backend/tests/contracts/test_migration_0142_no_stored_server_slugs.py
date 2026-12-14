"""Migration 0142 — no stored slugs: ``mcp_servers.name`` dropped, display names
unique, audit rows carry the server id (decision 2026-10-20).

Its own module (the 0130 / 0134 / 0138 tests' reasoning). Fresh schema, the
assigned test database, a real up/down/up.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text
INDEX = "ux_mcp_servers_display_name_lower"


def _server(conn, name: str, display: str, created: str) -> uuid.UUID:
    sid = uuid.uuid4()
    conn.execute(
        T(
            "INSERT INTO mcp_servers (id, name, display_name, base_url, created_at) "
            "VALUES (:i, :n, :d, 'https://x.example', :c)"
        ),
        {"i": sid, "n": name, "d": display, "c": created},
    )
    return sid


def _user(conn) -> uuid.UUID:
    uid = uuid.uuid4()
    conn.execute(
        T(
            "INSERT INTO users (id, email, display_name, sso_subject, role) "
            "VALUES (:id, :e, 'U', :s, 'user')"
        ),
        {"id": uid, "e": f"{uid}@t.local", "s": f"sub-{uid}"},
    )
    return uid


def _call(conn, user_id, mcp_server: str | None, mcp_tool: str | None = None) -> uuid.UUID:
    cid = uuid.uuid4()
    conn.execute(
        T(
            "INSERT INTO audit_tool_calls (id, user_id, user_role, status, mcp_server, mcp_tool) "
            "VALUES (:i, :u, 'user', 'success', :s, :t)"
        ),
        {"i": cid, "u": user_id, "s": mcp_server, "t": mcp_tool},
    )
    return cid


def _step(conn, call_id, position: int, mcp_server: str) -> uuid.UUID:
    sid = uuid.uuid4()
    conn.execute(
        T(
            "INSERT INTO audit_tool_call_steps (id, audit_tool_call_id, position, skill_group, "
            "mcp_server, mcp_tool, status, response_summary, latency_ms) "
            "VALUES (:i, :c, :p, 'g', :s, 't', 'success', '', 1)"
        ),
        {"i": sid, "c": call_id, "p": position, "s": mcp_server},
    )
    return sid


def test_0142_dedupes_names_backfills_audit_ids_drops_the_column_and_round_trips(
    capsys, migrated_db
):
    db = migrated_db("0141")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            # Oldest keeps "Acme CRM"; the case-variant and the exact twin are renamed.
            first = _server(conn, "acme-crm", "Acme CRM", "2026-01-01")
            second = _server(conn, "acme-crm-2", "acme crm", "2026-01-02")
            third = _server(conn, "acme-crm-3", "Acme CRM", "2026-01-03")
            # "Acme CRM (2)" is already taken by a different server.
            user = user_for_consult = _user(conn)
            taken = _server(conn, "other", "Acme CRM (2)", "2026-01-04")
            blank = _server(conn, "blank-name", "  ", "2026-01-05")
            # Whitespace variant: trimmed first, so it collides with "Acme CRM" too.
            spaced = _server(conn, "acme-spaced", "Acme CRM ", "2026-01-06")
            # A consulted persona's row whose recorded text equals a server's old name.
            call_consult = _call(conn, user_for_consult, "acme-crm", "consult_persona")
            call_a = _call(conn, user, "acme-crm")
            call_b = _call(conn, user, "acme-crm-2")
            call_gone = _call(conn, user, "deleted-server")
            call_persona = _call(conn, user, "Some Persona")
            call_none = _call(conn, user, None)
            step_a = _step(conn, call_a, 0, "acme-crm-3")
            step_gone = _step(conn, call_gone, 0, "deleted-server")

        command.upgrade(db.cfg, "0142")

        with engine.connect() as conn:
            names = {
                r.id: r.display_name
                for r in conn.execute(T("SELECT id, display_name FROM mcp_servers"))
            }
            assert names[first] == "Acme CRM"
            assert names[second] == "acme crm (3)"  # (2) is taken, so the next free
            assert names[third] == "Acme CRM (4)"
            assert names[taken] == "Acme CRM (2)"
            assert names[spaced] == "Acme CRM (5)"  # trimmed, then deduped like the rest
            assert names[blank] == "blank-name"  # a blank label falls back to the old name
            cols = {
                r[0]
                for r in conn.execute(
                    T(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'mcp_servers'"
                    )
                )
            }
            assert "name" not in cols
            assert (
                conn.execute(
                    T("SELECT count(*) FROM pg_indexes WHERE indexname = :i"), {"i": INDEX}
                ).scalar_one()
                == 1
            )
            assert (
                conn.execute(
                    T("SELECT count(*) FROM pg_constraint WHERE conname = 'mcp_servers_name_key'")
                ).scalar_one()
                == 0
            )

            def server_id(table: str, row_id):
                return conn.execute(
                    T(f"SELECT mcp_server_id FROM {table} WHERE id = :i"), {"i": row_id}
                ).scalar_one()

            assert server_id("audit_tool_calls", call_a) == first
            assert server_id("audit_tool_calls", call_b) == second
            assert server_id("audit_tool_calls", call_gone) is None
            assert server_id("audit_tool_calls", call_persona) is None
            assert server_id("audit_tool_calls", call_none) is None
            assert server_id("audit_tool_calls", call_consult) is None
            assert server_id("audit_tool_call_steps", step_a) == third
            assert server_id("audit_tool_call_steps", step_gone) is None
            # The recorded text is left as written.
            assert (
                conn.execute(
                    T("SELECT mcp_server FROM audit_tool_calls WHERE id = :i"), {"i": call_gone}
                ).scalar_one()
                == "deleted-server"
            )

        out = capsys.readouterr().out
        assert "'Acme CRM' was already taken" in out
        assert "'Acme CRM (4)'" in out

        # The index is case-insensitive.
        with engine.connect() as conn:
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                conn.execute(
                    T(
                        "INSERT INTO mcp_servers (id, display_name, base_url) "
                        "VALUES (gen_random_uuid(), 'ACME crm', 'https://y.example')"
                    )
                )
            conn.rollback()

        # Deleting a server clears the audit link, never the row.
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM mcp_servers WHERE id = :i"), {"i": first})
            assert server_id_none(conn, call_a)

        command.downgrade(db.cfg, "0141")
        with engine.connect() as conn:
            slugs = {
                r.display_name: r.name
                for r in conn.execute(T("SELECT display_name, name FROM mcp_servers"))
            }
            assert slugs["acme crm (3)"] == "acme-crm-3"
            assert slugs["Acme CRM (4)"] == "acme-crm-4"
            assert slugs["Acme CRM (2)"] == "acme-crm-2"
            assert len(set(slugs.values())) == len(slugs)
            assert (
                conn.execute(
                    T(
                        "SELECT count(*) FROM information_schema.columns WHERE "
                        "table_name = 'audit_tool_calls' AND column_name = 'mcp_server_id'"
                    )
                ).scalar_one()
                == 0
            )
            # The unique constraint is back.
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                conn.execute(
                    T(
                        "INSERT INTO mcp_servers (id, name, display_name, base_url) "
                        "VALUES (gen_random_uuid(), 'acme-crm-3', 'Z', 'https://z.example')"
                    )
                )
            conn.rollback()

        command.upgrade(db.cfg, "head")
    finally:
        engine.dispose()


def server_id_none(conn, call_id) -> bool:
    return (
        conn.execute(
            T("SELECT mcp_server_id FROM audit_tool_calls WHERE id = :i"), {"i": call_id}
        ).scalar_one()
        is None
    )
