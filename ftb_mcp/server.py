"""MCP server exposing a Family Tree Builder or GEDCOM file over HTTP.

Read-only by default: an .ftb file is opened with SQLite's ``mode=ro`` URI, a GEDCOM
file is read once into an in-memory copy, and the read tools never write. When the
server is started with ``--project`` pointing at a live .ftb file, the write tools
``edit_tree`` and ``merge_records`` are enabled: they preview by default, apply only
on request after an automatic backup, and refresh the server's read-only copy. Media
tools return textual metadata only and never image bytes or file paths.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
from contextlib import suppress
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import consistency, edit, facts, queries
from .db import FtbDatabase, FtbDatabaseError
from .gedcom_import import open_gedcom
from .graph import TreeIndex
from .schema import (
    ITEM_TYPE_FAMILY_FACT,
    ITEM_TYPE_INDIVIDUAL,
    ITEM_TYPE_INDIVIDUAL_FACT,
)

log = logging.getLogger("ftb_mcp")

MAX_LIMIT = 200
RELATIVE_KINDS = ("parents", "siblings", "spouses", "children")
PERSON_SECTIONS = ("facts", "families", "notes", "citations", "media")
STAT_METRICS = ("demographics", "lifespans", "names", "places", "completeness", "facts")

# Extensions routed to the GEDCOM importer rather than opened as SQLite.
GEDCOM_SUFFIXES = (".ged", ".gedcom")

mcp = MCPServer(
    name="ftb",
    title="Family Tree Builder",
    version="0.1.0",
    instructions=(
        "Access to a genealogy database exported from MyHeritage Family Tree Builder, "
        "either as an .ftb file or as GEDCOM. Read tools work against either source. "
        "When the server is started with --project pointing at the live .ftb file, "
        "write tools edit_tree and merge_records are enabled. Both default to a preview "
        "that changes nothing: always preview first, show the user the result, and pass "
        "apply=true only after the user confirms. MyHeritage Family Tree Builder must "
        "be closed to apply; every apply makes an automatic backup in the project's "
        "Backup folder, and changes reach MyHeritage on the next Family Tree Builder "
        "sync. Start with get_tree_info to learn the tree's size, languages and date "
        "span. Find people with search_persons (name matching ignores case and "
        "diacritics, so 'Kafkova' matches 'Kafková'), then use the returned person_id "
        "with get_person for a full profile. Use get_relatives, get_ancestors, "
        "get_descendants and find_relationship_path to explore how people connect. "
        "Genealogical dates are often approximate: a date may be a range or carry a "
        "BEF/AFT/BET qualifier, exposed as year_from/year_to alongside the original "
        "display string. Absent data is normal in genealogy -- a missing birth year "
        "means unrecorded, not zero."
    ),
)


class _State:
    """Holds the open database and a per-language index cache."""

    def __init__(self) -> None:
        self.db: FtbDatabase | None = None
        self.default_lang: int = 20
        self._indexes: dict[int, TreeIndex] = {}
        self._lock = threading.RLock()
        self.project: Path | None = None
        self.db_path: Path | None = None

    def open(self, path: str, language: str | None, gedcom: bool | None = None) -> None:
        """Open a tree.

        ``gedcom`` forces the loader; left unset, a ``.ged``/``.gedcom`` extension
        selects the GEDCOM importer and anything else is opened as an .ftb file.
        """
        with self._lock:
            if gedcom is None:
                gedcom = Path(path).suffix.lower() in GEDCOM_SUFFIXES
            opened = open_gedcom(path) if gedcom else FtbDatabase(path)

            # Only replace the current tree once the new one has opened successfully, and
            # release the old connection rather than leaving it to the garbage collector.
            if self.db is not None:
                self.db.close()
            self.db = opened
            self.db_path = None if gedcom else Path(path).expanduser().resolve()
            # Indexes belong to the file they were built from; a reopen must not serve
            # people from the previous tree.
            self._indexes.clear()
            self.default_lang = queries.resolve_language(self.db, language)

    def database(self) -> FtbDatabase:
        with self._lock:
            if self.db is None:
                raise ToolError(
                    "No tree is open. Start the server with --db-path or --gedcom-path."
                )
            return self.db

    def lang(self, requested: str | None) -> int:
        with self._lock:
            if not requested:
                return self.default_lang
            return queries.resolve_language(self.database(), requested)

    def index(self, lang: int) -> TreeIndex:
        """Index for a language, built on first use and cached."""
        with self._lock:
            if lang not in self._indexes:
                self._indexes[lang] = TreeIndex(self.database(), lang)
            return self._indexes[lang]


state = _State()


def _clamp(limit: int | None, default: int = 25) -> int:
    if limit is None:
        return default
    return max(1, min(int(limit), MAX_LIMIT))


def _pick(requested: list[str] | None, allowed: tuple[str, ...]) -> list[str]:
    """Validate a caller's selection against the allowed set, defaulting to all."""
    if not requested:
        return list(allowed)
    chosen = [item for item in requested if item in allowed]
    if not chosen:
        raise ToolError(f"None of {requested} are valid; choose from {list(allowed)}")
    return chosen


def _person_or_error(index: TreeIndex, person_id: int):
    try:
        return index.require(person_id)
    except KeyError as exc:
        raise ToolError(str(exc)) from exc


def _with_fact_citations(
    db: FtbDatabase, facts: list[dict[str, Any]], item_type: int, lang: int
) -> list[dict[str, Any]]:
    """Give every fact a ``citations`` list; uncited facts get []."""
    cited = queries.fact_citations_for(db, [fact["fact_id"] for fact in facts], item_type, lang)
    for fact in facts:
        fact["citations"] = cited.get(fact["fact_id"], [])
    return facts


# ------------------------------------------------------------------ discovery tools


@mcp.tool(
    description=(
        "Overview of the open family tree: name, originating application, GEDCOM "
        "version, available languages, entity counts and the span of recorded years. "
        "Call this first to orient yourself before querying people."
    )
)
def get_tree_info() -> dict[str, Any]:
    db = state.database()
    info = queries.tree_info(db)
    info["name_languages_used"] = state.index(state.default_lang).language_note()
    return info


