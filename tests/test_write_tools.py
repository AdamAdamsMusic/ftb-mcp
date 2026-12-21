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
        await call("merge_persons", keep_id=1, drop_id=2)


@pytest.mark.anyio
async def test_merge_persons_preview_and_apply(write_tree):
    if not hasattr(edit.Session, "merge_persons"):
        pytest.skip("Session.merge_persons is not implemented yet")
    project, _ = write_tree
    add_merge_tables(project)
    before_project = project.read_bytes()

    preview = await call("merge_persons", keep_id=12, drop_id=14)

    assert preview["mode"] == "preview"
    assert preview["ftb_running"] is False
    assert preview["report"]["keep"] == 12
    assert preview["report"]["drop"] == 14
    assert preview["changes"]
    assert project.read_bytes() == before_project
    assert backups_of(project) == []

    applied = await call("merge_persons", keep_id=12, drop_id=14, apply=True)

    assert applied["mode"] == "applied"
    assert applied["report"]["keep"] == 12
    assert applied["changes"] == preview["changes"]
    assert applied["ftb_running"] is False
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
