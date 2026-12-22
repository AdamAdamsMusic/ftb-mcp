"""Notes must be written the way FTB's Notes tab writes them."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from ftb_mcp import edit
from tests.conftest import SAMPLE


@pytest.fixture
def project(tmp_path: Path) -> Path:
    path = tmp_path / "Database" / "tree.ftb"
    path.parent.mkdir()
    shutil.copyfile(SAMPLE, path)
    return path


def _session(project: Path) -> edit.Session:
    return edit.Session(project, project.parent.parent / "Backup")


def test_note_html_matches_ftb_markup() -> None:
    text = 'Wrócił – "ąęłż" & <nic>\ndruga linia\n\nAkt: https://a.pl/x?id=1&k=2. Koniec'
    assert edit._note_html(text) == (
        '<p>Wr&oacute;cił &ndash; "ąęłż" &amp; &lt;nic&gt;<br />druga linia</p>\n'
        '<p>Akt: <a href="https://a.pl/x?id=1&amp;k=2">https://a.pl/x?id=1&amp;k=2</a>. Koniec</p>'
    )


def test_add_note_attaches_to_the_owner_and_stamps_it(project: Path) -> None:
    s = _session(project)
    note = s.add_note("person", 3, "Źródło rodzinne", private=True)
    fact_note = s.add_note("individual_fact", 1, "przy fakcie")
    assert 3 in s.touched
    with pytest.raises(edit.EditError, match="needs text"):
        s.add_note("person", 3, "  \n ")
    with pytest.raises(edit.EditError, match="not found"):
        s.add_note("person", 999999, "x")
    s.commit(check_running=False)
    con = sqlite3.connect(project)
    try:
        rows = con.execute(
            "SELECT n.privacy_level, l.data_language, l.note_text, m.individual_id "
            "FROM note_main_data n JOIN note_lang_data l USING(note_id) "
            "JOIN note_to_item_connection c USING(note_id) "
            "JOIN individual_main_data m ON m.token_on_item_id = c.external_token_on_item_id "
            "WHERE n.note_id=? AND c.delete_flag=0",
            (note,),
        ).fetchall()
        assert rows == [(1, 16, "<p>Źr&oacute;dło rodzinne</p>", 3)]
        assert con.execute(
            "SELECT f.individual_fact_id FROM note_to_item_connection c "
            "JOIN individual_fact_main_data f ON f.token_on_item_id = c.external_token_on_item_id "
            "WHERE c.note_id=?",
            (fact_note,),
        ).fetchall() == [(1,)]
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        con.close()


def test_edit_note_changes_one_place_and_keeps_markup(project: Path) -> None:
    s = _session(project)
    note = s.add_note("person", 3, "z jedna z siostr\n\nwróciła rodzina i rodzina")
    s.touched.clear()
    s.edit_note(note, "z jedna z siostr", "z jedną z sióstr")
    s.edit_note(note, "wróciła", "powróciła")
    assert s.touched == {3}
    with pytest.raises(edit.EditError, match="occurs 2 times"):
        s.edit_note(note, "rodzina", "rodziną")
    with pytest.raises(edit.EditError, match="occurs 0 times"):
        s.edit_note(note, "brak", "x")
    with pytest.raises(edit.EditError, match="different replacement"):
        s.edit_note(note, "sióstr", "sióstr")
    assert s.db.execute("SELECT note_text FROM note_lang_data WHERE note_id=?", (note,)).fetchone()[
        0
    ] == ("<p>z jedną z si&oacute;str</p>\n<p>powr&oacute;ciła rodzina i rodzina</p>")
    s.rollback()


def test_set_cause_changes_only_a_death(project: Path) -> None:
    s = _session(project)
    s.set_cause(11, "niewydolność serca")
    query = (
        "SELECT cause_of_death FROM individual_fact_lang_data "
        "WHERE individual_fact_id=? AND data_language=16"
    )
    assert s.db.execute(query, (11,)).fetchall() == [("niewydolność serca",)]
    s.set_cause(11, "tyfus")
    assert s.db.execute(query, (11,)).fetchall() == [("tyfus",)]
    assert s.touched == {3}
    with pytest.raises(edit.EditError, match="not a death"):
        s.set_cause(10, "x")
    s.rollback()


def test_set_event_type_repairs_a_custom_tag_and_refuses_standard_facts(project: Path) -> None:
    s = _session(project)
    s.db.execute(
        "UPDATE individual_fact_main_data SET token='List o mierci', fact_type='' "
        "WHERE individual_fact_id=6"
    )
    s.set_event_type(6, "List o śmierci")
    assert s.db.execute(
        "SELECT token, fact_type FROM individual_fact_main_data WHERE individual_fact_id=6"
    ).fetchone() == ("EVEN", "List o śmierci")
    with pytest.raises(edit.EditError, match="not a custom fact"):
        s.set_event_type(1, "x")
    with pytest.raises(edit.EditError, match="1-100 characters"):
        s.set_event_type(6, " ")
    s.rollback()