@mcp.tool(
    description=(
        "Search people by name, gender, life dates or living status. Name matching is "
        "case- and diacritic-insensitive, so 'Kafkova' finds 'Kafková'. Year filters "
        "match only people whose date is actually recorded. Returns compact summaries; "
        "pass a person_id to get_person for the full record."
    )
)
def search_persons(
    name: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
    gender: str | None = None,
    birth_year_from: int | None = None,
    birth_year_to: int | None = None,
    death_year_from: int | None = None,
    death_year_to: int | None = None,
    is_living: bool | None = None,
    limit: int = 25,
    offset: int = 0,
    language: str | None = None,
) -> dict[str, Any]:
    index = state.index(state.lang(language))
    matches = index.search(
        name=name,
        first_name=first_name,
        last_name=last_name,
        gender=gender,
        birth_year_from=birth_year_from,
        birth_year_to=birth_year_to,
        death_year_from=death_year_from,
        death_year_to=death_year_to,
        is_living=is_living,
    )
    limit = _clamp(limit)
    offset = max(0, offset)
    page = matches[offset : offset + limit]
    return {
        "total_count": len(matches),
        "offset": offset,
        "returned": len(page),
        "has_more": offset + len(page) < len(matches),
        "results": [person.summary() for person in page],
    }


@mcp.tool(
    description=(
        "List surnames in the tree with how many people carry each and the span of "
        "birth years they cover. Useful for finding which families the tree documents."
    )
)
def list_surnames(
    prefix: str | None = None, min_count: int = 1, limit: int = 50, language: str | None = None
) -> dict[str, Any]:
    index = state.index(state.lang(language))
    surnames = index.surnames(prefix, max(1, min_count))
    limit = _clamp(limit, 50)
    return {
        "total_count": len(surnames),
        "returned": min(limit, len(surnames)),
        "results": surnames[:limit],
    }


@mcp.tool(
    description=(
        "Search recorded places, ranked by how many events happened there. Place names "
        "are stored per language; each result reports which language it came from."
    )
)
def search_places(
    query: str | None = None, limit: int = 50, language: str | None = None
) -> dict[str, Any]:
    lang = state.lang(language)
    results = queries.search_places(state.database(), lang, query, _clamp(limit, 50))
    return {"returned": len(results), "results": results}


@mcp.tool(
    description=(
        "Full-text search across research notes attached to people and events. Notes "
        "are stored as HTML and returned as clean plain text. Pass an empty query to "
        "browse all notes. Use offset to page through larger result sets."
    )
)
def search_notes(
    query: str = "", limit: int = 25, offset: int = 0, language: str | None = None
) -> dict[str, Any]:
    lang = state.lang(language)
    offset = max(0, offset)
    db = state.database()
    limit = _clamp(limit)
    results = queries.search_notes(db, lang, query, limit, offset)
    total_count = queries.count_notes(db, lang, query)
    return {
        "total_count": total_count,
        "offset": offset,
        "returned": len(results),
        "has_more": offset + len(results) < total_count,
        "results": results,
    }


# --------------------------------------------------------------------- person tools


@mcp.tool(
    description=(
        "Full profile for one person: all recorded name variants, gender, living "
        "status, life events (each event lists its own source citations), immediate "
        "family, research notes, source citations on the person and their events, and "
        "textual media metadata. Use the `include` parameter to request only the "
        "sections you need."
    )
)
def get_person(
    person_id: int, include: list[str] | None = None, language: str | None = None
) -> dict[str, Any]:
    lang = state.lang(language)
    db = state.database()
    index = state.index(lang)
    person = _person_or_error(index, person_id)
    sections = _pick(include, PERSON_SECTIONS)

    profile: dict[str, Any] = person.summary()

    if "facts" in sections:
        profile["facts"] = _with_fact_citations(
            db,
            queries.person_facts(db, [person_id], lang).get(person_id, []),
            ITEM_TYPE_INDIVIDUAL_FACT,
            lang,
        )

    if "families" in sections:
        families = queries.families_of(db, person_id)
        all_ids = families["as_spouse"] + families["as_child"]
        records = queries.family_records(db, all_ids)
        members = queries.family_members(db, all_ids)
        facts = queries.family_facts(db, families["as_spouse"], lang)

        def describe(family_id: int, include_facts: bool) -> dict[str, Any]:
            record = dict(records.get(family_id, {"family_id": family_id}))
            record["members"] = [
                {**index.people[m["person_id"]].summary(), "role": m["role"]}
                for m in members.get(family_id, [])
                if m["person_id"] in index.people
            ]
            if include_facts:
                record["facts"] = _with_fact_citations(
                    db, facts.get(family_id, []), ITEM_TYPE_FAMILY_FACT, lang
                )
            return record

        profile["families_as_spouse"] = [describe(fid, True) for fid in families["as_spouse"]]
        profile["families_as_child"] = [describe(fid, False) for fid in families["as_child"]]
        profile["immediate_relatives"] = index.relatives(person_id, list(RELATIVE_KINDS))

    if "notes" in sections:
        profile["notes"] = queries.notes_for(db, [person_id], ITEM_TYPE_INDIVIDUAL, lang).get(
            person_id, []
        )
        fact_ids = [
            row["individual_fact_id"]
            for row in db.query(
                "SELECT individual_fact_id FROM individual_fact_main_data "
                "WHERE individual_id = :pid AND delete_flag = 0",
                {"pid": person_id},
            )
        ]
        fact_notes = queries.notes_for(db, fact_ids, ITEM_TYPE_INDIVIDUAL_FACT, lang)
        flattened = [note for notes in fact_notes.values() for note in notes]
        if flattened:
            profile["event_notes"] = flattened

    if "citations" in sections:
        profile["citations"] = queries.person_citations(db, person_id, lang)

    if "media" in sections:
        profile["media"] = queries.media_for(db, lang, person_id=person_id, limit=50)

    return profile


