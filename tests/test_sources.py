"""Repositories, sources and citations must be written the way FTB writes them."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from ftb_mcp import edit
from tests.conftest import SAMPLE

SOURCE_SCHEMA = """
CREATE TABLE repository_main_data (
    repository_id INTEGER PRIMARY KEY NOT NULL,
    phone1 varchar(255) default '',
    phone2 varchar(255) default '',
    fax varchar(255) default '',
    email varchar(255) default '',
    website TEXT default '',
    delete_flag tinyint UNSIGNED default 0,
    token_on_item_id INT NULL DEFAULT NULL,
    guid VARCHAR(255) DEFAULT '',
    FOREIGN KEY(token_on_item_id) REFERENCES token_on_item(token_on_item_id) ON DELETE SET NULL
);
CREATE TABLE repository_lang_data (
    repository_lang_data_id INTEGER PRIMARY KEY AUTOINCREMENT,
    repository_id INT NOT NULL,
    data_language TINYINT UNSIGNED NOT NULL default 0,
    name TEXT default '',
    address TEXT default '',
    FOREIGN KEY(repository_id) REFERENCES repository_main_data(repository_id)
        ON DELETE CASCADE ON UPDATE CASCADE
);
CREATE TABLE gene_entities_identifier_main_data (
    gene_entity_type_id INTEGER PRIMARY KEY NOT NULL,
    next_identifier_value INT NOT NULL DEFAULT 0,
    next_temp_identifier_value INT NOT NULL DEFAULT -1000
);
"""


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """Sample tree with the real repository tables and readable id counters."""
    path = tmp_path / "Database" / "tree.ftb"
    path.parent.mkdir()
    shutil.copyfile(SAMPLE, path)
    con = sqlite3.connect(path)
    try:
        con.executescript(SOURCE_SCHEMA)
        con.executemany(
            "INSERT INTO gene_entities_identifier_main_data "
            "(gene_entity_type_id, next_identifier_value) VALUES (?,?)",
            # 18 = repository; FTB starts it at 1 (Adam's tree holds 1 and no repositories)
            [(7, 800), (8, 700), (18, 1), (20, 500)],
        )
        con.commit()
    finally:
        con.close()
    return path


def _session(project: Path) -> edit.Session:
    return edit.Session(project, project.parent.parent / "Backup")


def test_add_repository_and_source_create_token_and_polish_row(project: Path) -> None:
    s = _session(project)
    repo = s.add_repository(
        "AP Lublin", address="Lublin", website="https://aplublin.pl", email="a@b.pl", phone="123"
    )
    source = s.add_source(
        "Serniki księgi",
        author="AP Lublin",
        publisher="AP",
        abbreviation="APL 35",
        text="księgi metrykalne",
        type="parafia",
        repository_id=repo,
    )
    assert (repo, source) == (1, 700)
    s.commit(check_running=False)

    con = sqlite3.connect(project)
    try:
        assert con.execute(
            "SELECT phone1, email, website, delete_flag, token_on_item_id "
            "FROM repository_main_data WHERE repository_id=?",
            (repo,),
        ).fetchone() == ("123", "a@b.pl", "https://aplublin.pl", 0, None)
        guid = con.execute(
            "SELECT guid FROM repository_main_data WHERE repository_id=?", (repo,)
        ).fetchone()[0]
        assert len(guid) == 32
        assert con.execute(
            "SELECT data_language, name, address FROM repository_lang_data WHERE repository_id=?",
            (repo,),
        ).fetchone() == (edit.POLISH, "AP Lublin", "Lublin")
        main = con.execute(
            "SELECT create_timestamp, delete_flag, token_on_item_id, repository_id "
            "FROM source_main_data WHERE source_id=?",
            (source,),
        ).fetchone()
        assert main[0] > 0 and main[1] == 0 and main[3] == repo
        token = main[2]
        assert token == 500
        assert con.execute(
            "SELECT entity_id, item_type FROM token_on_item WHERE token_on_item_id=?", (token,)
        ).fetchone() == (source, 8)
        assert con.execute(
            "SELECT data_language, title, author, publisher, abbreviation, text, type, media "
            "FROM source_lang_data WHERE source_id=?",
            (source,),
        ).fetchone() == (
            edit.POLISH,
            "Serniki księgi",
            "AP Lublin",
            "AP",
            "APL 35",
            "księgi metrykalne",
            "parafia",
            "",
        )
        counters = dict(
            con.execute(
                "SELECT gene_entity_type_id, next_identifier_value "
                "FROM gene_entities_identifier_main_data"
            )
        )
        assert counters[8] == 701 and counters[18] == 2 and counters[20] == 501
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        con.close()


def test_add_citation_on_fact_creates_token_and_cites_person_and_family_fact(project: Path) -> None:
    con = sqlite3.connect(project)
    try:
        con.execute(
            "UPDATE individual_fact_main_data SET token_on_item_id=NULL WHERE individual_fact_id=1"
        )
        con.commit()
    finally:
        con.close()
    s = _session(project)
    source = s.add_source("Serniki akta")
    tokens_before = s.db.execute("SELECT count(*) FROM token_on_item").fetchone()[0]
    fact_citation = s.add_citation(
        source, "individual_fact", 1, page="1/1800", description="akt urodzenia"
    )
    tokens_after = s.db.execute("SELECT count(*) FROM token_on_item").fetchone()[0]
    assert tokens_after == tokens_before + 1
    family_fact_citation = s.add_citation(source, "family_fact", 5, page="5/1790", confidence=3)
    person_citation = s.add_citation(source, "person", 3, description="osoba")
    s.commit(check_running=False)

    con = sqlite3.connect(project)
    try:
        fact_token = con.execute(
            "SELECT token_on_item_id FROM individual_fact_main_data WHERE individual_fact_id=1"
        ).fetchone()[0]
        assert fact_token == 501
        assert con.execute(
            "SELECT entity_id, item_type FROM token_on_item WHERE token_on_item_id=?",
            (fact_token,),
        ).fetchone() == (1, 3)
        assert con.execute(
            "SELECT source_id, page, confidence, external_token_on_item_id, sorted_date "
            "FROM citation_main_data WHERE citation_id=?",
            (fact_citation,),
        ).fetchone() == (source, "1/1800", 4, fact_token, edit.UNDATED)
        assert con.execute(
            "SELECT data_language, description FROM citation_lang_data WHERE citation_id=?",
            (fact_citation,),
        ).fetchone() == (edit.POLISH, "akt urodzenia")
        family_token = con.execute(
            "SELECT token_on_item_id FROM family_fact_main_data WHERE family_fact_id=5"
        ).fetchone()[0]
        assert con.execute(
            "SELECT confidence, external_token_on_item_id FROM citation_main_data "
            "WHERE citation_id=?",
            (family_fact_citation,),
        ).fetchone() == (3, family_token)
        assert con.execute(
            "SELECT count(*) FROM citation_lang_data WHERE citation_id=?",
            (family_fact_citation,),
        ).fetchone() == (0,)
        assert con.execute(
            "SELECT external_token_on_item_id FROM citation_main_data WHERE citation_id=?",
            (person_citation,),
        ).fetchone() == (3,)
        counters = dict(
            con.execute(
                "SELECT gene_entity_type_id, next_identifier_value "
                "FROM gene_entities_identifier_main_data"
            )
        )
        assert counters[7] == 803
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        con.close()


def test_set_source_updates_fields_and_keeps_distinct_translations(project: Path) -> None:
    s = _session(project)
    source = s.add_source("Stary tytuł", author="Autor", text="tekst")
    s.db.execute(
        "INSERT INTO source_lang_data (source_id, data_language, title, author) "
        "VALUES (?,0,'Old title','Autor')",
        (source,),
    )
    s.set_source(source, title="Nowy tytuł", author="Nowy autor")
    with pytest.raises(edit.EditError, match="source fields must be among"):
        s.set_source(source, bogus="x")
    with pytest.raises(edit.EditError, match="has no row in language 16"):
        s.set_source(1, title="x")
    s.commit(check_running=False)

    con = sqlite3.connect(project)
    try:
        rows = {
            r[0]: (r[1], r[2], r[3])
            for r in con.execute(
                "SELECT data_language, title, author, text FROM source_lang_data WHERE source_id=?",
                (source,),
            )
        }
        assert rows[edit.POLISH] == ("Nowy tytuł", "Nowy autor", "tekst")
        assert rows[0] == ("Old title", "Nowy autor", "")
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        con.close()


def test_merge_sources_moves_citations_notes_and_media_and_deletes_drop(project: Path) -> None:
    s = _session(project)
    keep = s.add_source(
        "Księgi Serniki", author="AP Lublin", text="Akta metrykalne Serniki 1800-1900"
    )
    drop = s.add_source("Księgi Serniki", author="AP Lublin", text="Serniki")
    first = s.add_citation(drop, "person", 1, page="p1", description="opis")
    second = s.add_citation(drop, "individual_fact", 2, page="p2")
    keep_token = s._one("SELECT token_on_item_id FROM source_main_data WHERE source_id=?", (keep,))[
        0
    ]
    drop_token = s._one("SELECT token_on_item_id FROM source_main_data WHERE source_id=?", (drop,))[
        0
    ]
    s.db.execute(
        "INSERT INTO note_to_item_connection (note_id, delete_flag, external_token_on_item_id) "
        "VALUES (4,0,?)",
        (drop_token,),
    )
    s.db.execute(
        "INSERT INTO media_item_to_item_connection (media_item_id, guid, delete_flag, "
        "token_entity_id, token_item_type, external_token_on_item_id) VALUES (3,'M3',0,?,8,?)",
        (drop, drop_token),
    )
    s.merge_sources(keep, drop)
    assert any("2 citations" in line for line in s.log)
    s.commit(check_running=False)

    con = sqlite3.connect(project)
    try:
        assert con.execute(
            "SELECT source_id FROM citation_main_data WHERE citation_id IN (?,?)",
            (first, second),
        ).fetchall() == [(keep,), (keep,)]
        assert (
            con.execute("SELECT 1 FROM source_main_data WHERE source_id=?", (drop,)).fetchone()
            is None
        )
        assert (
            con.execute("SELECT 1 FROM source_lang_data WHERE source_id=?", (drop,)).fetchone()
            is None
        )
        assert (
            con.execute(
                "SELECT 1 FROM token_on_item WHERE token_on_item_id=?", (drop_token,)
            ).fetchone()
            is None
        )
        assert con.execute(
            "SELECT external_token_on_item_id FROM note_to_item_connection WHERE note_id=4 "
            "AND external_token_on_item_id=?",
            (keep_token,),
        ).fetchone() == (keep_token,)
        assert con.execute(
            "SELECT token_entity_id, external_token_on_item_id "
            "FROM media_item_to_item_connection WHERE media_item_id=3",
        ).fetchone() == (keep, keep_token)
        assert (
            con.execute("SELECT 1 FROM source_main_data WHERE source_id=?", (keep,)).fetchone()
            is not None
        )
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        con.close()


@pytest.mark.parametrize(
    ("drop_fields", "field"),
    [
        ({"author": "Other author"}, "author"),
        ({"text": "different text"}, "text"),
    ],
)
def test_merge_sources_refuses_text_keep_does_not_have(
    project: Path, drop_fields: dict[str, str], field: str
) -> None:
    s = _session(project)
    keep = s.add_source("Księgi Serniki", author="AP Lublin", text="Serniki")
    fields = {"author": "AP Lublin", "text": "Serniki", **drop_fields}
    drop = s.add_source("Księgi Serniki", **fields)
    with pytest.raises(edit.EditError, match=field):
        s.merge_sources(keep, drop)
    s.rollback()


def test_delete_source_refuses_cited_or_attached_and_deletes_unused(project: Path) -> None:
    s = _session(project)
    with pytest.raises(edit.EditError, match="citations"):
        s.delete_source(1)
    unused = s.add_source("Unused")
    unused_token = s._one(
        "SELECT token_on_item_id FROM source_main_data WHERE source_id=?", (unused,)
    )[0]
    s.delete_source(unused)
    attached = s.add_source("Attached")
    attached_token = s._one(
        "SELECT token_on_item_id FROM source_main_data WHERE source_id=?", (attached,)
    )[0]
    s.db.execute(
        "INSERT INTO note_to_item_connection (note_id, delete_flag, external_token_on_item_id) "
        "VALUES (4,0,?)",
        (attached_token,),
    )
    with pytest.raises(edit.EditError, match="notes or media"):
        s.delete_source(attached)
    assert any("source 700 deleted: Unused" in line for line in s.log)
    s.commit(check_running=False)

    con = sqlite3.connect(project)
    try:
        assert (
            con.execute("SELECT 1 FROM source_main_data WHERE source_id=?", (unused,)).fetchone()
            is None
        )
        assert (
            con.execute("SELECT 1 FROM source_lang_data WHERE source_id=?", (unused,)).fetchone()
            is None
        )
        assert (
            con.execute(
                "SELECT 1 FROM token_on_item WHERE token_on_item_id=?", (unused_token,)
            ).fetchone()
            is None
        )
        assert (
            con.execute("SELECT 1 FROM source_main_data WHERE source_id=?", (attached,)).fetchone()
            is not None
        )
        assert (
            con.execute(
                "SELECT 1 FROM token_on_item WHERE token_on_item_id=?", (attached_token,)
            ).fetchone()
            is not None
        )
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        con.close()


def test_set_citation_changes_page_and_description_and_stamps_the_owner(project: Path) -> None:
    s = _session(project)
    source = s.add_source("Serniki akta")
    bare = s.add_citation(source, "individual_fact", 1, page="19/1813")
    described = s.add_citation(source, "person", 3, description="stary opis")
    s.commit(check_running=False)

    s = _session(project)
    s.set_citation(bare, page="19/1813, skan 8", description="AP Lublin 35/1838/0/1/4, skan 8")
    s.set_citation(described, description="nowy opis", confidence=3)
    owner = s.db.execute(
        "SELECT individual_id FROM individual_fact_main_data WHERE individual_fact_id=1"
    ).fetchone()[0]
    assert {owner, 3} <= s.touched
    with pytest.raises(edit.EditError):
        s.set_citation(bare)
    with pytest.raises(edit.EditError):
        s.set_citation(999999, page="x")
    s.commit(check_running=False)

    con = sqlite3.connect(project)
    try:
        assert con.execute(
            "SELECT page, source_id FROM citation_main_data WHERE citation_id=?", (bare,)
        ).fetchone() == ("19/1813, skan 8", source)
        assert con.execute(
            "SELECT data_language, description FROM citation_lang_data WHERE citation_id=?",
            (bare,),
        ).fetchall() == [(edit.POLISH, "AP Lublin 35/1838/0/1/4, skan 8")]
        assert con.execute(
            "SELECT confidence FROM citation_main_data WHERE citation_id=?", (described,)
        ).fetchone() == (3,)
        assert con.execute(
            "SELECT description FROM citation_lang_data WHERE citation_id=?", (described,)
        ).fetchall() == [("nowy opis",)]
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        con.close()


def test_move_citation_reattaches_to_a_fact_and_stamps_both_owners(project: Path) -> None:
    s = _session(project)
    source = s.add_source("Cmentarz")
    citation = s.add_citation(source, "person", 3, page="grób 12", description="nagrobek")
    s.commit(check_running=False)

    s = _session(project)
    fact_owner = s.db.execute(
        "SELECT individual_id FROM individual_fact_main_data WHERE individual_fact_id=1"
    ).fetchone()[0]
    s.move_citation(citation, "individual_fact", 1)
    assert {3, fact_owner} <= s.touched
    with pytest.raises(edit.EditError, match="already on"):
        s.move_citation(citation, "individual_fact", 1)
    with pytest.raises(edit.EditError, match="not found"):
        s.move_citation(citation, "individual_fact", 999999)
    with pytest.raises(edit.EditError, match="kind must be"):
        s.move_citation(citation, "note", 1)
    s.commit(check_running=False)

    con = sqlite3.connect(project)
    try:
        token = con.execute(
            "SELECT token_on_item_id FROM individual_fact_main_data WHERE individual_fact_id=1"
        ).fetchone()[0]
        assert con.execute(
            "SELECT source_id, page, external_token_on_item_id FROM citation_main_data "
            "WHERE citation_id=?",
            (citation,),
        ).fetchone() == (source, "grób 12", token)
        assert con.execute(
            "SELECT description FROM citation_lang_data WHERE citation_id=?", (citation,)
        ).fetchall() == [("nagrobek",)]
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        con.close()


def test_set_deceased_flips_is_alive_and_skips_unchanged(project: Path) -> None:
    s = _session(project)
    s.db.execute("UPDATE individual_main_data SET is_alive=3 WHERE individual_id=3")
    s.set_deceased(3)
    s.set_deceased(3)
    assert s.log == ["person 3: deceased (is_alive 3 -> 2)"]
    with pytest.raises(edit.EditError):
        s.set_deceased(999999)
    s.commit(check_running=False)
    con = sqlite3.connect(project)
    try:
        assert con.execute(
            "SELECT is_alive FROM individual_main_data WHERE individual_id=3"
        ).fetchone() == (2,)
    finally:
        con.close()
