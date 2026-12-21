"""Write tools: previews must not write, applies must back up and refresh the read copy."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from ftb_mcp import edit, server
from tests.conftest import SAMPLE


@pytest.fixture
def write_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    tree = tmp_path / "Tree"
    database_dir = tree / "Database"
    database_dir.mkdir(parents=True)
    (tree / "Photos").mkdir()
    (tree / "Backup").mkdir()
    project = database_dir / "tree.ftb"
    shutil.copyfile(SAMPLE, project)
    read_copy = tmp_path / "read.ftb"
    shutil.copyfile(SAMPLE, read_copy)

    monkeypatch.setattr(edit, "ftb_running", lambda: False)
    previous = (
        server.state.project,
        server.state.db_path,
        server.state.default_lang,
    )
    server.state.project = project
    server.state.open(str(read_copy), "en")
    yield project, read_copy
    if server.state.db is not None:
        server.state.db.close()
        server.state.db = None
    server.state.project, server.state.db_path, server.state.default_lang = previous
    server.state._indexes.clear()


async def call(name: str, **arguments):
    result = await server.mcp.call_tool(name, arguments)
    assert result.is_error is False, result.content
    return result.structured_content


def backups_of(project: Path) -> list[Path]:
    return sorted((project.parent.parent / "Backup").glob("*.ftb"))


def add_merge_tables(project: Path) -> None:
    """The small sample fixture omits three tables a real FTB file has; merge touches them."""
    con = sqlite3.connect(project)
    try:
        con.executescript(
            "CREATE TABLE individual_family_connection_order ("
            "individual_family_connection_order_id INTEGER PRIMARY KEY, "
            "individual_id INT, family_id INT, connection_order_type INT);"
            "CREATE TABLE image_to_individual_face_tagging (individual_id INT);"
            "CREATE TABLE task_to_individual_connection (individual_id INT);"
        )
    finally:
        con.close()


def add_source_tables(project: Path) -> None:
    """The sample fixture omits the repository tables a real FTB file has."""
    con = sqlite3.connect(project)
    try:
        con.executescript(
            "CREATE TABLE repository_main_data ("
            "repository_id INTEGER PRIMARY KEY NOT NULL, "
            "phone1 varchar(255) default '', phone2 varchar(255) default '', "
            "fax varchar(255) default '', email varchar(255) default '', "
            "website TEXT default '', delete_flag tinyint UNSIGNED default 0, "
            "token_on_item_id INT NULL DEFAULT NULL, guid VARCHAR(255) DEFAULT '', "
            "FOREIGN KEY(token_on_item_id) REFERENCES token_on_item(token_on_item_id) "
            "ON DELETE SET NULL);"
            "CREATE TABLE repository_lang_data ("
            "repository_lang_data_id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "repository_id INT NOT NULL, data_language TINYINT UNSIGNED NOT NULL default 0, "
            "name TEXT default '', address TEXT default '', "
            "FOREIGN KEY(repository_id) REFERENCES repository_main_data(repository_id) "
            "ON DELETE CASCADE ON UPDATE CASCADE);"
        )
    finally:
        con.close()


def polish_header(db: sqlite3.Connection, fact_id: int) -> str | None:
    row = db.execute(
        "SELECT header FROM individual_fact_lang_data "
        "WHERE individual_fact_id=? AND data_language=16",
        (fact_id,),
    ).fetchone()
    return None if row is None else row[0]


@pytest.mark.anyio
async def test_preview_changes_nothing_and_returns_the_log(write_tree):
    project, read_copy = write_tree
    before_project = project.read_bytes()
    before_read = read_copy.read_bytes()

    result = await call(
        "edit_tree",
        operations=[
            {
                "op": "set_description",
                "kind": "individual",
                "fact_id": 1,
                "text": "akt 1-1735",
                "mode": "replace",
            },
            {"op": "set_date", "kind": "individual", "fact_id": 1, "date": "1 JAN 1700"},
        ],
    )

    assert result["mode"] == "preview"
    assert result["note"] == "nothing written"
    assert result["ftb_running"] is False
    assert len(result["changes"]) == 2
    assert "akt 1-1735" in result["changes"][0]
    assert "1 JAN 1700" in result["changes"][1]
    assert project.read_bytes() == before_project
    assert read_copy.read_bytes() == before_read
    assert backups_of(project) == []


@pytest.mark.anyio
async def test_apply_writes_backs_up_and_refreshes_the_read_copy(write_tree):
    project, read_copy = write_tree

    result = await call(
        "edit_tree",
        apply=True,
        operations=[
            {
                "op": "set_description",
                "kind": "individual",
                "fact_id": 1,
                "text": "akt 42-1735",
                "mode": "replace",
            },
            {"op": "set_date", "kind": "individual", "fact_id": 1, "date": "1 JAN 1700"},
        ],
    )

    assert result["mode"] == "applied"
    assert len(result["changes"]) == 2
    backups = backups_of(project)
    assert len(backups) == 1
    assert Path(result["backup"]) == backups[0]

    con = sqlite3.connect(project)
    try:
        assert polish_header(con, 1) == "akt 42-1735"
        assert (
            con.execute(
                "SELECT sorted_date FROM individual_fact_main_data WHERE individual_fact_id=1"
            ).fetchone()[0]
            == 17000101
        )
    finally:
        con.close()

    backup = sqlite3.connect(result["backup"])
    try:
        assert polish_header(backup, 1) is None
    finally:
        backup.close()

    assert server.state.default_lang == 0
    assert server.state.database().path == read_copy.resolve()
    assert (
        server.state.database().scalar(
            "SELECT header FROM individual_fact_lang_data "
            "WHERE individual_fact_id=1 AND data_language=16"
        )
        == "akt 42-1735"
    )
    assert (
        server.state.database().scalar(
            "SELECT sorted_date FROM individual_fact_main_data WHERE individual_fact_id=1"
        )
        == 17000101
    )


@pytest.mark.anyio
async def test_append_description_keeps_the_old_text_as_prefix(write_tree):
    project, _ = write_tree

    result = await call(
        "edit_tree",
        apply=True,
        operations=[
            {
                "op": "set_description",
                "kind": "individual",
                "fact_id": 1,
                "text": "stary",
                "mode": "replace",
            },
            {
                "op": "set_description",
                "kind": "individual",
                "fact_id": 1,
                "text": "nowy",
                "mode": "append",
            },
        ],
    )

    assert result["mode"] == "applied"
    con = sqlite3.connect(project)
    try:
        assert polish_header(con, 1) == "stary|nowy"
    finally:
        con.close()
    assert (
        server.state.database().scalar(
            "SELECT header FROM individual_fact_lang_data "
            "WHERE individual_fact_id=1 AND data_language=16"
        )
        == "stary|nowy"
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("operations", "match"),
    [
        ([{"op": "bogus"}], "unknown op"),
        ([{"op": "set_date", "kind": "individual", "fact_id": 1}], "missing field 'date'"),
        (
            [{"op": "set_description", "kind": "individual", "fact_id": 1, "text": "x"}],
            "missing field 'mode'",
        ),
        (
            [
                {
                    "op": "set_description",
                    "kind": "individual",
                    "fact_id": 1,
                    "text": "x",
                    "mode": "prepend",
                }
            ],
            "mode must be",
        ),
        (
            [{"op": "set_date", "kind": "individual", "fact_id": 1, "date": "not a date"}],
            "unsupported date",
        ),
    ],
)
async def test_invalid_operations_raise_tool_error_and_write_nothing(write_tree, operations, match):
    project, read_copy = write_tree
    before_project = project.read_bytes()
    before_read = read_copy.read_bytes()

    with pytest.raises(ToolError, match=match):
        await call("edit_tree", operations=operations, apply=True)

    assert project.read_bytes() == before_project
    assert read_copy.read_bytes() == before_read
    assert backups_of(project) == []


@pytest.mark.anyio
async def test_write_tools_require_a_project(write_tree):
    server.state.project = None
    with pytest.raises(ToolError, match="writes disabled: start the server with --project"):
        await call("edit_tree", operations=[])
    with pytest.raises(ToolError, match="writes disabled: start the server with --project"):
        await call("merge_records", persons=[[1, 2]])


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("arguments", "match"),
    [
        ({}, "at least one"),
        ({"persons": [], "families": []}, "at least one"),
        ({"persons": [[1]]}, "two ints"),
        ({"families": [[1, 2, 3]]}, "two ints"),
    ],
)
async def test_merge_records_validates_pairs(write_tree, arguments, match):
    project, _ = write_tree
    before = project.read_bytes()
    with pytest.raises(ToolError, match=match):
        await call("merge_records", **arguments)
    assert project.read_bytes() == before
    assert backups_of(project) == []


@pytest.mark.anyio
async def test_merge_records_person_preview_and_apply(write_tree):
    if not hasattr(edit.Session, "merge_persons"):
        pytest.skip("Session.merge_persons is not implemented yet")
    project, _ = write_tree
    add_merge_tables(project)
    before_project = project.read_bytes()

    preview = await call("merge_records", persons=[[12, 14]])

    assert preview["mode"] == "preview"
    assert preview["ftb_running"] is False
    assert preview["families"] == []
    assert preview["persons"][0]["keep"] == 12
    assert preview["persons"][0]["drop"] == 14
    assert preview["changes"]
    assert project.read_bytes() == before_project
    assert backups_of(project) == []

    applied = await call("merge_records", persons=[[12, 14]], apply=True)

    assert applied["mode"] == "applied"
    assert applied["persons"][0]["keep"] == 12
    assert applied["changes"] == preview["changes"]
    assert "ftb_running" not in applied
    assert Path(applied["backup"]).exists()
    assert backups_of(project) == [Path(applied["backup"])]
    assert (
        server.state.database().scalar(
            "SELECT COUNT(*) FROM individual_main_data WHERE individual_id=14"
        )
        == 0
    )
    assert (
        server.state.database().scalar(
            "SELECT COUNT(*) FROM individual_main_data WHERE individual_id=12"
        )
        == 1
    )


def add_duplicate_family(project: Path) -> None:
    """Duplicate family 3 (spouses 3 and 4) with child 5 already linked and child 99 only here."""
    con = sqlite3.connect(project)
    try:
        status = con.execute("SELECT status FROM family_main_data WHERE family_id=3").fetchone()[0]
        con.execute(
            "INSERT INTO family_main_data (family_id, status, guid) VALUES (901, ?, 'FAM0901')",
            (status,),
        )
        for person, role in ((3, 2), (4, 3), (5, 5), (99, 5)):
            con.execute(
                "INSERT INTO family_individual_connection "
                "(family_id, individual_id, individual_role_type) VALUES (901, ?, ?)",
                (person, role),
            )
        con.commit()
    finally:
        con.close()


@pytest.mark.anyio
async def test_merge_records_family_preview_and_apply(write_tree):
    if not hasattr(edit.Session, "merge_families"):
        pytest.skip("Session.merge_families is not implemented yet")
    project, _ = write_tree
    add_merge_tables(project)
    add_duplicate_family(project)
    before_project = project.read_bytes()

    preview = await call("merge_records", families=[[3, 901]])

    assert preview["mode"] == "preview"
    assert preview["ftb_running"] is False
    assert preview["persons"] == []
    assert preview["families"][0]["keep"] == 3
    assert preview["families"][0]["drop"] == 901
    assert preview["families"][0]["children_moved"] == [99]
    assert preview["families"][0]["children_already_linked"] == [5]
    assert preview["changes"]
    assert project.read_bytes() == before_project
    assert backups_of(project) == []

    applied = await call("merge_records", families=[[3, 901]], apply=True)

    assert applied["mode"] == "applied"
    assert applied["families"][0]["keep"] == 3
    assert applied["changes"] == preview["changes"]
    assert "ftb_running" not in applied
    assert Path(applied["backup"]).exists()
    assert backups_of(project) == [Path(applied["backup"])]
    assert (
        server.state.database().scalar("SELECT COUNT(*) FROM family_main_data WHERE family_id=901")
        == 0
    )
    children = server.state.database().query(
        "SELECT individual_id FROM family_individual_connection WHERE family_id=3 "
        "AND delete_flag=0 AND individual_role_type NOT IN (2,3)"
    )
    ids = sorted(row[0] for row in children)
    assert ids.count(5) == 1 and 99 in ids
    spouses = sorted(
        row[0]
        for row in server.state.database().query(
            "SELECT individual_id FROM family_individual_connection WHERE family_id=3 "
            "AND delete_flag=0 AND individual_role_type IN (2,3)"
        )
    )
    assert spouses == [3, 4]


@pytest.mark.anyio
async def test_refs_chain_new_records_and_leave_free_text_alone(write_tree):
    result = await call(
        "edit_tree",
        operations=[
            {
                "op": "add_person",
                "first_name": "Justyna",
                "last_name": "Małyska",
                "gender": "F",
                "ref": "j",
            },
            {
                "op": "add_fact",
                "person_id": "$j",
                "tag": "BIRT",
                "date": "26 SEP 1817",
                "description": "$5 za metrykę",
                "ref": "b",
            },
        ],
    )
    person, fact = result["created"]["j"], result["created"]["b"]
    assert f"added person {person}: Justyna Małyska" in result["changes"]
    assert any("description -> $5 za metrykę" in c for c in result["changes"])
    assert f"person {person}: added BIRT fact {fact}" in result["changes"]


@pytest.mark.anyio
async def test_unknown_ref_is_rejected(write_tree):
    with pytest.raises(ToolError, match="unknown reference '\\$nope'"):
        await call(
            "edit_tree", operations=[{"op": "link_child", "family_id": "$nope", "person_id": 1}]
        )


@pytest.mark.anyio
async def test_set_name_through_edit_tree_targets_the_given_language(write_tree):
    # sample person 2: Czech row Anna Kafková (married Herdová), English row Anna Kafkova
    result = await call(
        "edit_tree",
        operations=[{"op": "set_name", "person_id": 2, "language": 20, "former_name": "Nováková"}],
    )
    assert result["changes"] == ["person 2: name set 2 (language 20): former_name='Nováková'"]
    with pytest.raises(ToolError, match="language must be an integer"):
        await call(
            "edit_tree",
            operations=[{"op": "set_name", "person_id": 2, "language": "pl", "aka": "x"}],
        )
    with pytest.raises(ToolError, match="give at least one of"):
        await call("edit_tree", operations=[{"op": "set_name", "person_id": 2}])


@pytest.mark.anyio
async def test_merge_move_and_delete_facts_preview_then_apply(write_tree):
    project, read_copy = write_tree
    operations = [
        {"op": "add_fact", "person_id": 3, "tag": "DEAT", "date": "1823", "ref": "d"},
        {
            "op": "merge_facts",
            "kind": "individual",
            "keep_fact_id": 11,
            "drop_fact_id": "$d",
            "note": "akt 88",
        },
        {"op": "move_fact", "kind": "individual", "fact_id": 12, "to_id": 4},
        {"op": "delete_fact", "kind": "individual", "fact_id": 18},
    ]
    before = project.read_bytes()
    preview = await call("edit_tree", operations=operations)
    assert preview["mode"] == "preview"
    assert project.read_bytes() == before
    assert any("merged into 11" in line for line in preview["changes"])

    applied = await call("edit_tree", operations=operations, apply=True)
    assert applied["changes"] == preview["changes"]
    created = applied["created"]["d"]
    db = sqlite3.connect(project)
    assert db.execute(
        "SELECT count(*) FROM individual_fact_main_data WHERE individual_fact_id IN (?, 18)",
        (created,),
    ).fetchone() == (0,)
    assert polish_header(db, 11) == "inny zapis: data 1823|akt 88"
    assert db.execute(
        "SELECT individual_id FROM individual_fact_main_data WHERE individual_fact_id=12"
    ).fetchone() == (4,)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("operations", "match"),
    [
        (
            [{"op": "merge_facts", "kind": "individual", "keep_fact_id": 10}],
            "missing field 'drop_fact_id'",
        ),
        (
            [{"op": "merge_facts", "kind": "individual", "keep_fact_id": 10, "drop_fact_id": 13}],
            "belong to",
        ),
        ([{"op": "delete_fact", "kind": "individual", "fact_id": 4}], "a description"),
        ([{"op": "move_fact", "kind": "individual", "fact_id": 4, "to_id": 777}], "not found"),
    ],
)
async def test_fact_operations_refuse_unsafe_edits_and_write_nothing(write_tree, operations, match):
    project, read_copy = write_tree
    before = project.read_bytes()
    with pytest.raises(ToolError, match=match):
        await call("edit_tree", operations=operations, apply=True)
    assert project.read_bytes() == before
    assert backups_of(project) == []


@pytest.mark.anyio
async def test_source_operations_chain_refs_preview_then_apply(write_tree):
    project, _ = write_tree
    add_source_tables(project)
    before = project.read_bytes()
    operations = [
        {"op": "add_repository", "name": "AP Lublin", "address": "Lublin", "ref": "r"},
        {
            "op": "add_source",
            "title": "Serniki akta",
            "author": "AP Lublin",
            "type": "parafia",
            "repository_id": "$r",
            "ref": "s",
        },
        {
            "op": "add_citation",
            "source_id": "$s",
            "kind": "individual_fact",
            "target_id": 1,
            "page": "akt 1-1735",
            "description": "akt urodzenia",
            "ref": "c",
        },
        {"op": "set_citation", "citation_id": "$c", "page": "akt 1-1735, skan 3"},
    ]

    preview = await call("edit_tree", operations=operations)
    assert preview["mode"] == "preview"
    assert set(preview["created"]) == {"r", "s", "c"}
    assert project.read_bytes() == before
    assert backups_of(project) == []

    applied = await call("edit_tree", operations=operations, apply=True)
    assert applied["mode"] == "applied"
    assert applied["created"] == preview["created"]
    repo = applied["created"]["r"]
    source = applied["created"]["s"]
    citation = applied["created"]["c"]
    assert Path(applied["backup"]).exists()
    con = sqlite3.connect(project)
    try:
        assert con.execute(
            "SELECT name, address FROM repository_lang_data "
            "WHERE repository_id=? AND data_language=?",
            (repo, edit.POLISH),
        ).fetchone() == ("AP Lublin", "Lublin")
        assert con.execute(
            "SELECT l.title, l.author, l.type, s.repository_id FROM source_lang_data l "
            "JOIN source_main_data s USING(source_id) "
            "WHERE l.source_id=? AND l.data_language=?",
            (source, edit.POLISH),
        ).fetchone() == ("Serniki akta", "AP Lublin", "parafia", repo)
        row = con.execute(
            "SELECT page, confidence, source_id, external_token_on_item_id "
            "FROM citation_main_data WHERE citation_id=?",
            (citation,),
        ).fetchone()
        assert row[:3] == ("akt 1-1735, skan 3", 4, source)
        token = con.execute(
            "SELECT token_on_item_id FROM individual_fact_main_data WHERE individual_fact_id=1"
        ).fetchone()[0]
        assert row[3] == token
        assert con.execute(
            "SELECT description FROM citation_lang_data WHERE citation_id=? AND data_language=?",
            (citation, edit.POLISH),
        ).fetchone() == ("akt urodzenia",)
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        con.close()
    assert server.state.database().scalar("SELECT count(*) FROM repository_main_data") == 1
    assert (
        server.state.database().scalar(
            "SELECT count(*) FROM source_main_data WHERE source_id=?", (source,)
        )
        == 1
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("operations", "match"),
    [
        (
            [{"op": "add_citation", "source_id": 1, "kind": "note", "target_id": 1}],
            "kind must be",
        ),
        (
            [
                {
                    "op": "add_citation",
                    "source_id": 999,
                    "kind": "person",
                    "target_id": 1,
                }
            ],
            "source 999 not found",
        ),
        (
            [{"op": "set_citation", "citation_id": 1}],
            "give at least one of page, description, confidence",
        ),
        (
            [{"op": "move_citation", "citation_id": 1, "kind": "note", "target_id": 1}],
            "kind must be one of",
        ),
        (
            [{"op": "set_deceased", "person_id": 1, "deceased": "tak"}],
            "deceased must be true or false",
        ),
    ],
)
async def test_source_operations_refuse_invalid_input_and_write_nothing(
    write_tree, operations, match
):
    project, read_copy = write_tree
    before_project = project.read_bytes()
    before_read = read_copy.read_bytes()
    with pytest.raises(ToolError, match=match):
        await call("edit_tree", operations=operations, apply=True)
    assert project.read_bytes() == before_project
    assert read_copy.read_bytes() == before_read
    assert backups_of(project) == []
