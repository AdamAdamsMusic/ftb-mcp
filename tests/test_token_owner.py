"""Token ownership resolution tests.

Citations, notes and media connect to entities through token_on_item rows. A token's
own entity_id may be a stale negative id while the entity's main row points at the
token through token_on_item_id, so ownership must come from the main row first and from
token_on_item.entity_id only as a fallback.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

from ftb_mcp import queries, server
from ftb_mcp.db import FtbDatabase
from ftb_mcp.facts import get_fact
from ftb_mcp.graph import TreeIndex

SAMPLE = Path(__file__).parent / "data" / "sample.ftb"


def _copy_sample(tmp_path: Path) -> Path:
    path = tmp_path / "sample.ftb"
    shutil.copyfile(SAMPLE, path)
    return path


def _insert_token(conn: sqlite3.Connection, token_id: int, entity_id: int, item_type: int) -> None:
    conn.execute(
        "INSERT INTO token_on_item (token_on_item_id, entity_id, item_type) VALUES (?, ?, ?)",
        (token_id, entity_id, item_type),
    )


def _insert_citation(conn: sqlite3.Connection, citation_id: int, token_id: int, page: str) -> None:
    conn.execute(
        "INSERT INTO citation_main_data "
        "(citation_id, source_id, page, confidence, event_type, event_role, date, "
        "sorted_date, lower_bound_search_date, upper_bound_search_date, delete_flag, "
        "token_on_item_id, external_token_on_item_id) "
        "VALUES (?, 1, ?, 3, '', '', '', 999999999, 999999999, 999999999, 0, NULL, ?)",
        (citation_id, page, token_id),
    )


def _insert_note(
    conn: sqlite3.Connection, note_id: int, link_id: int, token_id: int, text: str
) -> None:
    conn.execute(
        "INSERT INTO note_main_data "
        "(note_id, guid, special_note_key, privacy_level, delete_flag, token_on_item_id) "
        "VALUES (?, '', '', 0, 0, NULL)",
        (note_id,),
    )
    conn.execute(
        "INSERT INTO note_lang_data (note_lang_data_id, note_id, data_language, note_text) "
        "VALUES (?, ?, 20, ?)",
        (note_id, note_id, text),
    )
    conn.execute(
        "INSERT INTO note_to_item_connection "
        "(note_to_item_connection_id, note_id, delete_flag, external_token_on_item_id) "
        "VALUES (?, ?, 0, ?)",
        (link_id, note_id, token_id),
    )


def _insert_media_link(
    conn: sqlite3.Connection,
    link_id: int,
    media_id: int,
    token_id: int,
    owner_id: int,
    item_type: int,
) -> None:
    conn.execute(
        "INSERT INTO media_item_to_item_connection "
        "(media_item_to_item_connection_id, media_item_id, guid, delete_flag, "
        "token_entity_id, token_item_type, external_token_on_item_id) "
        "VALUES (?, ?, '', 0, ?, ?, ?)",
        (link_id, media_id, owner_id, item_type, token_id),
    )


def _prepare_stale_token_tree(tmp_path: Path) -> Path:
    """Person 1's main row points at a token carrying a stale negative entity_id."""
    path = _copy_sample(tmp_path)
    with sqlite3.connect(path) as conn:
        _insert_token(conn, 9001, -4423, queries.ITEM_TYPE_INDIVIDUAL)
        conn.execute(
            "UPDATE individual_main_data SET token_on_item_id = 9001 WHERE individual_id = 1"
        )
        _insert_citation(conn, 9001, 9001, "TOKEN-OWNER-PAGE")
        _insert_note(conn, 9001, 9001, 9001, "<p>Token owner note</p>")
        _insert_media_link(conn, 9001, 3, 9001, 1, queries.ITEM_TYPE_INDIVIDUAL)
    return path


def test_main_row_token_gives_owner_despite_negative_entity_id(tmp_path: Path) -> None:
    path = _prepare_stale_token_tree(tmp_path)
    with FtbDatabase(path) as db:
        citations = queries.citations_for(db, [1], queries.ITEM_TYPE_INDIVIDUAL, lang=20)[1]
        assert any(c["citation_id"] == 9001 and c["page"] == "TOKEN-OWNER-PAGE" for c in citations)

        notes = queries.notes_for(db, [1], queries.ITEM_TYPE_INDIVIDUAL, lang=20)[1]
        assert any(n["note_id"] == 9001 and n["text"] == "Token owner note" for n in notes)

        # The old token 1 is no longer referenced by person 1's main row but still
        # carries entity_id = 1, so its fallback attachments remain visible too.
        assert any(c["citation_id"] == 1 for c in citations)
        assert any(n["note_id"] == 1 for n in notes)

        media = queries.media_for(db, 20, person_id=1)
        linked = next(item for item in media if item["media_item_id"] == 3)
        assert {"kind": "person", "person_id": 1} in linked["linked_to"]

        found = queries.search_notes(db, lang=20, query="Token owner", limit=10)
        assert found and found[0]["attached_to"] == {"type": "individual", "id": 1}


def test_get_person_and_get_citations_use_resolved_owner(tmp_path: Path, monkeypatch) -> None:
    path = _prepare_stale_token_tree(tmp_path)
    state = server._State()
    state.open(str(path), "cs")
    try:
        monkeypatch.setattr(server, "state", state)
        profile = server.get_person(person_id=1)
        assert any(c["citation_id"] == 9001 for c in profile["citations"])
        assert any(n["note_id"] == 9001 for n in profile["notes"])

        cited = server.get_citations(person_id=1)
        assert any(c["citation_id"] == 9001 for c in cited["results"])
    finally:
        state.database().close()


def test_fact_media_follows_main_row_token(tmp_path: Path) -> None:
    path = _copy_sample(tmp_path)
    with sqlite3.connect(path) as conn:
        _insert_token(conn, 9003, -77, queries.ITEM_TYPE_INDIVIDUAL_FACT)
        conn.execute(
            "UPDATE individual_fact_main_data SET token_on_item_id = 9003 "
            "WHERE individual_fact_id = 1"
        )
        _insert_media_link(conn, 9003, 3, 9003, 1, queries.ITEM_TYPE_INDIVIDUAL_FACT)

    with FtbDatabase(path) as db:
        index = TreeIndex(db, lang=20)
        assert get_fact(db, index, 20, 1, kind="individual")["media_item_ids"] == [3]


def test_unreferenced_token_falls_back_to_entity_id(tmp_path: Path) -> None:
    path = _copy_sample(tmp_path)
    with sqlite3.connect(path) as conn:
        # No individual_main_data row references token 9002, so entity_id names person 2.
        _insert_token(conn, 9002, 2, queries.ITEM_TYPE_INDIVIDUAL)
        _insert_citation(conn, 9002, 9002, "FALLBACK-PAGE")
        _insert_note(conn, 9002, 9002, 9002, "<p>Fallback note</p>")

    with FtbDatabase(path) as db:
        citations = queries.citations_for(db, [2], queries.ITEM_TYPE_INDIVIDUAL, lang=20)[2]
        assert any(c["citation_id"] == 9002 and c["page"] == "FALLBACK-PAGE" for c in citations)
        notes = queries.notes_for(db, [2], queries.ITEM_TYPE_INDIVIDUAL, lang=20)[2]
        assert any(n["note_id"] == 9002 and n["text"] == "Fallback note" for n in notes)
