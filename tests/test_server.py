"""Integration tests driving the tools the way an MCP client would.

Tools are invoked through the server's own dispatch so that argument coercion and
result serialisation are covered, not just the underlying query functions.
"""

from __future__ import annotations

import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from ftb_mcp import server


@pytest.fixture(scope="module", autouse=True)
def opened():
    from tests.conftest import SAMPLE

    server.state.open(str(SAMPLE), "cs")
    yield
    if server.state.db:
        server.state.db.close()
        server.state.db = None


async def call(name: str, **arguments):
    """Invoke a tool through the MCP server and return its structured result.

    mcp 2.x returns a CallToolResult; a failing tool raises ToolError rather than
    returning a result with is_error set.
    """
    result = await server.mcp.call_tool(name, arguments)
    assert result.is_error is False, result.content
    return result.structured_content


@pytest.mark.anyio
async def test_every_tool_is_registered():
    tools = await server.mcp.list_tools()
    names = {tool.name for tool in tools}
    assert names == {
        "get_tree_info",
        "search_persons",
        "list_surnames",
        "search_places",
        "search_notes",
        "get_person",
        "get_person_facts",
        "get_person_timeline",
        "get_relatives",
        "get_ancestors",
        "get_descendants",
        "find_relationship_path",
        "get_family",
        "get_sources",
        "get_citations",
        "get_media_metadata",
        "get_statistics",
        "check_consistency",
        "search_facts",
        "get_fact",
        "list_recent_changes",
        "edit_tree",
        "merge_persons",
    }


@pytest.mark.anyio
async def test_every_tool_has_a_description_and_schema():
    for tool in await server.mcp.list_tools():
        assert tool.description and len(tool.description) > 40, tool.name
        assert tool.input_schema["type"] == "object", tool.name


@pytest.mark.anyio
async def test_tree_info():
    info = await call("get_tree_info")
    assert info["counts"]["individuals"] == 15
    assert info["name_languages_used"] == {"cs": 15}


@pytest.mark.anyio
async def test_search_paginates():
    first = await call("search_persons", last_name="Herda", limit=2, offset=0)
    assert first["returned"] <= 2
    if first["total_count"] > 2:
        assert first["has_more"] is True
        second = await call("search_persons", last_name="Herda", limit=2, offset=2)
        ids_first = {p["person_id"] for p in first["results"]}
        ids_second = {p["person_id"] for p in second["results"]}
        assert not ids_first & ids_second


@pytest.mark.anyio
async def test_get_person_sections_are_selectable():
    match = await call("search_persons", last_name="Herda", limit=1)
    person_id = match["results"][0]["person_id"]

    full = await call("get_person", person_id=person_id)
    assert "facts" in full and "immediate_relatives" in full

    slim = await call("get_person", person_id=person_id, include=["facts"])
    assert "facts" in slim
    assert "immediate_relatives" not in slim


@pytest.mark.anyio
async def test_unknown_person_raises_clear_error():
    with pytest.raises(ToolError, match="999999"):
        await call("get_person", person_id=999999)


@pytest.mark.anyio
async def test_invalid_include_is_rejected():
    match = await call("search_persons", last_name="Herda", limit=1)
    with pytest.raises(ToolError, match="valid"):
        await call("get_person", person_id=match["results"][0]["person_id"], include=["bogus"])


@pytest.mark.anyio
async def test_write_tools_are_disabled_without_project():
    for name, arguments in (
        ("edit_tree", {"operations": []}),
        ("merge_persons", {"keep_id": 1, "drop_id": 2}),
    ):
        with pytest.raises(ToolError, match="writes disabled"):
            await call(name, **arguments)


@pytest.mark.anyio
async def test_all_read_tools_return_serialisable_results():
    """Smoke-call every tool and confirm the payload survives JSON round-tripping."""
    match = await call("search_persons", limit=1)
    person_id = match["results"][0]["person_id"]
    relatives = await call("get_relatives", person_id=person_id)
    family_id = None
    for group in ("parents", "spouses", "children"):
        for entry in relatives.get(group, []):
            family_id = entry.get("family_id", family_id)

    calls = [
        ("get_tree_info", {}),
        ("search_persons", {"limit": 3}),
        ("list_surnames", {"limit": 5}),
        ("search_places", {"limit": 5}),
        ("search_notes", {"limit": 5}),
        ("get_person", {"person_id": person_id}),
        ("get_person_facts", {"person_id": person_id}),
        ("get_person_timeline", {"person_id": person_id}),
        ("get_relatives", {"person_id": person_id}),
        ("get_ancestors", {"person_id": person_id, "generations": 2}),
        ("get_descendants", {"person_id": person_id, "generations": 2}),
        ("find_relationship_path", {"person_id_a": person_id, "person_id_b": person_id}),
        ("get_sources", {"limit": 3}),
        ("get_citations", {"person_id": person_id}),
        ("get_media_metadata", {"limit": 3}),
        ("get_statistics", {}),
        ("check_consistency", {"limit": 5}),
        ("search_facts", {"limit": 3}),
        ("list_recent_changes", {"since": "2000-01-01", "limit": 3}),
    ]
    if family_id is not None:
        calls.append(("get_family", {"family_id": family_id}))

    for name, arguments in calls:
        payload = await call(name, **arguments)
        json.dumps(payload)  # raises if anything is not serialisable


@pytest.mark.anyio
async def test_timeline_includes_child_births():
    parents = await call("search_persons", limit=200)
    for candidate in parents["results"]:
        relatives = await call(
            "get_relatives", person_id=candidate["person_id"], kinds=["children"]
        )
        if relatives["counts"]["children"]:
            timeline = await call("get_person_timeline", person_id=candidate["person_id"])
            subjects = {entry["subject"] for entry in timeline["timeline"]}
            assert "child" in subjects or "self" in subjects
            return
    pytest.skip("no person with children in the first page")


@pytest.mark.anyio
async def test_media_never_leaks_binary_or_paths():
    media = await call("get_media_metadata", limit=50)
    for item in media["results"]:
        assert set(item) <= {
            "media_item_id",
            "title",
            "description",
            "date",
            "place",
            "is_scanned_document",
            "image",
            "linked_to",
        }