@mcp.tool(
    description=(
        "Life events for a person -- birth, death, burial, occupation, residence, "
        "census and custom events -- in chronological order, with events of unknown "
        "date last. Filter with `tags` using GEDCOM tags such as BIRT, DEAT or OCCU."
    )
)
def get_person_facts(
    person_id: int, tags: list[str] | None = None, language: str | None = None
) -> dict[str, Any]:
    lang = state.lang(language)
    index = state.index(lang)
    person = _person_or_error(index, person_id)
    facts = queries.person_facts(state.database(), [person_id], lang, tags).get(person_id, [])
    return {
        "person_id": person_id,
        "name": person.full_name,
        "returned": len(facts),
        "available_tags": queries.FACT_TAGS,
        "facts": facts,
    }


@mcp.tool(
    description=(
        "A person's life story in one chronological sequence, merging their own events "
        "with family events they took part in -- marriages, divorces, and the births of "
        "their children. Undated events are listed at the end."
    )
)
def get_person_timeline(
    person_id: int, include_family_events: bool = True, language: str | None = None
) -> dict[str, Any]:
    lang = state.lang(language)
    db = state.database()
    index = state.index(lang)
    person = _person_or_error(index, person_id)

    entries: list[dict[str, Any]] = []
    for fact in queries.person_facts(db, [person_id], lang).get(person_id, []):
        entries.append({**fact, "subject": "self"})

    if include_family_events:
        families = queries.families_of(db, person_id)["as_spouse"]
        for family_id, family_facts in queries.family_facts(db, families, lang).items():
            for fact in family_facts:
                entries.append({**fact, "subject": "family", "family_id": family_id})

        children = list(dict.fromkeys(index.children(person_id)))
        for child_id, child_facts in queries.person_facts(db, children, lang, ["BIRT"]).items():
            for fact in child_facts:
                entries.append(
                    {
                        **fact,
                        "subject": "child",
                        "type": "Birth of child",
                        "person_id": child_id,
                        "person_name": index.people[child_id].full_name,
                    }
                )

    entries.sort(
        key=lambda e: (
            e["date"] is None or e["date"]["sort_key"] is None,
            (e["date"] or {}).get("sort_key") or 0,
        )
    )
    return {
        "person_id": person_id,
        "name": person.full_name,
        "returned": len(entries),
        "timeline": entries,
    }


# ------------------------------------------------------------------ relation tools


@mcp.tool(
    description=(
        "Immediate family of a person: parents, siblings, spouses and children. Each "
        "relative carries the relationship type recorded in the tree, so adopted and "
        "foster links are distinguishable from natural ones."
    )
)
def get_relatives(
    person_id: int, kinds: list[str] | None = None, language: str | None = None
) -> dict[str, Any]:
    index = state.index(state.lang(language))
    person = _person_or_error(index, person_id)
    groups = index.relatives(person_id, _pick(kinds, RELATIVE_KINDS))
    return {
        "person_id": person_id,
        "name": person.full_name,
        "counts": {kind: len(members) for kind, members in groups.items()},
        **groups,
    }


@mcp.tool(
    description=(
        "Direct ancestors of a person as a pedigree tree, with standard Ahnentafel "
        "numbering (subject 1, father 2n, mother 2n+1). Nodes at the depth limit are "
        "flagged with has_more_ancestors when the line continues further back."
    )
)
def get_ancestors(
    person_id: int, generations: int = 4, language: str | None = None
) -> dict[str, Any]:
    index = state.index(state.lang(language))
    _person_or_error(index, person_id)
    return index.ancestors(person_id, max(1, min(int(generations), 15)))


@mcp.tool(
    description=(
        "Descendants of a person as a tree, with a count of how many were found in "
        "each generation. Nodes at the depth limit are flagged with "
        "has_more_descendants when the line continues."
    )
)
def get_descendants(
    person_id: int, generations: int = 3, language: str | None = None
) -> dict[str, Any]:
    index = state.index(state.lang(language))
    _person_or_error(index, person_id)
    return index.descendants(person_id, max(1, min(int(generations), 15)))


@mcp.tool(
    description=(
        "How two people are related. Returns the shortest chain of parent, child and "
        "spouse links between them plus a kinship label such as 'first cousin once "
        "removed'. Paths routed through a marriage are labelled as relationships by "
        "marriage, since no single English term applies."
    )
)
def find_relationship_path(
    person_id_a: int, person_id_b: int, max_depth: int = 15, language: str | None = None
) -> dict[str, Any]:
    index = state.index(state.lang(language))
    person_a = _person_or_error(index, person_id_a)
    person_b = _person_or_error(index, person_id_b)
    result = index.relationship_path(person_id_a, person_id_b, max(1, min(int(max_depth), 25)))
    return {
        "person_a": {"person_id": person_id_a, "name": person_a.full_name},
        "person_b": {"person_id": person_id_b, "name": person_b.full_name},
        **result,
    }


@mcp.tool(
    description=(
        "One family unit: its spouses, marital status, marriage and divorce events "
        "(each event lists its own source citations), and its children in the order "
        "recorded by the tree's author."
    )
)
def get_family(family_id: int, language: str | None = None) -> dict[str, Any]:
    lang = state.lang(language)
    db = state.database()
    index = state.index(lang)

    record = queries.family_records(db, [family_id]).get(family_id)
    if record is None:
        raise ToolError(f"No family with id {family_id} in this tree")

    members = queries.family_members(db, [family_id]).get(family_id, [])
    detailed = [
        {**index.people[m["person_id"]].summary(), "role": m["role"], "role_code": m["role_code"]}
        for m in members
        if m["person_id"] in index.people
    ]
    return {
        **record,
        "spouses": [m for m in detailed if m["role_code"] in (2, 3)],
        "children": [m for m in detailed if m["role_code"] not in (2, 3)],
        "facts": _with_fact_citations(
            db,
            queries.family_facts(db, [family_id], lang).get(family_id, []),
            ITEM_TYPE_FAMILY_FACT,
            lang,
        ),
    }


# ------------------------------------------------------------------ evidence tools


@mcp.tool(
    description=(
        "Genealogical sources cited in the tree -- archives, record collections, "
        "matched family trees -- with author, publisher and how many citations each "
        "supports. Filter by id or search across title, author and body text."
    )
)
def get_sources(
    source_id: int | None = None,
    query: str | None = None,
    limit: int = 25,
    language: str | None = None,
) -> dict[str, Any]:
    lang = state.lang(language)
    results = queries.search_sources(state.database(), lang, source_id, query, _clamp(limit))
    return {"returned": len(results), "results": results}


