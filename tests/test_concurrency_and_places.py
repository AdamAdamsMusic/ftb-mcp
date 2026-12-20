"""Concurrency, place grouping, and paging regressions."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ftb_mcp import queries, server
from ftb_mcp.db import FtbDatabase
from tests.conftest import SAMPLE
from tests.make_fixtures import build_ftb


def test_concurrent_server_calls_match_serial_result(monkeypatch) -> None:
    serial_state = server._State()
    concurrent_state = server._State()
    serial_state.open(str(SAMPLE), "cs")
    concurrent_state.open(str(SAMPLE), "cs")
    try:
        monkeypatch.setattr(server, "state", serial_state)
        expected = server.get_person(person_id=1)

        monkeypatch.setattr(server, "state", concurrent_state)
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(lambda _: server.get_person(person_id=1), range(80)))

        assert results == [expected] * 80
    finally:
        serial_state.database().close()
        concurrent_state.database().close()


def test_duplicate_place_text_groups_events_and_ids(tmp_path: Path) -> None:
    path = build_ftb(tmp_path / "duplicate-places.ftb")
    connection = sqlite3.connect(path)
    try:
        connection.executemany(
            "INSERT INTO places_main_data (place_id) VALUES (?)", [(1001,), (1002,)]
        )
        connection.executemany(
            "INSERT INTO places_lang_data (place_id, data_language, place) VALUES (?, ?, ?)",
            [(1001, 20, "Shared place"), (1002, 20, " Shared place ")],
        )
        connection.executemany(
            "UPDATE individual_fact_main_data SET place_id = ? WHERE individual_fact_id = ?",
            [(1001, 1), (1002, 2)],
        )
        connection.commit()
    finally:
        connection.close()
    with FtbDatabase(path) as db:
        results = queries.search_places(db, 20, "Shared place", 10)

    assert len(results) == 1
    assert results[0]["place"] == "Shared place"
    assert results[0]["event_count"] == 2
    assert results[0]["place_ids"] == [1001, 1002]
    assert results[0]["place_id_count"] == 2
    assert results[0]["language"] == "cs"


def test_polish_language_aliases_resolve(db: FtbDatabase) -> None:
    assert queries.resolve_language(db, "pl") == 16
    assert queries.resolve_language(db, "polish") == 16


def test_search_notes_returns_paging_envelope(monkeypatch) -> None:
    state = server._State()
    state.open(str(SAMPLE), "cs")
    try:
        monkeypatch.setattr(server, "state", state)
        result = server.search_notes(limit=1, offset=1)
    finally:
        state.database().close()

    assert result["total_count"] == 4
    assert result["offset"] == 1
    assert result["returned"] == 1
    assert result["has_more"] is True
    assert len(result["results"]) == 1
