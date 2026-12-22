"""Merging a duplicate person must lose nothing and leave no dangling rows."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
from pathlib import Path

import pytest

from ftb_mcp import edit
from tests.conftest import SAMPLE

KEEP, DROP, WIFE, DUP_FAMILY = 3, 1003, 4, 900


def _copy_row(con: sqlite3.Connection, table: str, key: str, value: int, **changes: object) -> int:
    cols = [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]
    values = con.execute(f"SELECT * FROM {table} WHERE {key}=?", (value,)).fetchone()
    row = dict(zip(cols, values, strict=True))
    row.update(changes)
    names = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    return con.execute(
        f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(row.values())
    ).lastrowid


def _place(con: sqlite3.Connection, text: str) -> int:
    pid = con.execute("INSERT INTO places_main_data DEFAULT VALUES").lastrowid
    con.execute(
        "INSERT INTO places_lang_data (place_id, data_language, place) VALUES (?,16,?)", (pid, text)
    )
    return pid


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """Sample tree plus person 1003, a duplicate of person 3 recorded in a second family."""
    path = tmp_path / "Database" / "tree.ftb"
    path.parent.mkdir()
    shutil.copyfile(SAMPLE, path)
    con = sqlite3.connect(path)
    token = con.execute("SELECT max(token_on_item_id) FROM token_on_item").fetchone()[0] + 1
    # the main-row token carries a temporary negative entity id, as FTB leaves after a sync
    con.execute("INSERT INTO token_on_item VALUES (?, -77, 1)", (token,))
    _copy_row(
        con,
        "individual_main_data",
        "individual_id",
        KEEP,
        individual_id=DROP,
        guid="dup",
        token_on_item_id=token,
    )
    ds = _copy_row(
        con,
        "individual_data_set",
        "individual_id",
        KEEP,
        individual_data_set_id=None,
        individual_id=DROP,
        token_on_item_id=None,
    )
    for (lang_id,) in con.execute(
        "SELECT individual_lang_data_id FROM individual_lang_data l JOIN individual_data_set d "
        "USING(individual_data_set_id) WHERE d.individual_id=?",
        (KEEP,),
    ).fetchall():
        _copy_row(
            con,
            "individual_lang_data",
            "individual_lang_data_id",
            lang_id,
            individual_lang_data_id=None,
            individual_data_set_id=ds,
        )
    keep_birth_place = con.execute(
        "SELECT place FROM places_lang_data WHERE place_id=(SELECT place_id FROM "
        "individual_fact_main_data WHERE individual_fact_id=10)"
    ).fetchone()
    # identical birth (folds), a death with another date (kept side by side)
    _copy_row(
        con,
        "individual_fact_main_data",
        "individual_fact_id",
        10,
        individual_fact_id=5010,
        individual_id=DROP,
        token_on_item_id=None,
        guid="b",
        place_id=_place(con, keep_birth_place[0]) if keep_birth_place else None,
    )
    _copy_row(
        con,
        "individual_fact_main_data",
        "individual_fact_id",
        11,
        individual_fact_id=5011,
        individual_id=DROP,
        token_on_item_id=None,
        guid="d",
        sorted_date=18230101,
        date="1823",
        place_id=_place(con, "Serniki"),
    )
    con.execute(
        "INSERT INTO individual_fact_lang_data (individual_fact_id, data_language, header) "
        "VALUES (5010, 16, 'akt 1-1760-Serniki')"
    )
    # a second family recording the same couple
    con.execute(
        "INSERT INTO family_main_data (family_id, status, guid) VALUES (?, 0, 'f')", (DUP_FAMILY,)
    )
    for person, role in ((DROP, 2), (WIFE, 3)):
        con.execute(
            "INSERT INTO family_individual_connection (family_id, individual_id, "
            "individual_role_type) VALUES (?,?,?)",
            (DUP_FAMILY, person, role),
        )
    cit = con.execute("SELECT citation_id FROM citation_main_data LIMIT 1").fetchone()[0]
    _copy_row(
        con,
        "citation_main_data",
        "citation_id",
        cit,
        citation_id=9001,
        external_token_on_item_id=token,
        token_on_item_id=None,
    )
    con.commit()
    con.close()
    return path


def _session(project: Path) -> edit.Session:
    return edit.Session(project, project.parent.parent / "Backup")


def test_merge_folds_identical_and_keeps_conflicts(project: Path) -> None:
    s = _session(project)
    report = s.merge_persons(KEEP, DROP)
    s.commit(check_running=False)

    assert [f["fact"] for f in report["facts_folded"]] == [5010]
    assert report["conflicts"] and report["conflicts"][0]["fact"] == 5011
    con = sqlite3.connect(project)
    assert (
        con.execute(
            "SELECT count(*) FROM individual_main_data WHERE individual_id=?", (DROP,)
        ).fetchone()[0]
        == 0
    )
    tags = sorted(
        t
        for (t,) in con.execute(
            "SELECT token FROM individual_fact_main_data WHERE individual_id=?", (KEEP,)
        )
    )
    assert tags.count("BIRT") == 1 and tags.count("DEAT") == 2
    # the folded birth's description survived on the kept fact
    assert (
        "akt 1-1760-Serniki"
        in con.execute(
            "SELECT group_concat(header) FROM individual_fact_lang_data WHERE individual_fact_id=10"
        ).fetchone()[0]
    )
    # family link moved; both families now record the same couple and are reported
    assert (
        con.execute(
            "SELECT individual_id FROM family_individual_connection WHERE family_id=? "
            "AND individual_role_type=2",
            (DUP_FAMILY,),
        ).fetchone()[0]
        == KEEP
    )
    assert any(DUP_FAMILY in fams for fams in report["duplicate_families"])
    # the person citation now hangs on the keeper's main-row token
    keep_token = con.execute(
        "SELECT token_on_item_id FROM individual_main_data WHERE individual_id=?", (KEEP,)
    ).fetchone()[0]
    assert (
        con.execute(
            "SELECT external_token_on_item_id FROM citation_main_data WHERE citation_id=9001"
        ).fetchone()[0]
        == keep_token
    )
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    for table, col in (
        ("individual_fact_main_data", "individual_id"),
        ("family_individual_connection", "individual_id"),
        ("individual_data_set", "individual_id"),
    ):
        assert (
            con.execute(f"SELECT count(*) FROM {table} WHERE {col}=?", (DROP,)).fetchone()[0] == 0
        )


def test_merge_preview_writes_nothing(project: Path) -> None:
    before = hashlib.sha256(project.read_bytes()).hexdigest()
    s = _session(project)
    s.merge_persons(KEEP, DROP)
    s.rollback()
    assert hashlib.sha256(project.read_bytes()).hexdigest() == before


def test_merge_refuses_different_genders(project: Path) -> None:
    s = _session(project)
    with pytest.raises(edit.EditError):
        s.merge_persons(KEEP, WIFE)
    s.rollback()


def test_merge_families_after_merging_the_couple(project: Path) -> None:
    con = sqlite3.connect(project)
    # the duplicate family also lists child 5 (already in family 3) and child 99 (only here)
    for child in (5, 99):
        con.execute(
            "INSERT INTO family_individual_connection (family_id, individual_id, "
            "individual_role_type) VALUES (?,?,5)",
            (DUP_FAMILY, child),
        )
    con.execute(
        "INSERT INTO family_fact_main_data (family_fact_id, family_id, token, sorted_date, "
        "lower_bound_search_date, upper_bound_search_date, date, is_current, guid) "
        "VALUES (7001, ?, 'MARR', 17900000, 17900000, 17900000, '1790', 1, 'm')",
        (DUP_FAMILY,),
    )
    con.commit()
    con.close()

    s = _session(project)
    with pytest.raises(edit.EditError):  # couple differs until the people are merged
        s.merge_families(3, DUP_FAMILY)
    s.merge_persons(KEEP, DROP)
    report = s.merge_families(3, DUP_FAMILY)
    s.commit(check_running=False)

    assert report["children_moved"] == [99] and report["children_already_linked"] == [5]
    con = sqlite3.connect(project)
    assert (
        con.execute(
            "SELECT count(*) FROM family_main_data WHERE family_id=?", (DUP_FAMILY,)
        ).fetchone()[0]
        == 0
    )
    children = sorted(
        r[0]
        for r in con.execute(
            "SELECT individual_id FROM family_individual_connection WHERE family_id=3 "
            "AND individual_role_type NOT IN (2,3)"
        )
    )
    assert children.count(5) == 1 and 99 in children
    # the duplicate marriage (fact_type '' vs 'MARR', same date) folds into family 3's
    assert report["facts_folded"] == [{"tag": "MARR", "fact": 7001, "into": 3}]
    marriages = con.execute(
        "SELECT count(*) FROM family_fact_main_data WHERE family_id=3 AND token='MARR'"
    ).fetchone()[0]
    assert marriages == 1
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []


def test_divorce_fact_marks_the_family_divorced(project: Path) -> None:
    s = _session(project)
    s.add_family_fact(DUP_FAMILY, "MARR", "1943")
    status = "SELECT status FROM family_main_data WHERE family_id=?"
    before = s.db.execute(status, (DUP_FAMILY,)).fetchone()[0]
    assert before != 5
    s.add_family_fact(DUP_FAMILY, "DIV", "ABT 1963")
    assert s.db.execute(status, (DUP_FAMILY,)).fetchone()[0] == 5
    s.rollback()


def test_unlink_spouse_keeps_the_family_and_its_events(project: Path) -> None:
    s = _session(project)
    with pytest.raises(edit.EditError, match="not a spouse"):  # person 5 is a child
        s.unlink_spouse(3, 5)
    s.unlink_spouse(3, KEEP)
    with pytest.raises(edit.EditError, match="only spouse"):
        s.unlink_spouse(3, WIFE)
    s.commit(check_running=False)
    con = sqlite3.connect(project)
    links = con.execute(
        "SELECT individual_id FROM family_individual_connection WHERE family_id=3 ORDER BY 1"
    ).fetchall()
    assert links == [(WIFE,), (5,), (6,)]
    events = con.execute("SELECT count(*) FROM family_fact_main_data WHERE family_id=3")
    assert events.fetchone()[0] == 2


def test_unlink_child_detaches_only_that_family(project: Path) -> None:
    s = _session(project)
    with pytest.raises(edit.EditError):  # person 4 is a spouse in family 3, not a child
        s.unlink_child(3, WIFE)
    s.unlink_child(3, 5)
    s.commit(check_running=False)
    con = sqlite3.connect(project)
    assert (
        con.execute(
            "SELECT count(*) FROM family_individual_connection "
            "WHERE family_id=3 AND individual_id=5"
        ).fetchone()[0]
        == 0
    )
    assert (
        con.execute("SELECT count(*) FROM individual_main_data WHERE individual_id=5").fetchone()[0]
        == 1
    )


@pytest.mark.parametrize(
    ("keep", "drop", "expected"),
    [
        ("1810", "24 DEC 1810", "drop"),
        ("24 DEC 1810", "1810", "keep"),
        ("DEC 1810", "24 DEC 1810", "drop"),
        ("", "5 OCT 1862", "drop"),
        ("5 OCT 1862", "", "keep"),
        ("1810", "1811", None),
        ("24 DEC 1810", "25 DEC 1810", None),
        ("ABT 1810", "24 DEC 1810", None),
    ],
)
def test_date_coverage(keep: str, drop: str, expected: str | None) -> None:
    def enc(text: str) -> bytes:
        return edit.encode_date(text)[0] if text else b""

    assert edit._date_coverage(enc(keep), enc(drop)) == expected


def _add_counters(project: Path, values: dict[int, int]) -> None:
    con = sqlite3.connect(project)
    con.execute(
        "CREATE TABLE gene_entities_identifier_main_data (gene_entity_type_id INTEGER PRIMARY "
        "KEY NOT NULL, next_identifier_value INT NOT NULL DEFAULT 0, "
        "next_temp_identifier_value INT NOT NULL DEFAULT -1000)"
    )
    con.executemany(
        "INSERT INTO gene_entities_identifier_main_data (gene_entity_type_id, "
        "next_identifier_value) VALUES (?,?)",
        values.items(),
    )
    con.commit()
    con.close()


def test_new_ids_come_from_ftb_counters_and_lagging_counters_are_raised(project: Path) -> None:
    # person counter ahead of the table (FTB reserved ids), token counter behind it
    _add_counters(project, {1: 2000, 20: 1})
    s = _session(project)
    person = s.add_person("Justyna", "Małyszka", "F", married_surname="Kobyłka", aka="Krystyna")
    family = s.add_family(KEEP, person)
    s.link_child(family, 99)
    marriage = s.add_family_fact(family, "MARR", "1835", "Serniki", "akt 21-1835-Serniki")
    s.commit(check_running=False)

    assert person == 2000
    con = sqlite3.connect(project)
    counters = dict(
        con.execute(
            "SELECT gene_entity_type_id, next_identifier_value "
            "FROM gene_entities_identifier_main_data"
        )
    )
    assert counters[1] == 2001
    max_token = con.execute("SELECT max(token_on_item_id) FROM token_on_item").fetchone()[0]
    assert counters[20] == max_token + 1
    roles = sorted(
        con.execute(
            "SELECT individual_id, individual_role_type FROM "
            "family_individual_connection WHERE family_id=?",
            (family,),
        )
    )
    assert roles == sorted([(KEEP, 2), (person, 3), (99, 5)])
    assert con.execute(
        "SELECT married_surname, aka FROM individual_lang_data l JOIN "
        "individual_data_set d USING(individual_data_set_id) WHERE "
        "d.individual_id=?",
        (person,),
    ).fetchone() == ("Kobyłka", "Krystyna")
    assert con.execute(
        "SELECT token, sorted_date FROM family_fact_main_data WHERE family_fact_id=?", (marriage,)
    ).fetchone() == ("MARR", 18350000)
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []


def test_merge_families_rejects_same_people_in_swapped_roles(project: Path) -> None:
    con = sqlite3.connect(project)
    con.execute(
        "UPDATE family_individual_connection SET individual_role_type=2 "
        "WHERE family_id=? AND individual_id=?",
        (DUP_FAMILY, WIFE),
    )
    con.commit()
    con.close()
    s = _session(project)
    s.merge_persons(KEEP, DROP)
    with pytest.raises(edit.EditError):
        s.merge_families(3, DUP_FAMILY)
    s.rollback()


def _row(first, last, married="", former="", lang=16):
    # (data_language, first, last, prefix, suffix, nickname, religious, former, married, alias, aka)
    return (lang, first, last, "", "", "", "", former, married, "", "")


@pytest.mark.parametrize(
    ("drop", "keep", "covered"),
    [
        (_row("Agnieszka", "Sobiesiak"), _row("Agnieszka", "Drozd", "Sobiesiak"), True),
        (_row("Jadwiga", ""), _row("Jadwiga", "Budzyńska"), True),
        (
            _row("Magdalena", "Foltyn", "Woźniak"),
            _row("Magdalena", "Foltyn", "Woźniak pv Mazurek"),
            True,
        ),
        (_row("Zofia", "Kowal"), _row("Zofia", "Kowalska"), False),
        (_row("Marianna", "Woźniak"), _row("Marianna", "Kobyłka"), False),
        (_row("Jan Paweł", "Kloc"), _row("Jan", "Kloc"), False),
    ],
)
def test_names_covered(drop: tuple, keep: tuple, covered: bool) -> None:
    assert edit.Session._names_covered({drop}, {keep}) is covered


def test_set_name_keeps_distinct_spellings_in_other_languages(project: Path) -> None:
    # person 2: Czech row Anna Kafková (married Herdová), English row Anna Kafkova (none)
    s = _session(project)
    s.set_name(2, language=20, first_name="Hana", married_surname="Nováková")
    s.commit(check_running=False)
    con = sqlite3.connect(project)
    rows = con.execute(
        "SELECT data_language, first_name, last_name, married_surname FROM individual_lang_data "
        "WHERE individual_data_set_id=2 ORDER BY data_language"
    ).fetchall()
    # the first name was the same in both rows, so both change; the English row had no
    # married surname (unlike the Czech one), so it keeps its own value
    assert rows == [(0, "Hana", "Kafkova", ""), (20, "Hana", "Kafková", "Nováková")]


def test_set_name_needs_a_row_in_the_language(project: Path) -> None:
    s = _session(project)
    with pytest.raises(edit.EditError, match="no row in language 16"):
        s.set_name(2, married_surname="Nováková")
    s.rollback()


def test_remove_name_set_keeps_the_main_name(project: Path) -> None:
    con = sqlite3.connect(project)
    alternate = con.execute(
        "INSERT INTO individual_data_set (delete_flag, individual_id) VALUES (0, 2)"
    ).lastrowid
    con.execute(
        "INSERT INTO individual_lang_data (individual_data_set_id, data_language, first_name, "
        "last_name) VALUES (?, 20, 'Anna', 'Herdová')",
        (alternate,),
    )
    con.commit()
    con.close()
    s = _session(project)
    with pytest.raises(edit.EditError):
        s.remove_name_set(2, 2)
    with pytest.raises(edit.EditError):
        s.set_name(2, language=20, nonsense="x")
    s.remove_name_set(2, alternate)
    s.commit(check_running=False)
    con = sqlite3.connect(project)
    assert con.execute(
        "SELECT individual_data_set_id FROM individual_data_set WHERE individual_id=2"
    ).fetchall() == [(2,)]
    assert (
        con.execute(
            "SELECT count(*) FROM individual_lang_data WHERE individual_data_set_id=?", (alternate,)
        ).fetchone()[0]
        == 0
    )


def _fact_row(con: sqlite3.Connection, fact: int) -> tuple | None:
    return con.execute(
        "SELECT f.individual_id, CAST(f.date AS BLOB), l.place, h.header "
        "FROM individual_fact_main_data f "
        "LEFT JOIN places_lang_data l ON l.place_id=f.place_id AND l.data_language=16 "
        "LEFT JOIN individual_fact_lang_data h ON h.individual_fact_id=f.individual_fact_id "
        "AND h.data_language=16 WHERE f.individual_fact_id=?",
        (fact,),
    ).fetchone()


def _cite(s: edit.Session, fact: int, citation_id: int) -> int:
    token = s._main_token("individual_fact_main_data", "individual_fact_id", fact, 3)
    _copy_row(
        s.db,
        "citation_main_data",
        "citation_id",
        1,
        citation_id=citation_id,
        external_token_on_item_id=token,
        token_on_item_id=None,
    )
    return token


def test_merge_facts_records_every_value_the_result_no_longer_shows(project: Path) -> None:
    s = _session(project)
    a = s.add_individual_fact(KEEP, "BIRT", "1804", "Nowa Wola", "akt 1")
    b = s.add_individual_fact(KEEP, "BIRT", "1790", "Ruska Wola", "akt 2")
    _cite(s, b, 9100)
    drop_place = s.db.execute(
        "SELECT place_id FROM individual_fact_main_data WHERE individual_fact_id=?", (b,)
    ).fetchone()[0]
    recorded = s.merge_facts(
        "individual",
        a,
        b,
        date="27 AUG 1805",
        place="Ruska Wola (obecnie Nowa Wola)",
        note="indeks 1805",
    )
    s.commit(check_running=False)

    con = sqlite3.connect(project)
    assert recorded == [
        "inny zapis: data 1804; miejsce Nowa Wola",
        "inny zapis: data 1790; miejsce Ruska Wola",
    ]
    person, date, place, header = _fact_row(con, a)
    assert person == KEEP
    assert edit._date_text(date) == "27 AUG 1805"
    assert place == "Ruska Wola (obecnie Nowa Wola)"
    assert header == (
        "akt 1|akt 2|inny zapis: data 1804; miejsce Nowa Wola|"
        "inny zapis: data 1790; miejsce Ruska Wola|indeks 1805"
    )
    assert _fact_row(con, b) is None
    # the citation follows the kept fact; the dropped fact's place row is gone
    assert con.execute(
        "SELECT t.entity_id FROM citation_main_data c JOIN token_on_item t "
        "ON t.token_on_item_id=c.external_token_on_item_id WHERE c.citation_id=9100"
    ).fetchone() == (a,)
    assert con.execute(
        "SELECT count(*) FROM places_main_data WHERE place_id=?", (drop_place,)
    ).fetchone() == (0,)
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []


def test_merge_facts_takes_a_finer_date_and_missing_place_without_notes(project: Path) -> None:
    s = _session(project)
    a = s.add_individual_fact(KEEP, "BIRT", "1841", None, "akt 14")
    b = s.add_individual_fact(KEEP, "BIRT", "10 FEB 1841", "Serniki", "akt 14")
    assert s.merge_facts("individual", a, b) == []
    s.commit(check_running=False)
    _person, date, place, header = _fact_row(sqlite3.connect(project), a)
    assert (edit._date_text(date), place, header) == ("10 FEB 1841", "Serniki", "akt 14")


def test_merge_facts_keeps_a_place_row_other_facts_share(project: Path) -> None:
    s = _session(project)
    a = s.add_individual_fact(KEEP, "DEAT", "1822", "Serniki")
    b = s.add_individual_fact(KEEP, "DEAT", "1822")
    # an older tree shares one place row between facts (place 1 also belongs to fact 1)
    s.db.execute("UPDATE individual_fact_main_data SET place_id=1 WHERE individual_fact_id=?", (b,))
    shared = s.db.execute("SELECT place FROM places_lang_data WHERE place_id=1").fetchone()[0]
    assert s.merge_facts("individual", a, b) == [f"inny zapis: miejsce {shared}"]
    s.commit(check_running=False)
    con = sqlite3.connect(project)
    assert con.execute(
        "SELECT place_id FROM individual_fact_main_data WHERE individual_fact_id=1"
    ).fetchone() == (1,)


def test_merge_facts_refuses_other_owners_and_other_events(project: Path) -> None:
    s = _session(project)
    a = s.add_individual_fact(KEEP, "BIRT", "1760")
    with pytest.raises(edit.EditError, match="belong to"):
        s.merge_facts("individual", a, 13)  # person 4's birth
    with pytest.raises(edit.EditError, match="different events"):
        s.merge_facts("individual", a, 11)  # person 3's death
    with pytest.raises(edit.EditError, match="same fact"):
        s.merge_facts("individual", a, a)
    s.rollback()


def test_move_fact_takes_its_citation_along(project: Path) -> None:
    s = _session(project)
    death = s.add_individual_fact(KEEP, "DEAT", "1 APR 1830", None, "akt 44")
    token = _cite(s, death, 9101)
    s.move_fact("individual", death, 4)
    with pytest.raises(edit.EditError, match="already belongs"):
        s.move_fact("individual", death, 4)
    s.commit(check_running=False)
    con = sqlite3.connect(project)
    assert _fact_row(con, death)[0] == 4
    assert con.execute(
        "SELECT external_token_on_item_id FROM citation_main_data WHERE citation_id=9101"
    ).fetchone() == (token,)


def test_delete_fact_only_removes_facts_that_record_nothing(project: Path) -> None:
    s = _session(project)
    with pytest.raises(edit.EditError, match="a description"):
        s.delete_fact("individual", 4)  # religion with a description
    dated = s.add_individual_fact(KEEP, "OCCU", "1790")
    with pytest.raises(edit.EditError, match="a date"):
        s.delete_fact("individual", dated)
    cited = s.add_individual_fact(KEEP, "OCCU")
    _cite(s, cited, 9102)
    with pytest.raises(edit.EditError, match="citations"):
        s.delete_fact("individual", cited)
    living_death = s.add_individual_fact(6, "DEAT")  # person 6 is not marked deceased
    with pytest.raises(edit.EditError, match="only sign"):
        s.delete_fact("individual", living_death)
    s.delete_fact("individual", 18)  # an empty burial of a deceased person
    s.commit(check_running=False)
    con = sqlite3.connect(project)
    assert _fact_row(con, 18) is None
    assert _fact_row(con, 4) is not None


def test_merge_facts_writes_a_value_both_records_share_once(project: Path) -> None:
    s = _session(project)
    a = s.add_individual_fact(KEEP, "BIRT", "1804", "Nowa Wola")
    b = s.add_individual_fact(KEEP, "BIRT", "1790", "Nowa Wola")
    recorded = s.merge_facts("individual", a, b, date="27 AUG 1805", place="Ruska Wola")
    s.rollback()
    assert recorded == ["inny zapis: data 1804; miejsce Nowa Wola", "inny zapis: data 1790"]
