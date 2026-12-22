"""Write support: date encoding must match what Family Tree Builder writes, and session edits
must be readable back through the normal read path."""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from ftb_mcp import decode, edit
from tests.conftest import SAMPLE

LIVE = Path(os.environ.get("FTB_LIVE_TREE", "/home/manzark/tools/ftb-mcp/data/Rodzina.ftb"))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("3 SEP 1787", (17870903, 17870903, 17870903)),
        ("1952", (19520000, 19520000, 19520000)),
        ("ABT 1986", (19860000, 19860000, 19860000)),
        ("BEF 1930", (19299999, -99999999, 19300000)),
        ("AFT 1904", (19040001, 19040000, 99999999)),
        ("mar 1900", (19000300, 19000300, 19000300)),
    ],
)
def test_encode_date_sort_values(text: str, expected: tuple[int, int, int]) -> None:
    blob, *values = edit.encode_date(text)
    assert tuple(values) == expected
    assert decode.pb_text(blob, (1,)) == " ".join(text.upper().split())


@pytest.mark.parametrize("bad", ["17 paź 1811", "BET 1800 AND 1810", "lato 1947", "?-?"])
def test_encode_date_rejects_free_text(bad: str) -> None:
    with pytest.raises(edit.EditError):
        edit.encode_date(bad)


@pytest.mark.skipif(not LIVE.exists(), reason="live tree not present")
def test_encode_date_reproduces_every_simple_ftb_date() -> None:
    """Every single-date blob FTB wrote must be byte-identical to our encoding."""
    con = sqlite3.connect(f"file:{LIVE}?mode=ro", uri=True)
    con.text_factory = bytes
    checked = 0
    for table in ("individual_fact_main_data", "family_fact_main_data"):
        for blob, s, lo, hi in con.execute(
            "SELECT CAST(date AS BLOB), sorted_date, lower_bound_search_date, "
            f"upper_bound_search_date FROM {table} WHERE length(date) > 0"
        ):
            text = decode.pb_text(blob, (1,))
            try:
                ours = edit.encode_date(text)
            except edit.EditError:
                continue  # ranges and free text are out of scope
            assert ours == (blob, s, lo, hi), text
            checked += 1
    assert checked > 1000


def _session(tmp_path: Path) -> edit.Session:
    project = tmp_path / "tree.ftb"
    shutil.copyfile(SAMPLE, project)
    return edit.Session(project, tmp_path / "backups")


def test_session_edits_read_back(tmp_path: Path) -> None:
    s = _session(tmp_path)
    person = s.db.execute("SELECT individual_id FROM individual_main_data LIMIT 1").fetchone()[0]
    fact = s.add_individual_fact(
        person, "BAPM", "3 SEP 1787", "Serniki, par. Serniki", "akt 239-1787-Serniki"
    )
    backup = s.commit(check_running=False)
    assert backup.exists()
    con = sqlite3.connect(s.project)
    con.text_factory = bytes
    blob, sorted_date = con.execute(
        "SELECT CAST(date AS BLOB), sorted_date FROM individual_fact_main_data "
        "WHERE individual_fact_id=?",
        (fact,),
    ).fetchone()
    assert decode.pb_text(blob, (1,)) == "3 SEP 1787" and sorted_date == 17870903
    assert (
        con.execute(
            "SELECT typeof(date) FROM individual_fact_main_data WHERE individual_fact_id=?", (fact,)
        ).fetchone()[0]
        == b"text"
    )
    assert (
        con.execute(
            "SELECT header FROM individual_fact_lang_data WHERE individual_fact_id=?", (fact,)
        ).fetchone()[0]
        == b"akt 239-1787-Serniki"
    )


def test_set_date_none_clears(tmp_path: Path) -> None:
    s = _session(tmp_path)
    fact = s.db.execute(
        "SELECT individual_fact_id FROM individual_fact_main_data WHERE length(date)>0"
    ).fetchone()[0]
    s.set_date("individual", fact, None)
    row = s.db.execute(
        "SELECT date, sorted_date FROM individual_fact_main_data WHERE individual_fact_id=?",
        (fact,),
    ).fetchone()
    assert row == ("", edit.UNDATED)
    s.rollback()


def test_replace_spouse_requires_existing_link(tmp_path: Path) -> None:
    s = _session(tmp_path)
    with pytest.raises(edit.EditError):
        s.replace_spouse(999999, 1, 2)
    s.rollback()


@pytest.mark.skipif(not LIVE.exists(), reason="live tree not present")
def test_attach_image_writes_rows_and_files(tmp_path: Path) -> None:
    from PIL import Image

    (tmp_path / "Database").mkdir()
    (tmp_path / "Photos").mkdir()
    project = tmp_path / "Database" / "tree.ftb"
    shutil.copyfile(LIVE, project)  # the small fixture has no media thumbnail table
    scan = tmp_path / "scan.jpg"
    Image.new("RGB", (1000, 600), "white").save(scan, "JPEG")
    s = edit.Session(project, tmp_path / "backups")
    fact = s.db.execute(
        "SELECT individual_fact_id FROM individual_fact_main_data LIMIT 1"
    ).fetchone()[0]
    media = s.attach_image("individual", fact, scan, "1895 - U - Test")
    s.commit(check_running=False)
    names = sorted(p.name for p in (tmp_path / "Photos").iterdir())
    assert names == [
        f"P{media}_1000_600.jpg",
        f"P{media}_AUX_128_77.jpg",
        f"P{media}_AUX_256_154.jpg",
    ]
    data = scan.read_bytes()
    assert (tmp_path / "Photos" / names[0]).read_bytes() == data
    con = sqlite3.connect(project)
    size, crc = con.execute(
        "SELECT file_size, file_crc FROM media_item_main_data WHERE media_item_id=?", (media,)
    ).fetchone()
    # FTB declares both columns varchar and stores decimal text
    assert (size, crc) == (str(len(data)), str(__import__("zlib").crc32(data) ^ 0xFFFFFFFF))
    token = con.execute(
        "SELECT token_on_item_id FROM individual_fact_main_data WHERE individual_fact_id=?", (fact,)
    ).fetchone()[0]
    assert con.execute(
        "SELECT token_entity_id, token_item_type, external_token_on_item_id "
        "FROM media_item_to_item_connection WHERE media_item_id=?",
        (media,),
    ).fetchone() == (fact, 3, token)


