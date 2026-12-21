"""Media metadata and polymorphic attachment-link tests."""

from __future__ import annotations

import sqlite3

from ftb_mcp import queries
from ftb_mcp.db import FtbDatabase
from tests.make_fixtures import build_ftb


def _attach_to_entity(path, item_type: int, entity_id: int) -> None:
    with sqlite3.connect(path) as conn:
        token_id = conn.execute(
            "SELECT COALESCE(MAX(token_on_item_id), 0) + 1 FROM token_on_item"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO token_on_item (token_on_item_id, entity_id, item_type) VALUES (?, ?, ?)",
            (token_id, entity_id, item_type),
        )
        conn.execute(
            "INSERT INTO media_item_to_item_connection "
            "(media_item_id, guid, delete_flag, external_token_on_item_id) "
            "VALUES (3, 'MEDIA-LINK-TEST', 0, ?)",
            (token_id,),
        )


def test_untitled_media_linked_to_person_fact_is_returned(tmp_path):
    path = build_ftb(tmp_path / "media-fact.ftb")
    _attach_to_entity(path, 3, 1)

    with FtbDatabase(path) as db:
        results = queries.media_for(db, 20, person_id=1)

    item = next(result for result in results if result["media_item_id"] == 3)
    assert item["title"] is None
    assert item["description"] is None
    assert item["image"] is None
    assert item["linked_to"] == [
        {"kind": "fact", "fact_id": 1, "gedcom_tag": "BIRT", "person_id": 1}
    ]


def test_family_fact_media_is_returned_for_spouse(tmp_path):
    path = build_ftb(tmp_path / "media-family-fact.ftb")
    _attach_to_entity(path, 4, 1)

    with FtbDatabase(path) as db:
        results = queries.media_for(db, 20, person_id=7)

    item = next(result for result in results if result["media_item_id"] == 3)
    assert item["linked_to"] == [
        {"kind": "family_fact", "fact_id": 1, "gedcom_tag": "MARR", "family_id": 1}
    ]


def test_all_media_includes_untitled_and_paginates(tmp_path):
    path = build_ftb(tmp_path / "media-page.ftb")

    with FtbDatabase(path) as db:
        results = queries.media_for(db, 20, limit=1, offset=2)

    assert len(results) == 1
    assert results[0]["media_item_id"] == 3
    assert results[0]["title"] is None
    assert results[0]["linked_to"] == []