@mcp.tool(
    description=(
        "Source citations, optionally for one person or from one source. With person_id, "
        "results cover the person, their individual facts and family facts of families "
        "where they are a spouse; each result carries attached_to (person, "
        "individual_fact or family_fact), with fact_id and fact_tag for facts and "
        "family_id for family facts. Each citation carries the transcribed record text, "
        "a confidence level, and either a page reference or a record URL."
    )
)
def get_citations(
    person_id: int | None = None,
    source_id: int | None = None,
    limit: int = 25,
    language: str | None = None,
) -> dict[str, Any]:
    lang = state.lang(language)
    db = state.database()
    limit = _clamp(limit)

    if person_id is not None:
        index = state.index(lang)
        _person_or_error(index, person_id)
        results = queries.person_citations(db, person_id, lang, limit)
        if source_id is not None:
            results = [c for c in results if c["source_id"] == source_id]
        return {"person_id": person_id, "returned": len(results), "results": results}

    if source_id is None:
        raise ToolError("Provide person_id, source_id, or both")

    rows = db.query(
        "SELECT t.entity_id FROM citation_main_data c "
        "JOIN token_on_item t ON t.token_on_item_id = c.external_token_on_item_id "
        "WHERE c.delete_flag = 0 AND c.source_id = :sid AND t.item_type = :itype "
        "LIMIT :limit",
        {"sid": source_id, "itype": ITEM_TYPE_INDIVIDUAL, "limit": limit},
    )
    person_ids = list(dict.fromkeys(row["entity_id"] for row in rows))
    found = queries.citations_for(db, person_ids, ITEM_TYPE_INDIVIDUAL, lang, limit)
    index = state.index(lang)
    results = []
    for pid, citations in found.items():
        for citation in citations:
            if citation["source_id"] != source_id:
                continue
            person = index.get(pid)
            results.append(
                {**citation, "person_id": pid, "person_name": person.full_name if person else None}
            )
    return {"source_id": source_id, "returned": len(results), "results": results}


@mcp.tool(
    description=(
        "Metadata for photos and documents, including title, description, date, place, "
        "scanned-document status, image filename and dimensions, and linked people, facts "
        "and families. Returns no image data, binary content or directory paths."
    )
)
def get_media_metadata(
    person_id: int | None = None,
    limit: int = 25,
    offset: int = 0,
    language: str | None = None,
) -> dict[str, Any]:
    lang = state.lang(language)
    if person_id is not None:
        _person_or_error(state.index(lang), person_id)
    results = queries.media_for(
        state.database(), lang, person_id=person_id, limit=_clamp(limit), offset=max(0, offset)
    )
    return {"returned": len(results), "offset": max(0, offset), "results": results}


@mcp.tool(
    description=(
        "Search life events and family events (marriages) across the whole tree by text in "
        "the event description (e.g. an act number 'akt 78-1854'), by place text, GEDCOM tags "
        "(BIRT, DEAT, MARR, ...), year range, and whether a scan/photo is attached to the "
        "event. Text and place matching ignore case and diacritics. Use it to list everyone "
        "with events in a village, find which facts cite a record, or find act-citing events "
        "without an attached scan (text='akt', has_media=false)."
    )
)
def search_facts(
    text: str | None = None,
    place: str | None = None,
    tags: list[str] | None = None,
    kind: str | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    has_media: bool | None = None,
    limit: int = 25,
    offset: int = 0,
    language: str | None = None,
) -> dict[str, Any]:
    lang = state.lang(language)
    try:
        return facts.search_facts(
            state.database(),
            state.index(lang),
            lang,
            text=text,
            place=place,
            tags=tags,
            kind=kind,
            year_from=year_from,
            year_to=year_to,
            has_media=has_media,
            limit=_clamp(limit),
            offset=max(0, offset),
        )
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    description=(
        "One event by fact_id (from get_person, search_facts or check_consistency): date, "
        "place, description, owner person or family (with spouses and children), notes, "
        "source citations and ids of attached media. kind is 'individual' (default) or "
        "'family'."
    )
)
def get_fact(fact_id: int, kind: str = "individual", language: str | None = None) -> dict[str, Any]:
    lang = state.lang(language)
    try:
        return facts.get_fact(state.database(), state.index(lang), lang, fact_id, kind)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    description=(
        "People whose last-update time is on or after a date ('YYYY-MM-DD' or "
        "'YYYY-MM-DDTHH:MM', local time; default the last 7 days), newest first, with change "
        "and creation times. Family Tree Builder, MyHeritage sync and direct database edits "
        "set this time; a bulk edit stamps every person it touched with the same time, so "
        "group results by changed_at to see separate edit batches."
    )
)
def list_recent_changes(
    since: str | None = None, limit: int = 50, offset: int = 0, language: str | None = None
) -> dict[str, Any]:
    lang = state.lang(language)
    try:
        return facts.recent_changes(
            state.database(),
            state.index(lang),
            since=since,
            limit=_clamp(limit, 50),
            offset=max(0, offset),
        )
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    description=(
        "Aggregate statistics over the whole tree: gender and living-status breakdown, "
        "average lifespan by birth century, most common names, most frequent places, "
        "fact-type frequency, and how complete the research is (share of people with a "
        "known birth date, a place, or a source citation)."
    )
)
def get_statistics(metrics: list[str] | None = None, language: str | None = None) -> dict[str, Any]:
    lang = state.lang(language)
    chosen = _pick(metrics, STAT_METRICS)
    result = queries.statistics(state.database(), lang, chosen)
    if "names" in chosen:
        result["names"] = state.index(lang).stats_names()
    return result