@pytest.mark.skipif(not LIVE.exists(), reason="live tree not present")
def test_media_links_and_title(tmp_path: Path) -> None:
    project = tmp_path / "tree.ftb"
    shutil.copyfile(LIVE, project)
    s = edit.Session(project, tmp_path / "backups")
    # media 1 is a marriage act attached to one family fact only
    family_fact = s.db.execute(
        "SELECT token_entity_id FROM media_item_to_item_connection WHERE media_item_id=1"
    ).fetchone()[0]
    person, fact = s.db.execute(
        "SELECT individual_id, individual_fact_id FROM individual_fact_main_data "
        "WHERE token_on_item_id IS NULL AND delete_flag=0 LIMIT 1"
    ).fetchone()
    with pytest.raises(edit.EditError, match="only link"):
        s.unlink_media(1, "family_fact", family_fact)
    s.link_media(1, "individual_fact", fact)
    assert person in s.touched
    with pytest.raises(edit.EditError, match="already on"):
        s.link_media(1, "individual_fact", fact)
    s.unlink_media(1, "family_fact", family_fact)
    with pytest.raises(edit.EditError, match="is not on"):
        s.unlink_media(1, "family_fact", family_fact)
    s.set_media_title(1, "1879 - M - Test")
    s.commit(check_running=False)
    con = sqlite3.connect(project)
    token = con.execute(
        "SELECT token_on_item_id FROM individual_fact_main_data WHERE individual_fact_id=?", (fact,)
    ).fetchone()[0]
    assert con.execute(
        "SELECT token_entity_id, token_item_type, external_token_on_item_id "
        "FROM media_item_to_item_connection WHERE media_item_id=1 AND delete_flag=0"
    ).fetchall() == [(fact, 3, token)]
    assert con.execute(
        "SELECT DISTINCT title FROM media_item_lang_data WHERE media_item_id=1"
    ).fetchall() == [("1879 - M - Test",)]
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []


def test_last_media_link_goes_only_when_allowed(tmp_path: Path) -> None:
    if not LIVE.exists():
        pytest.skip("live tree not present")
    project = tmp_path / "tree.ftb"
    shutil.copyfile(LIVE, project)
    s = edit.Session(project, tmp_path / "backups")
    family_fact = s.db.execute(
        "SELECT token_entity_id FROM media_item_to_item_connection WHERE media_item_id=1"
    ).fetchone()[0]
    s.unlink_media(1, "family_fact", family_fact, allow_last=True)
    active = s.db.execute(
        "SELECT count(*) FROM media_item_to_item_connection WHERE media_item_id=1 AND delete_flag=0"
    ).fetchone()[0]
    kept = s.db.execute(
        "SELECT delete_flag FROM media_item_main_data WHERE media_item_id=1"
    ).fetchone()[0]
    s.rollback()
    assert (active, kept) == (0, 0)


def test_set_gender_refuses_a_spouse(tmp_path: Path) -> None:
    project = tmp_path / "tree.ftb"
    shutil.copyfile(SAMPLE, project)
    s = edit.Session(project, tmp_path / "backups")
    spouse, single = (
        s.db.execute(
            "SELECT individual_id FROM individual_main_data WHERE delete_flag=0 AND gender='M' "
            f"AND individual_id {word} (SELECT individual_id FROM family_individual_connection "
            "WHERE delete_flag=0 AND individual_role_type IN (2,3)) LIMIT 1"
        ).fetchone()[0]
        for word in ("IN", "NOT IN")
    )
    with pytest.raises(edit.EditError, match="is a spouse"):
        s.set_gender(spouse, "F")
    s.set_gender(single, "F")
    gender = s.db.execute(
        "SELECT gender FROM individual_main_data WHERE individual_id=?", (single,)
    ).fetchone()[0]
    s.rollback()
    assert gender == "F"


def test_session_sees_uncheckpointed_wal_writes(tmp_path: Path) -> None:
    """FTB keeps the tree in WAL mode; a plain file copy would miss committed WAL frames."""
    project = tmp_path / "tree.ftb"
    shutil.copyfile(SAMPLE, project)
    holder = sqlite3.connect(project)
    holder.execute("PRAGMA journal_mode=WAL")
    holder.execute("PRAGMA wal_autocheckpoint=0")
    fact = holder.execute(
        "SELECT individual_fact_id FROM individual_fact_lang_data LIMIT 1"
    ).fetchone()[0]
    holder.execute(
        "UPDATE individual_fact_lang_data SET header='from wal' WHERE individual_fact_id=?", (fact,)
    )
    holder.commit()
    s = edit.Session(project, tmp_path / "backups")
    seen = s.db.execute(
        "SELECT header FROM individual_fact_lang_data WHERE individual_fact_id=?", (fact,)
    ).fetchone()[0]
    s.rollback()
    holder.close()
    assert seen == "from wal"
