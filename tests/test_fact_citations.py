"""Citations attached to individual and family facts appear in the read tools."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

from ftb_mcp import queries, server
from tests.conftest import GEDCOM_SAMPLE, SAMPLE


def _copy_sample(tmp_path: Path) -> Path:
    path = tmp_path / "sample.ftb"
    shutil.copyfile(SAMPLE, path)
    return path


def _insert_token(conn: sqlite3.Connection, token_id: int, entity_id: int, item_type: int) -> None:
    conn.execute(
        "INSERT INTO token_on_item (token_on_item_id, entity_id, item_type) VALUES (?, ?, ?)",
        (token_id, entity_id, item_type),
    )


def _insert_citation(
    conn: sqlite3.Connection,
    *,
    citation_id: int,
    token_id: int,
    source_id: int,
    page: str,
    confidence: int,
    description: str,
) -> None:
    conn.execute(
        "INSERT INTO citation_main_data "
        "(citation_id, source_id, page, confidence, event_type, event_role, date, "
        "sorted_date, lower_bound_search_date, upper_bound_search_date, delete_flag, "
        "token_on_item_id, external_token_on_item_id) "
        "VALUES (?, ?, ?, ?, '', '', '', 999999999, 999999999, 999999999, 0, NULL, ?)",
        (citation_id, source_id, page, confidence, token_id),
    )
    conn.execute(
        "INSERT INTO citation_lang_data (citation_id, data_language, description) "
        "VALUES (?, 20, ?)",
        (citation_id, description),
    )


def _prepare_cited_tree(tmp_path: Path) -> Path:
    """Attach citations to person 1's birth fact and to the marriage of family 2."""
    path = _copy_sample(tmp_path)
    with sqlite3.connect(path) as conn:
        # Individual fact 1 is person 1's BIRT; its main row points at the new token
        # while token_on_item carries a stale negative entity_id.
        _insert_token(conn, 9101, -4423, queries.ITEM_TYPE_INDIVIDUAL_FACT)
        conn.execute(
            "UPDATE individual_fact_main_data SET token_on_item_id = 9101 "
            "WHERE individual_fact_id = 1"
        )
        _insert_citation(
            conn,
            citation_id=9101,
            token_id=9101,
            source_id=1,
            page="1/1800",
            confidence=4,
            description="akt urodzenia",
        )

        # Family fact 2 is family 2's MARR, where person 1 is a spouse.
        _insert_token(conn, 9102, -77, queries.ITEM_TYPE_FAMILY_FACT)
        conn.execute(
            "UPDATE family_fact_main_data SET token_on_item_id = 9102 WHERE family_fact_id = 2"
        )
        _insert_citation(
            conn,
            citation_id=9102,
            token_id=9102,
            source_id=3,
            page="5/1757",
            confidence=3,
            description="akt małżeński",
        )
    return path


def test_get_person_facts_show_detail_citations(tmp_path: Path, monkeypatch) -> None:
    path = _prepare_cited_tree(tmp_path)
    state = server._State()
    state.open(str(path), "cs")
    try:
        monkeypatch.setattr(server, "state", state)
        profile = server.get_person(person_id=1)

        by_id = {fact["fact_id"]: fact for fact in profile["facts"]}
        assert by_id[1]["citations"] == [
            {
                "citation_id": 9101,
                "source_id": 1,
                "source_title": "Matrika Branná",
                "page": "1/1800",
                "confidence": 4,
                "text": "akt urodzenia",
            }
        ]
        assert by_id[2]["citations"] == []

        # get_person's citations section now includes event citations too.
        citation_ids = {citation["citation_id"] for citation in profile["citations"]}
        assert {1, 2, 3, 9101, 9102} <= citation_ids
    finally:
        state.database().close()


def test_get_family_facts_show_family_fact_citations(tmp_path: Path, monkeypatch) -> None:
    path = _prepare_cited_tree(tmp_path)
    state = server._State()
    state.open(str(path), "cs")
    try:
        monkeypatch.setattr(server, "state", state)
        family = server.get_family(family_id=2)

        by_id = {fact["fact_id"]: fact for fact in family["facts"]}
        assert by_id[2]["citations"] == [
            {
                "citation_id": 9102,
                "source_id": 3,
                "source_title": "BillionGraves",
                "page": "5/1757",
                "confidence": 3,
                "text": "akt małżeński",
            }
        ]
    finally:
        state.database().close()


def test_get_citations_for_person_includes_person_and_fact_citations(
    tmp_path: Path, monkeypatch
) -> None:
    path = _prepare_cited_tree(tmp_path)
    state = server._State()
    state.open(str(path), "cs")
    try:
        monkeypatch.setattr(server, "state", state)
        found = server.get_citations(person_id=1)
        by_id = {citation["citation_id"]: citation for citation in found["results"]}

        assert by_id[1]["attached_to"] == "person"
        assert "fact_id" not in by_id[1]
        assert "url" in by_id[1]

        assert by_id[9101]["attached_to"] == "individual_fact"
        assert by_id[9101]["fact_id"] == 1
        assert by_id[9101]["fact_tag"] == "BIRT"

        assert by_id[9102]["attached_to"] == "family_fact"
        assert by_id[9102]["fact_id"] == 2
        assert by_id[9102]["fact_tag"] == "MARR"
        assert by_id[9102]["family_id"] == 2

        filtered = server.get_citations(person_id=1, source_id=1)
        assert {c["citation_id"] for c in filtered["results"]} == {1, 3, 9101}
    finally:
        state.database().close()


def test_gedcom_fact_citations_fall_back_to_entity_id(monkeypatch) -> None:
    state = server._State()
    state.open(str(GEDCOM_SAMPLE), "cs", gedcom=True)
    try:
        monkeypatch.setattr(server, "state", state)
        match = server.search_persons(first_name="Šimon", last_name="Herda", limit=1)
        person_id = match["results"][0]["person_id"]

        profile = server.get_person(person_id=person_id)
        assert profile["facts"]
        assert all(fact["citations"] == [] for fact in profile["facts"])

        found = server.get_citations(person_id=person_id)
        assert found["results"]
        assert all(citation["attached_to"] == "person" for citation in found["results"])

        family_id = profile["families_as_spouse"][0]["family_id"]
        family = server.get_family(family_id=family_id)
        assert all(fact["citations"] == [] for fact in family["facts"])
    finally:
        state.database().close()