@mcp.tool(
    description=(
        "Find inconsistencies in the tree like MyHeritage's Tree Consistency Checker: impossible "
        "or unlikely dates (death before birth, child after a parent's death, parents too "
        "young or old, marriage too young, siblings born too close, events before birth or "
        "after death, implausibly old living people), duplicate birth/death facts, married "
        "surnames entered as birth surnames, same-named siblings, disconnected people, "
        "date-like places, double spaces, and surname/place spelling variants. Polish "
        "feminine surname forms (-ska/-ski, -cka/-cki, -na/-ny) are not reported as spelling "
        "variants. Filter with `checks` (ids in `counts_by_check`) and `person_id`."
    )
)
def check_consistency(
    checks: list[str] | None = None,
    person_id: int | None = None,
    limit: int = 50,
    offset: int = 0,
    language: str | None = None,
) -> dict[str, Any]:
    lang = state.lang(language)
    index = state.index(lang)
    if person_id is not None:
        _person_or_error(index, person_id)
    try:
        return consistency.check_consistency(
            state.database(),
            index,
            lang,
            checks=checks,
            person_id=person_id,
            limit=_clamp(limit, 50),
            offset=max(0, int(offset)),
        )
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


# ------------------------------------------------------------------------- write tools


def _require_project() -> Path:
    if state.project is None:
        raise ToolError("writes disabled: start the server with --project")
    project = Path(state.project).expanduser().resolve()
    if not project.is_file():
        raise ToolError(f"project file not found: {project}")
    return project


def _rollback_quietly(session: edit.Session) -> None:
    """Best-effort cleanup after a failed edit; commit may already have closed the DB."""
    with suppress(Exception):
        session.rollback()


def _refresh_read_copy(project: Path) -> None:
    """Replace the read-only copy the server queries with the freshly committed project."""
    with state._lock:
        read = state.db_path
        if read is None:
            return
        read = Path(read).expanduser().resolve()
        if read == project.resolve():
            return
        lang = state.default_lang
        if state.db is not None:
            state.db.close()
            state.db = None
        new = Path(str(read) + ".new")
        new.unlink(missing_ok=True)
        try:
            edit._sqlite_copy(project, new)
            os.replace(new, read)
        except Exception:
            new.unlink(missing_ok=True)
            raise
        for suffix in ("-wal", "-shm"):
            Path(str(read) + suffix).unlink(missing_ok=True)
        state.open(str(read), str(lang), gedcom=False)


_OPERATION_FIELDS: dict[str, tuple[str, ...]] = {
    "set_date": ("kind", "fact_id", "date"),
    "set_place": ("kind", "fact_id", "place"),
    "set_description": ("kind", "fact_id", "text", "mode"),
    "add_fact": ("person_id", "tag"),
    "add_family_fact": ("family_id", "tag"),
    "add_person": ("first_name", "last_name", "gender"),
    "set_deceased": ("person_id",),
    "set_gender": ("person_id", "gender"),
    "add_family": ("husband_id", "wife_id"),
    "link_child": ("family_id", "person_id"),
    "set_name": ("person_id",),
    "remove_name_set": ("person_id", "data_set"),
    "replace_spouse": ("family_id", "old_person_id", "new_person_id"),
    "unlink_child": ("family_id", "person_id"),
    "unlink_spouse": ("family_id", "person_id"),
    "attach_image": ("kind", "fact_id", "path", "title"),
    "link_media": ("media_id", "kind", "target_id"),
    "unlink_media": ("media_id", "kind", "target_id"),
    "set_media_title": ("media_id", "title"),
    "merge_facts": ("kind", "keep_fact_id", "drop_fact_id"),
    "move_fact": ("kind", "fact_id", "to_id"),
    "delete_fact": ("kind", "fact_id"),
    "add_repository": ("name",),
    "add_source": ("title",),
    "set_source": ("source_id",),
    "add_citation": ("source_id", "kind", "target_id"),
    "set_citation": ("citation_id",),
    "move_citation": ("citation_id", "kind", "target_id"),
    "merge_sources": ("keep_source_id", "drop_source_id"),
    "delete_source": ("source_id",),
    "add_note": ("kind", "target_id", "text"),
    "edit_note": ("note_id", "find", "replace"),
    "set_cause": ("fact_id", "text"),
    "set_event_type": ("fact_id", "label"),
}


