"""Fact search, retrieval, media, and change-list tests."""

from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from ftb_mcp.db import FtbDatabase
from ftb_mcp.facts import get_fact, recent_changes, search_facts
from ftb_mcp.graph import TreeIndex

SAMPLE = Path(__file__).parent / "data" / "sample.ftb"


def _open(path: Path):
    db = FtbDatabase(path)
    return db, TreeIndex(db, lang=20)


def test_search_matches_folded_text_place_tags_and_year(db, index):
    text = search_facts(db, index, 20, text="RIMSKOKATOLICKE")
    assert any(row["detail"] == "římskokatolické" for row in text["results"])

    place = search_facts(db, index, 20, place="branna", tags=["BIRT"], year_from=1730, year_to=1740)
    assert place["returned"] > 0
    assert all(
        row["gedcom_tag"] == "BIRT" and row["date"]["year"] in range(1730, 1741)
        for row in place["results"]
    )


def test_search_paging_and_family_owner(db, index):
    all_facts = search_facts(db, index, 20, kind="individual", limit=100)
    page = search_facts(db, index, 20, kind="individual", limit=3, offset=3)
    assert page["total_count"] == all_facts["total_count"]
    assert page["returned"] == 3 and page["has_more"]
    assert page["results"] == all_facts["results"][3:6]

    family = get_fact(db, index, 20, 2, kind="family")
    assert family["owner"]["family_id"] == 2
    assert family["owner"]["spouses"] == [
        {"person_id": 1, "name": index.people[1].full_name},
        {"person_id": 2, "name": index.people[2].full_name},
    ]
    assert {child["person_id"] for child in family["owner"]["children"]} == {3, 10, 11}
    with pytest.raises(ValueError):
        get_fact(db, index, 20, 99999)


def test_fact_media_filter_and_get_fact_media(tmp_path):
    path = tmp_path / "sample.ftb"
    shutil.copyfile(SAMPLE, path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO token_on_item (token_on_item_id, entity_id, item_type) VALUES (9001, 1, 3)"
        )
        connection.execute(
            "INSERT INTO media_item_to_item_connection "
            "(media_item_id, guid, delete_flag, external_token_on_item_id) "
            "VALUES (9901, 'TEST-MEDIA', 0, 9001)"
        )
    db, index = _open(path)
    try:
        with_media = search_facts(db, index, 20, kind="individual", has_media=True)
        without_media = search_facts(db, index, 20, kind="individual", has_media=False)
        fact = next(row for row in with_media["results"] if row["fact_id"] == 1)
        assert fact["media_item_ids"] == [9901]
        assert all(row["fact_id"] != 1 for row in without_media["results"])
        assert get_fact(db, index, 20, 1)["media_item_ids"] == [9901]
    finally:
        db.close()


def test_recent_changes_orders_and_filters_since(tmp_path):
    path = tmp_path / "sample.ftb"
    shutil.copyfile(SAMPLE, path)
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE individual_main_data SET last_update=100 WHERE individual_id=1")
        connection.execute("UPDATE individual_main_data SET last_update=200 WHERE individual_id=2")
    db, index = _open(path)
    try:
        since = datetime.fromtimestamp(150).isoformat(timespec="seconds")
        changes = recent_changes(db, index, since=since)
        assert [row["person_id"] for row in changes["results"]] == [2]
        assert datetime.fromisoformat(changes["results"][0]["changed_at"]).timestamp() == 200
        epoch_day = datetime.fromtimestamp(0).date().isoformat()
        all_changes = recent_changes(db, index, since=epoch_day, limit=10)
        assert [row["person_id"] for row in all_changes["results"]] == [2, 1]
    finally:
        db.close()


def test_recent_changes_rejects_unparseable_since(db, index):
    with pytest.raises(ValueError):
        recent_changes(db, index, since="yesterday")
