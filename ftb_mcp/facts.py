"""Search and retrieve individual and family facts."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .db import FtbDatabase
from .graph import TreeIndex, fold
from .queries import (
    LANG_RANK,
    PLACES_CTE,
    _fact_row,
    citations_for,
    notes_for,
    token_owner_cte,
)
from .schema import (
    CHILD_ROLES,
    ITEM_TYPE_FAMILY_FACT,
    ITEM_TYPE_INDIVIDUAL_FACT,
)


def _fact_sql(db: FtbDatabase, kind: str) -> str:
    if kind == "individual":
        table, id_col, owner_table, owner_col, extra = (
            "individual_fact_main_data",
            "individual_fact_id",
            "individual_main_data",
            "individual_id",
            "f.age AS age, f.individual_id AS owner_id, l.cause_of_death AS cause_of_death,",
        )
        lang_table, lang_id_col = "individual_fact_lang_data", "individual_fact_id"
    else:
        table, id_col, owner_table, owner_col, extra = (
            "family_fact_main_data",
            "family_fact_id",
            "family_main_data",
            "family_id",
            "f.spouse_age AS age, f.family_id AS owner_id, NULL AS cause_of_death,",
        )
        lang_table, lang_id_col = "family_fact_lang_data", "family_fact_id"
    return f"""
        WITH {PLACES_CTE}, {token_owner_cte(db)}, lang AS (
            SELECT {lang_id_col}, header, {"cause_of_death, " if kind == "individual" else ""}
                   data_language,
                   ROW_NUMBER() OVER (PARTITION BY {lang_id_col}
                     ORDER BY {LANG_RANK.format(col="data_language")}) AS rn
            FROM {lang_table}
        ), media AS (
            SELECT o.owner_id AS fact_id, group_concat(c.media_item_id) AS media_ids
            FROM media_item_to_item_connection c
            JOIN token_owner o ON o.token_on_item_id = c.external_token_on_item_id
            WHERE c.delete_flag = 0 AND o.item_type = :item_type
            GROUP BY o.owner_id
        )
        SELECT f.{id_col} AS fact_id, f.token, f.fact_type, {extra}
               f.date, f.sorted_date, f.lower_bound_search_date, f.upper_bound_search_date,
               f.is_current, p.place, l.header, l.data_language AS text_language,
               m.media_ids
        FROM {table} f
        JOIN {owner_table} owner ON owner.{owner_col} = f.{owner_col} AND owner.delete_flag = 0
        LEFT JOIN places p ON p.place_id = f.place_id AND p.rn = 1
        LEFT JOIN lang l ON l.{lang_id_col} = f.{id_col} AND l.rn = 1
        LEFT JOIN media m ON m.fact_id = f.{id_col}
        WHERE f.delete_flag = 0
    """


def _owner(index: TreeIndex, kind: str, owner_id: int, *, children: bool = False) -> dict[str, Any]:
    if kind == "individual":
        person = index.people.get(owner_id)
        return {"person_id": owner_id, "name": person.full_name if person else "(unnamed)"}

    spouse_ids = index.family_spouses.get(owner_id, [])
    result: dict[str, Any] = {
        "family_id": owner_id,
        "spouses": [
            {"person_id": pid, "name": index.people[pid].full_name}
            for pid in spouse_ids
            if pid in index.people
        ],
    }
    if children:
        result["children"] = [
            {"person_id": pid, "name": index.people[pid].full_name}
            for pid, role in index.family_children.get(owner_id, [])
            if role in CHILD_ROLES and pid in index.people
        ]
    return result


def _shape(
    row: Any, index: TreeIndex, lang: int, kind: str, *, children: bool = False
) -> dict[str, Any]:
    result = _fact_row(row, lang)
    result["kind"] = kind
    result["owner"] = _owner(index, kind, row["owner_id"], children=children)
    result["media_item_ids"] = [
        int(value) for value in (row["media_ids"] or "").split(",") if value
    ]
    return result


def _query_kind(
    db: FtbDatabase,
    index: TreeIndex,
    lang: int,
    kind: str,
    *,
    text: str | None,
    place: str | None,
    tags: list[str] | None,
    year_from: int | None,
    year_to: int | None,
    has_media: bool | None,
) -> list[dict[str, Any]]:
    item_type = ITEM_TYPE_INDIVIDUAL_FACT if kind == "individual" else ITEM_TYPE_FAMILY_FACT
    rows = db.query(_fact_sql(db, kind), {"lang": lang, "item_type": item_type})
    text_needle, place_needle = fold(text), fold(place)
    wanted_tags = {tag.upper() for tag in tags} if tags else None
    matches: list[dict[str, Any]] = []
    for row in rows:
        detail = _fact_row(row, lang)
        date = detail["date"]
        lower = date["year_from"] if date else None
        upper = date["year_to"] if date else None
        if wanted_tags and (row["token"] or "").upper() not in wanted_tags:
            continue
        if text_needle and text_needle not in fold(detail["detail"]):
            continue
        if place_needle and place_needle not in fold(detail["place"]):
            continue
        if (year_from is not None or year_to is not None) and lower is None and upper is None:
            continue
        if year_from is not None and upper is not None and upper < year_from:
            continue
        if year_to is not None and lower is not None and lower > year_to:
            continue
        media_ids = [value for value in (row["media_ids"] or "").split(",") if value]
        if has_media is not None and bool(media_ids) != has_media:
            continue
        matches.append(_shape(row, index, lang, kind))
    return matches


def search_facts(
    db: FtbDatabase,
    index: TreeIndex,
    lang: int,
    *,
    text: str | None = None,
    place: str | None = None,
    tags: list[str] | None = None,
    kind: str | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    has_media: bool | None = None,
    limit: int = 25,
    offset: int = 0,
) -> dict[str, Any]:
    """Search live individual and family facts and return a chronological page."""
    if kind not in (None, "individual", "family"):
        raise ValueError("kind must be 'individual', 'family', or None")
    results = [
        fact
        for selected in ((kind,) if kind else ("individual", "family"))
        for fact in _query_kind(
            db,
            index,
            lang,
            selected,
            text=text,
            place=place,
            tags=tags,
            year_from=year_from,
            year_to=year_to,
            has_media=has_media,
        )
    ]
    results.sort(
        key=lambda fact: (
            fact["date"] is None or fact["date"]["sort_key"] is None,
            fact["date"]["sort_key"] if fact["date"] and fact["date"]["sort_key"] else 0,
            fact["fact_id"],
        )
    )
    total = len(results)
    page = results[offset : offset + limit]
    return {
        "total_count": total,
        "offset": offset,
        "returned": len(page),
        "has_more": offset + len(page) < total,
        "results": page,
    }


def get_fact(
    db: FtbDatabase, index: TreeIndex, lang: int, fact_id: int, kind: str = "individual"
) -> dict[str, Any]:
    """Return one live fact with its owner and attached evidence."""
    if kind not in ("individual", "family"):
        raise ValueError("kind must be 'individual' or 'family'")
    item_type = ITEM_TYPE_INDIVIDUAL_FACT if kind == "individual" else ITEM_TYPE_FAMILY_FACT
    id_column = "individual_fact_id" if kind == "individual" else "family_fact_id"
    row = db.query_one(
        _fact_sql(db, kind) + f" AND f.{id_column} = :fact_id",
        {"lang": lang, "item_type": item_type, "fact_id": fact_id},
    )
    if row is None:
        raise ValueError(f"No live {kind} fact with id {fact_id}")
    result = _shape(row, index, lang, kind, children=(kind == "family"))
    result["notes"] = notes_for(db, [fact_id], item_type, lang).get(fact_id, [])
    result["citations"] = citations_for(db, [fact_id], item_type, lang).get(fact_id, [])
    return result


def recent_changes(
    db: FtbDatabase,
    index: TreeIndex,
    *,
    since: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """List live people updated since a local ISO date or datetime."""
    now = datetime.now().astimezone()
    if since is None:
        threshold = now - timedelta(days=7)
    else:
        try:
            threshold = datetime.fromisoformat(since)
        except (TypeError, ValueError) as exc:
            raise ValueError("since must be an ISO date or datetime") from exc
        threshold = threshold.astimezone()
    normalized_since = threshold.isoformat(timespec="minutes")
    if not db.has_column("individual_main_data", "last_update"):
        return {
            "since": normalized_since,
            "total_count": 0,
            "offset": offset,
            "returned": 0,
            "has_more": False,
            "results": [],
            "note": "this file records no change times (GEDCOM)",
        }
    has_create_timestamp = db.has_column("individual_main_data", "create_timestamp")
    select_columns = (
        "individual_id, last_update, create_timestamp"
        if has_create_timestamp
        else "individual_id, last_update"
    )
    rows = db.query(
        f"SELECT {select_columns} FROM individual_main_data "
        "WHERE delete_flag = 0 AND last_update > 0 AND last_update >= :since "
        "ORDER BY last_update DESC, individual_id",
        {"since": int(threshold.timestamp())},
    )
    people = []
    for row in rows:
        person = index.people.get(row["individual_id"])
        if person is None:
            continue
        changed = datetime.fromtimestamp(row["last_update"]).astimezone()
        created = (
            datetime.fromtimestamp(row["create_timestamp"] / 1000).astimezone()
            if has_create_timestamp and row["create_timestamp"]
            else None
        )
        people.append(
            {
                **person.summary(),
                "changed_at": changed.isoformat(timespec="seconds"),
                "created_at": created.isoformat(timespec="seconds") if created else None,
            }
        )
    total = len(people)
    page = people[offset : offset + limit]
    return {
        "since": normalized_since,
        "total_count": total,
        "offset": offset,
        "returned": len(page),
        "has_more": offset + len(page) < total,
        "results": page,
    }