def _validate_operations(operations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(operations, list):
        raise ToolError("operations must be a list of objects")
    for index, op in enumerate(operations):
        if not isinstance(op, dict):
            raise ToolError(f"operation {index}: must be an object")
        name = op.get("op")
        if not isinstance(name, str) or not name:
            raise ToolError(f"operation {index}: missing field 'op'")
        if name not in _OPERATION_FIELDS:
            choices = ", ".join(sorted(_OPERATION_FIELDS))
            raise ToolError(f"operation {index}: unknown op {name!r}; expected one of {choices}")
        for field in _OPERATION_FIELDS[name]:
            if field not in op:
                raise ToolError(f"operation {index} ({name}): missing field {field!r}")
        if name == "set_description" and op["mode"] not in ("replace", "append"):
            raise ToolError(
                f"operation {index} (set_description): mode must be 'replace' or 'append'"
            )
        if name == "set_name":
            if not isinstance(op.get("language", edit.POLISH), int) or isinstance(
                op.get("language"), bool
            ):
                raise ToolError(f"operation {index} (set_name): language must be an integer")
            if not any(field in op for field in edit.Session.NAME_FIELDS):
                choices = ", ".join(edit.Session.NAME_FIELDS)
                raise ToolError(f"operation {index} (set_name): give at least one of {choices}")
        if name == "set_source":
            if not isinstance(op.get("language", edit.POLISH), int) or isinstance(
                op.get("language"), bool
            ):
                raise ToolError(f"operation {index} (set_source): language must be an integer")
            if not any(field in op for field in edit.Session.SOURCE_FIELDS):
                choices = ", ".join(edit.Session.SOURCE_FIELDS)
                raise ToolError(f"operation {index} (set_source): give at least one of {choices}")
        if name == "add_citation":
            kinds = edit.Session.CITATION_KINDS
            if op["kind"] not in kinds:
                raise ToolError(
                    f"operation {index} (add_citation): kind must be one of {', '.join(kinds)}"
                )
        if name == "set_deceased" and not isinstance(op.get("deceased", True), bool):
            raise ToolError(f"operation {index} (set_deceased): deceased must be true or false")
        if name == "add_note" and not isinstance(op.get("private", False), bool):
            raise ToolError(f"operation {index} (add_note): private must be true or false")
        if (
            name in ("move_citation", "link_media", "unlink_media", "add_note")
            and op["kind"] not in edit.Session.CITATION_KINDS
        ):
            kinds = ", ".join(edit.Session.CITATION_KINDS)
            raise ToolError(f"operation {index} ({name}): kind must be one of {kinds}")
        if name == "set_citation" and not any(
            field in op for field in ("page", "description", "confidence")
        ):
            raise ToolError(
                f"operation {index} (set_citation): give at least one of page, description, "
                "confidence"
            )
    return operations


_ID_FIELDS = frozenset(
    {
        "person_id",
        "family_id",
        "fact_id",
        "husband_id",
        "wife_id",
        "old_person_id",
        "new_person_id",
        "data_set",
        "keep_fact_id",
        "drop_fact_id",
        "to_id",
        "source_id",
        "repository_id",
        "target_id",
        "keep_source_id",
        "drop_source_id",
        "citation_id",
        "media_id",
        "note_id",
    }
)


def _resolve_refs(op: dict[str, Any], refs: dict[str, int]) -> dict[str, Any]:
    """Replace '$name' in id fields with the ids of records created earlier in the same call."""
    resolved = dict(op)
    for key in _ID_FIELDS & op.keys():
        value = op[key]
        if isinstance(value, str) and value.startswith("$"):
            if value[1:] not in refs:
                raise ToolError(f"{op['op']}: unknown reference {value!r}")
            resolved[key] = refs[value[1:]]
    return resolved


def _apply_operation(session: edit.Session, op: dict[str, Any], refs: dict[str, int]) -> None:
    name = op["op"]
    created: int | None = None
    if name == "set_date":
        session.set_date(op["kind"], op["fact_id"], op["date"])
    elif name == "set_place":
        session.set_place(op["kind"], op["fact_id"], op["place"])
    elif name == "set_description":
        kind, fact_id, text, mode = op["kind"], op["fact_id"], op["text"], op["mode"]
        if mode == "replace":
            session.set_description(kind, fact_id, text)
            return
        if kind not in ("individual", "family"):
            raise edit.EditError("kind must be individual or family")
        key = f"{kind}_fact_id"
        lang_table = f"{kind}_fact_lang_data"
        row = session.db.execute(
            f"SELECT header FROM {lang_table} WHERE {key}=? AND data_language=?",
            (fact_id, edit.POLISH),
        ).fetchone()
        current = row[0] if row and row[0] else ""
        session.set_description(kind, fact_id, f"{current}|{text}" if current else text)
    elif name == "add_fact":
        created = session.add_individual_fact(
            op["person_id"],
            op["tag"],
            op.get("date"),
            op.get("place"),
            op.get("description"),
        )
    elif name == "add_family_fact":
        created = session.add_family_fact(
            op["family_id"], op["tag"], op.get("date"), op.get("place"), op.get("description")
        )
    elif name == "add_person":
        created = session.add_person(
            op["first_name"],
            op["last_name"],
            op["gender"],
            married_surname=op.get("married_surname", ""),
            aka=op.get("aka", ""),
            deceased=op.get("deceased", True),
        )
    elif name == "set_deceased":
        session.set_deceased(op["person_id"], op.get("deceased", True))
    elif name == "set_gender":
        session.set_gender(op["person_id"], op["gender"])
    elif name == "add_family":
        created = session.add_family(op["husband_id"], op["wife_id"], op.get("status", 3))
    elif name == "link_child":
        session.link_child(op["family_id"], op["person_id"])
    elif name == "set_name":
        fields = {k: op[k] for k in edit.Session.NAME_FIELDS if k in op}
        session.set_name(
            op["person_id"], op.get("data_set"), language=op.get("language", edit.POLISH), **fields
        )
    elif name == "remove_name_set":
        session.remove_name_set(op["person_id"], op["data_set"])
    elif name == "replace_spouse":
        session.replace_spouse(op["family_id"], op["old_person_id"], op["new_person_id"])
    elif name == "unlink_child":
        session.unlink_child(op["family_id"], op["person_id"])
    elif name == "unlink_spouse":
        session.unlink_spouse(op["family_id"], op["person_id"])
    elif name == "attach_image":
        created = session.attach_image(op["kind"], op["fact_id"], Path(op["path"]), op["title"])
    elif name == "link_media":
        session.link_media(op["media_id"], op["kind"], op["target_id"])
    elif name == "unlink_media":
        session.unlink_media(
            op["media_id"], op["kind"], op["target_id"], allow_last=op.get("allow_last") is True
        )
    elif name == "set_media_title":
        session.set_media_title(op["media_id"], op["title"])
    elif name == "merge_facts":
        session.merge_facts(
            op["kind"],
            op["keep_fact_id"],
            op["drop_fact_id"],
            date=op.get("date"),
            place=op.get("place"),
            note=op.get("note"),
        )
    elif name == "move_fact":
        session.move_fact(op["kind"], op["fact_id"], op["to_id"])
    elif name == "delete_fact":
        session.delete_fact(op["kind"], op["fact_id"])
    elif name == "add_repository":
        created = session.add_repository(
            op["name"],
            address=op.get("address", ""),
            website=op.get("website", ""),
            email=op.get("email", ""),
            phone=op.get("phone", ""),
        )
    elif name == "add_source":
        created = session.add_source(
            op["title"],
            author=op.get("author", ""),
            publisher=op.get("publisher", ""),
            abbreviation=op.get("abbreviation", ""),
            text=op.get("text", ""),
            type=op.get("type", ""),
            repository_id=op.get("repository_id"),
        )
    elif name == "set_source":
        fields = {k: op[k] for k in edit.Session.SOURCE_FIELDS if k in op}
        session.set_source(op["source_id"], language=op.get("language", edit.POLISH), **fields)
    elif name == "add_citation":
        created = session.add_citation(
            op["source_id"],
            op["kind"],
            op["target_id"],
            page=op.get("page", ""),
            description=op.get("description", ""),
            confidence=op.get("confidence"),
        )
    elif name == "set_citation":
        session.set_citation(
            op["citation_id"],
            page=op.get("page"),
            description=op.get("description"),
            confidence=op.get("confidence"),
        )
    elif name == "move_citation":
        session.move_citation(op["citation_id"], op["kind"], op["target_id"])
    elif name == "merge_sources":
        session.merge_sources(op["keep_source_id"], op["drop_source_id"])
    elif name == "delete_source":
        session.delete_source(op["source_id"])
    elif name == "add_note":
        created = session.add_note(
            op["kind"], op["target_id"], op["text"], private=op.get("private", False)
        )
    elif name == "edit_note":
        session.edit_note(op["note_id"], op["find"], op["replace"])
    elif name == "set_cause":
        session.set_cause(op["fact_id"], op["text"])
    elif name == "set_event_type":
        session.set_event_type(op["fact_id"], op["label"])
    if created is not None and op.get("ref"):
        refs[str(op["ref"])] = created


@mcp.tool(
    description=(
        "Edit the live Family Tree Builder (.ftb) tree. Each operation is one of: "
        "{op:'set_date', kind, fact_id, date|null}, "
        "{op:'set_place', kind, fact_id, place}, "
        "{op:'set_description', kind, fact_id, text, mode:'replace'|'append'} "
        "(append joins with '|' to the current Polish description), "
        "{op:'add_fact', person_id, tag, date?, place?, description?, ref?}, "
        "{op:'add_family_fact', family_id, tag, date?, place?, description?, ref?} (DIV also "
        "marks the couple divorced), "
        "{op:'add_person', first_name, last_name, gender:'M'|'F'|'U', married_surname?, aka?, "
        "deceased? (default true), ref?}, "
        "{op:'add_family', husband_id|null, wife_id|null, status? (3 married), ref?}, "
        "{op:'link_child', family_id, person_id}, "
        "{op:'set_name', person_id, data_set?, language? (16 Polish), first_name?, last_name?, "
        "married_surname?, former_name?, aka?, nickname?} (data_set defaults to the main name), "
        "{op:'remove_name_set', person_id, data_set} (an alternate name without sources), "
        "{op:'replace_spouse', family_id, old_person_id, new_person_id}, "
        "{op:'unlink_child', family_id, person_id} (detach a wrong parent family; the "
        "person stays), "
        "{op:'unlink_spouse', family_id, person_id} (detach a wrong spouse; the family keeps "
        "the other spouse, children and events), "
        "{op:'attach_image', kind, fact_id, path, title}, "
        "{op:'link_media', media_id, kind, target_id} (also show an existing scan on a "
        "'person', 'family', 'individual_fact' or 'family_fact'), "
        "{op:'unlink_media', media_id, kind, target_id, allow_last?} (remove a wrong link; the "
        "last one only with allow_last true), {op:'set_media_title', media_id, title}, "
        "{op:'merge_facts', kind, keep_fact_id, drop_fact_id, date?, place?, note?} (two "
        "records of one event of the same person or family: the kept fact gets date/place "
        "when given, else its own values refined by the other's; every date, place or age "
        "the result no longer shows is written into its Polish description as 'inny zapis: "
        "...', descriptions are joined, note is appended, citations, notes and media move "
        "over, then the other record is deleted), "
        "{op:'move_fact', kind, fact_id, to_id} (to another person or family, with its "
        "sources and media), "
        "{op:'delete_fact', kind, fact_id} (only a fact that records nothing; anything else "
        "must be merged), "
        "{op:'add_repository', name, address?, website?, email?, phone?, ref?}, "
        "{op:'add_source', title, author?, publisher?, abbreviation?, text?, type?, "
        "repository_id?, ref?}, "
        "{op:'set_source', source_id, language? (16 Polish), title?, author?, publisher?, "
        "abbreviation?, text?, type?}, "
        "{op:'add_citation', source_id, kind:'person'|'family'|'individual_fact'|"
        "'family_fact', target_id, page?, description?, confidence? (0-4, default 4 direct "
        "and primary), ref?}, "
        "{op:'set_citation', citation_id, page?, description?, confidence?} (change an "
        "existing citation; source and cited record stay), "
        "{op:'move_citation', citation_id, kind:'person'|'family'|'individual_fact'|"
        "'family_fact', target_id} (re-attach a citation; source, page and description stay), "
        "{op:'set_deceased', person_id, deceased? (default true; false marks living)}, "
        "{op:'set_gender', person_id, gender:'M'|'F'|'U'} (not for a spouse), "
        "{op:'merge_sources', keep_source_id, drop_source_id} (only when every non-empty "
        "field of the dropped source equals or is contained in the kept one; moves its "
        "citations, notes and media, then deletes it), "
        "{op:'delete_source', source_id} (only a source with no citations, notes or media), "
        "{op:'add_note', kind:'person'|'family'|'individual_fact'|'family_fact', target_id, "
        "text, private? (default false), ref?} (plain text; a blank line starts a paragraph, "
        "web addresses become links), "
        "{op:'edit_note', note_id, find, replace} (find must occur exactly once; the rest of "
        "the note and its formatting stay), "
        "{op:'set_cause', fact_id, text} (cause of death of an individual DEAT fact), "
        "{op:'set_event_type', fact_id, label} (name of a custom individual fact); "
        "kind for facts is 'individual' or "
        "'family'. An operation that creates a record can carry ref:'name'; later "
        "operations use '$name' in place of the new id (returned under created). "
        "Preview first (apply=false, the default): nothing is written and the "
        "returned changes list is exactly what would happen. Call again with apply=true "
        "only after the user confirms. MyHeritage Family Tree Builder must be closed to "
        "apply. Every apply makes an automatic backup in the project's Backup folder and "
        "refreshes the server's read copy; changes reach MyHeritage on the next Family "
        "Tree Builder sync."
    )
)
def edit_tree(operations: list[dict[str, Any]], apply: bool = False) -> dict[str, Any]:
    project = _require_project()
    validated = _validate_operations(operations)
    session = edit.Session(project, project.parent.parent / "Backup")
    done = False
    try:
        try:
            refs: dict[str, int] = {}
            for op in validated:
                _apply_operation(session, _resolve_refs(op, refs), refs)
            changes = list(session.log)
            if not apply:
                running = edit.ftb_running()
                result = {
                    "mode": "preview",
                    "changes": changes,
                    "created": refs,
                    "ftb_running": running,
                    "note": "nothing written",
                }
                session.rollback()
                done = True
                return result
            backup = session.commit()
            done = True
        except edit.EditError as exc:
            raise ToolError(str(exc)) from exc
    finally:
        if not done:
            _rollback_quietly(session)
    _refresh_read_copy(project)
    return {"mode": "applied", "changes": changes, "created": refs, "backup": str(backup)}


def _validate_merge_pairs(label: str, pairs: list[list[int]] | None) -> list[tuple[int, int]]:
    if pairs is None:
        return []
    if not isinstance(pairs, list):
        raise ToolError(f"{label} must be a list of [keep_id, drop_id] pairs")
    result: list[tuple[int, int]] = []
    for index, pair in enumerate(pairs):
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or not all(isinstance(value, int) and not isinstance(value, bool) for value in pair)
        ):
            raise ToolError(f"{label}[{index}] must be a pair [keep_id, drop_id] of two ints")
        result.append((pair[0], pair[1]))
    return result


@mcp.tool(
    description=(
        "Merge duplicate people and duplicate families in the live Family Tree Builder "
        "(.ftb) tree together in one step and one backup. Each item in persons and "
        "families is a pair [keep_id, drop_id]; every person pair is merged first, in the "
        "given order, then every family pair, folding equal names, facts and events and "
        "moving everything else to the kept record. Merge the people of a duplicated "
        "couple first and list the families that now record the same couple (the person "
        "report lists them under duplicate_families) in families. Preview first (apply=false, "
        "the default): nothing is written and the reports show exactly what would be "
        "merged. Call again with apply=true only after the user confirms. MyHeritage "
        "Family Tree Builder must be closed to apply. Every apply makes an automatic "
        "backup in the project's Backup folder and refreshes the server's read copy; "
        "changes reach MyHeritage on the next Family Tree Builder sync. unlink_children, "
        "pairs [family_id, person_id] run after the merges, detaches a wrong parent family "
        "from a merged person (person reports list such people under parent_families)."
    )
)
def merge_records(
    persons: list[list[int]] | None = None,
    families: list[list[int]] | None = None,
    unlink_children: list[list[int]] | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    person_pairs = _validate_merge_pairs("persons", persons)
    family_pairs = _validate_merge_pairs("families", families)
    unlink_pairs = _validate_merge_pairs("unlink_children", unlink_children)
    if not person_pairs and not family_pairs and not unlink_pairs:
        raise ToolError("provide at least one person or family pair to merge")
    project = _require_project()
    session = edit.Session(project, project.parent.parent / "Backup")
    done = False
    try:
        try:
            person_reports = [session.merge_persons(keep, drop) for keep, drop in person_pairs]
            family_reports = [session.merge_families(keep, drop) for keep, drop in family_pairs]
            for family_id, person_id in unlink_pairs:
                session.unlink_child(family_id, person_id)
            changes = list(session.log)
            if not apply:
                running = edit.ftb_running()
                result = {
                    "mode": "preview",
                    "persons": person_reports,
                    "families": family_reports,
                    "changes": changes,
                    "ftb_running": running,
                }
                session.rollback()
                done = True
                return result
            backup = session.commit()
            done = True
        except edit.EditError as exc:
            raise ToolError(str(exc)) from exc
    finally:
        if not done:
            _rollback_quietly(session)
    _refresh_read_copy(project)
    return {
        "mode": "applied",
        "persons": person_reports,
        "families": family_reports,
        "changes": changes,
        "backup": str(backup),
    }


# ------------------------------------------------------------------------- entrypoint


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ftb-mcp",
        description=("MCP server exposing a MyHeritage Family Tree Builder (.ftb) or GEDCOM file."),
    )
    parser.add_argument(
        "--db-path",
        default=os.environ.get("FTB_DB_PATH"),
        help="Path to the .ftb file (or set FTB_DB_PATH). A .ged/.gedcom path here is "
        "read as GEDCOM.",
    )
    parser.add_argument(
        "--gedcom-path",
        default=os.environ.get("FTB_GEDCOM_PATH"),
        help="Path to a GEDCOM file (or set FTB_GEDCOM_PATH). Loaded into memory; the "
        "file itself is never modified.",
    )
    parser.add_argument(
        "--project",
        default=os.environ.get("FTB_PROJECT"),
        help="Path to the live .ftb file to edit (or set FTB_PROJECT). Write tools "
        "edit_tree and merge_records are enabled only when this is set; backups go in "
        "the Backup folder next to its Database folder.",
    )
    parser.add_argument("--host", default=os.environ.get("FTB_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("FTB_PORT", "8000")))
    parser.add_argument("--path", default="/mcp", help="HTTP path for the MCP endpoint.")
    parser.add_argument(
        "--transport",
        choices=("streamable-http", "stdio", "sse"),
        default="streamable-http",
        help="Transport to serve. Defaults to streamable HTTP.",
    )
    parser.add_argument(
        "--language",
        default=os.environ.get("FTB_LANGUAGE"),
        help="Preferred text language, e.g. cs or en. Defaults to the project language.",
    )
    parser.add_argument("--log-level", default="INFO")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=args.log_level.upper(),
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
        force=True,
    )

    if args.db_path and args.gedcom_path:
        print("error: pass either --db-path or --gedcom-path, not both", file=sys.stderr)
        return 2

    source = args.gedcom_path or args.db_path
    if not source:
        print(
            "error: one of --db-path or --gedcom-path is required "
            "(or set FTB_DB_PATH / FTB_GEDCOM_PATH)",
            file=sys.stderr,
        )
        return 2

    try:
        state.open(source, args.language, gedcom=True if args.gedcom_path else None)
    except FtbDatabaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    state.project = Path(args.project).expanduser().resolve() if args.project else None

    db = state.database()
    index = state.index(state.default_lang)
    log.info(
        "Loaded %s: %d people, %d families, language %s",
        db.path.name,
        len(index.people),
        db.count("family_main_data"),
        queries.language_code(state.default_lang),
    )

    if args.transport == "stdio":
        mcp.run(transport="stdio")
    elif args.transport == "sse":
        mcp.run(transport="sse", host=args.host, port=args.port)
    else:
        log.info("Serving MCP on http://%s:%d%s", args.host, args.port, args.path)
        mcp.run(
            transport="streamable-http",
            host=args.host,
            port=args.port,
            streamable_http_path=args.path,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
