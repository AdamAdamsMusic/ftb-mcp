"""SQL against the FTB schema. The only module that knows table and column names.

Three conventions run through every query here:

* ``delete_flag = 0`` -- FTB soft-deletes. Soft-deleted family connections would
  otherwise show up as phantom relatives.
* Soft deletion is two levels deep, so an aggregate over facts also joins back to the
  owning individual or family and checks *its* flag. Deleting a person leaves their
  facts with ``delete_flag = 0`` of their own, so filtering the fact table alone counts
  events belonging to people who are no longer in the tree. See LIVE_INDIVIDUAL_JOIN.
* Language ranking -- text lives in ``*_lang_data`` tables keyed by ``data_language``.
  Rows are ranked by the caller's preferred language, then Czech, then English, then
  anything, and the winner is taken with ROW_NUMBER(). Every text result reports the
  language it actually came from so callers can tell when a fallback happened.
"""

from __future__ import annotations

from typing import Any

from .db import FtbDatabase
from .decode import (
    OPEN_UPPER_BOUND,
    UNKNOWN_DATE,
    clean_text,
    norm_date,
    pb_text,
    year_of,
)
from .schema import (
    CHILD_ROLES,
    FACT_LABELS,
    FAMILY_STATUS,
    FIELD_QUALIFIER_TYPES,
    GENDER,
    ITEM_TYPE_FAMILY,
    ITEM_TYPE_FAMILY_FACT,
    ITEM_TYPE_INDIVIDUAL,
    ITEM_TYPE_INDIVIDUAL_FACT,
    LANGUAGE_CODES,
    LANGUAGE_NAMES,
    LIVING_STATUS,
    PROTOBUF_HEADER_TOKENS,
    ROLE_TYPE,
    SPOUSE_ROLES,
    fact_label,
    label_for,
)

# Ranks a *_lang_data row: caller's language first, then Czech, then English.
LANG_RANK = "CASE {col} WHEN :lang THEN 0 WHEN 20 THEN 1 WHEN 0 THEN 2 ELSE 3 END"

# Best-language place name per place_id. Some place_ids carry a row in the preferred
# language whose text is blank while another language has the real name, so non-empty
# text outranks language preference.
PLACES_CTE = f"""
places AS (
    SELECT place_id, place, data_language,
           ROW_NUMBER() OVER (
               PARTITION BY place_id
               ORDER BY CASE WHEN TRIM(COALESCE(place, '')) = '' THEN 1 ELSE 0 END,
                        {LANG_RANK.format(col="data_language")}
           ) AS rn
    FROM places_lang_data
)
"""

# Soft deletion is two levels deep. FTB deletes a person by flagging their
# individual_main_data row and leaves the facts hanging off them with delete_flag = 0 of
# their own, so `WHERE delete_flag = 0` on the fact table alone still counts the events
# of people the author removed. Every aggregate over facts joins back to the owner with
# one of these, which expect the fact table to be aliased `f`.
#
# kafkova.ftb has 360 soft-deleted individuals holding 866 facts between them. Counting
# those inflated the completeness metric past 100% of the tree, and pinned the reported
# earliest event year on a person who is no longer in it.
LIVE_INDIVIDUAL_JOIN = (
    "JOIN individual_main_data owner "
    "ON owner.individual_id = f.individual_id AND owner.delete_flag = 0"
)
LIVE_FAMILY_JOIN = (
    "JOIN family_main_data owner ON owner.family_id = f.family_id AND owner.delete_flag = 0"
)

# Token ownership. Citations, notes and media hang off a token_on_item row, and a
# token's own entity_id can be a stale temporary negative id while the entity's main row
# points at the token through token_on_item_id. The owning entity is therefore the main
# row that references the token, falling back to token_on_item.entity_id only for tokens
# no main row references (GEDCOM imports keep no token_on_item_id columns at all).
ITEM_TYPE_INDIVIDUAL_DATA_SET = 5
TOKEN_OWNER_TABLES = (
    (ITEM_TYPE_INDIVIDUAL, "individual_main_data", "individual_id"),
    (ITEM_TYPE_FAMILY, "family_main_data", "family_id"),
    (ITEM_TYPE_INDIVIDUAL_FACT, "individual_fact_main_data", "individual_fact_id"),
    (ITEM_TYPE_FAMILY_FACT, "family_fact_main_data", "family_fact_id"),
    (
        ITEM_TYPE_INDIVIDUAL_DATA_SET,
        "individual_data_set",
        "individual_data_set_id",
    ),
)


def token_owner_cte(db: FtbDatabase) -> str:
    """SQL CTEs mapping every token_on_item_id to its item_type and owning entity id.

    Emits ``token_owner_main`` (main-row mappings for tables that have a
    token_on_item_id column) and ``token_owner`` (those mappings plus the
    token_on_item.entity_id fallback for tokens no main row of that type references).
    Query text is rebuilt per call from the file's schema so GEDCOM-backed databases,
    whose main tables lack token_on_item_id, fall back to entity_id.
    """
    mappings = [
        f"SELECT token_on_item_id, {item_type} AS item_type, {id_column} AS owner_id "
        f"FROM {table} WHERE token_on_item_id IS NOT NULL"
        for item_type, table, id_column in TOKEN_OWNER_TABLES
        if db.has_column(table, "token_on_item_id")
    ]
    main_sql = (
        " UNION ALL ".join(mappings)
        if mappings
        else "SELECT NULL AS token_on_item_id, NULL AS item_type, NULL AS owner_id WHERE 0"
    )
    return (
        "token_owner_main(token_on_item_id, item_type, owner_id) AS (\n"
        f"    {main_sql}\n"
        "),\n"
        "token_owner(token_on_item_id, item_type, owner_id) AS (\n"
        "    SELECT token_on_item_id, item_type, owner_id FROM token_owner_main\n"
        "    UNION ALL\n"
        "    SELECT t.token_on_item_id, t.item_type, t.entity_id\n"
        "    FROM token_on_item t\n"
        "    WHERE NOT EXISTS (\n"
        "        SELECT 1 FROM token_owner_main m\n"
        "        WHERE m.token_on_item_id = t.token_on_item_id AND m.item_type = t.item_type\n"
        "    )\n"
        ")"
    )


# Earliest birth-ish and death-ish dates per individual, ignoring unknown sentinels.
VITALS_CTE = f"""
vitals AS (
    SELECT f.individual_id,
           MIN(CASE WHEN f.token IN ('BIRT','CHR','BAPM') AND f.sorted_date <> 999999999
                    THEN f.sorted_date END) AS birth_sd,
           MIN(CASE WHEN f.token IN ('DEAT','BURI') AND f.sorted_date <> 999999999
                    THEN f.sorted_date END) AS death_sd
    FROM individual_fact_main_data f
    {LIVE_INDIVIDUAL_JOIN}
    WHERE f.delete_flag = 0
    GROUP BY f.individual_id
)
"""


def language_code(value: int | None) -> str | None:
    """Map an FTB language number to an ISO-ish code."""
    if value is None:
        return None
    return LANGUAGE_CODES.get(value, f"lang{value}")


def resolve_language(db: FtbDatabase, requested: str | int | None) -> int:
    """Turn a caller's language hint into an FTB language number.

    Accepts a code ("cs"), a name ("Czech") or a raw number. Unrecognised values fall
    back to the project's own primary language rather than failing the call.
    """
    if isinstance(requested, int):
        return requested
    if isinstance(requested, str) and requested.strip():
        wanted = requested.strip().lower()
        for number, code in LANGUAGE_CODES.items():
            if wanted in (code, LANGUAGE_NAMES.get(number, "").lower()):
                return number
        if wanted.isdigit():
            return int(wanted)

    declared = db.project_languages()
    return declared[-1] if declared else 20


# ------------------------------------------------------------------------- tree level


def tree_info(db: FtbDatabase) -> dict[str, Any]:
    """Project metadata and entity counts."""
    header = {
        row["name"]: row["value"]
        for row in db.query("SELECT name, value FROM project_parameters WHERE category = 'Header'")
    }
    languages = db.project_languages()

    # Both "no date" sentinels have to be discarded before MIN/MAX, or the span lands on
    # one of them: an AFT date's upper bound of 99999999 is larger than any real date and
    # would otherwise win every MAX. The `> 0` guard drops the negative open lower bound.
    span = db.query_one(
        f"""
        SELECT MIN(NULLIF(f.lower_bound_search_date, {UNKNOWN_DATE})) AS earliest,
               MAX(NULLIF(NULLIF(f.upper_bound_search_date, {UNKNOWN_DATE}),
                          {OPEN_UPPER_BOUND})) AS latest
        FROM individual_fact_main_data f
        {LIVE_INDIVIDUAL_JOIN}
        WHERE f.delete_flag = 0 AND f.lower_bound_search_date > 0
        """
    )

    return {
        "tree_name": (header.get("File") or "").strip() or db.path.stem,
        "file": db.path.name,
        "source_application": header.get("ProductName") or header.get("Source"),
        "application_version": header.get("Version"),
        "gedcom_version": header.get("GedcomVersion"),
        "gedcom_format": header.get("GedcomFormat"),
        "character_set": header.get("CharacterSet"),
        "primary_language": header.get("Language"),
        "db_version": f"{db.parameter('db_major_version')}.{db.parameter('db_minor_version')}",
        "languages": [
            {"code": language_code(number), "name": LANGUAGE_NAMES.get(number), "ftb_code": number}
            for number in languages
        ],
        "counts": {
            "individuals": db.count("individual_main_data"),
            "families": db.count("family_main_data"),
            # Facts of a deleted person are not part of the tree any more than the
            # person is, so they are excluded here as everywhere else.
            "individual_facts": db.scalar(
                f"SELECT COUNT(*) FROM individual_fact_main_data f "
                f"{LIVE_INDIVIDUAL_JOIN} WHERE f.delete_flag = 0"
            ),
            "family_facts": db.scalar(
                f"SELECT COUNT(*) FROM family_fact_main_data f "
                f"{LIVE_FAMILY_JOIN} WHERE f.delete_flag = 0"
            ),
            "places": db.scalar("SELECT COUNT(*) FROM places_main_data"),
            "notes": db.count("note_main_data"),
            "sources": db.count("source_main_data"),
            "citations": db.count("citation_main_data"),
            "media_items": db.count("media_item_main_data"),
        },
        "earliest_event_year": year_of(span["earliest"]) if span else None,
        "latest_event_year": year_of(span["latest"]) if span else None,
    }


# ----------------------------------------------------------------------------- facts


def _fact_row(row: Any, lang: int) -> dict[str, Any]:
    """Shape one fact row, decoding its date, header and place.

    Serves both individual and family facts, whose result sets differ slightly, so
    optional columns are probed against the row's own column list. Note that
    ``sqlite3.Row`` has no ``__contains__``: ``"age" in row`` would search the row's
    *values*, so the column names must be listed explicitly.
    """
    columns = row.keys()
    token = row["token"]
    header_raw = row["header"] if "header" in columns else None

    # RESI facts hide their address in a protobuf message; everything else is plain.
    header = pb_text(header_raw) if token in PROTOBUF_HEADER_TOKENS else clean_text(header_raw)

    fact: dict[str, Any] = {
        "fact_id": row["fact_id"],
        "type": fact_label(token, row["fact_type"]),
        "gedcom_tag": token,
        "date": norm_date(
            row["date"],
            row["sorted_date"],
            row["lower_bound_search_date"],
            row["upper_bound_search_date"],
        ),
        "place": row["place"] or None,
        "detail": header or None,
        "is_current": bool(row["is_current"]),
    }
    # ADDR/EMAIL name the kind of detail carried, not the event; keep them alongside
    # the event label rather than letting them replace it.
    if row["fact_type"] in FIELD_QUALIFIER_TYPES:
        fact["detail_kind"] = row["fact_type"].lower()
    if "age" in columns and row["age"]:
        fact["age"] = row["age"]
    if "cause_of_death" in columns and row["cause_of_death"]:
        fact["cause_of_death"] = clean_text(row["cause_of_death"])
    if row["text_language"] is not None and row["text_language"] != lang:
        fact["text_language"] = language_code(row["text_language"])
    return fact


_PERSON_FACTS_SQL = f"""
WITH {PLACES_CTE},
lang AS (
    SELECT individual_fact_id, header, cause_of_death, data_language,
           ROW_NUMBER() OVER (
               PARTITION BY individual_fact_id
               ORDER BY {LANG_RANK.format(col="data_language")}
           ) AS rn
    FROM individual_fact_lang_data
)
SELECT f.individual_fact_id AS fact_id, f.individual_id, f.token, f.fact_type, f.age,
       f.date, f.sorted_date, f.lower_bound_search_date, f.upper_bound_search_date,
       f.is_current, p.place AS place,
       l.header, l.cause_of_death, l.data_language AS text_language
FROM individual_fact_main_data f
LEFT JOIN places p ON p.place_id = f.place_id AND p.rn = 1
LEFT JOIN lang l ON l.individual_fact_id = f.individual_fact_id AND l.rn = 1
WHERE f.delete_flag = 0 AND f.individual_id IN ({{ids}})
ORDER BY f.individual_id,
         CASE WHEN f.sorted_date = 999999999 THEN 1 ELSE 0 END, f.sorted_date
"""


def person_facts(
    db: FtbDatabase, person_ids: list[int], lang: int, tags: list[str] | None = None
) -> dict[int, list[dict[str, Any]]]:
    """Facts for one or more people, grouped by person id and sorted chronologically."""
    if not person_ids:
        return {}

    sql = _PERSON_FACTS_SQL.format(ids=", ".join(f":id{i}" for i in range(len(person_ids))))
    params: dict[str, Any] = {"lang": lang}
    params.update({f"id{i}": pid for i, pid in enumerate(person_ids)})

    wanted = {tag.upper() for tag in tags} if tags else None
    grouped: dict[int, list[dict[str, Any]]] = {pid: [] for pid in person_ids}
    for row in db.query(sql, params):
        if wanted and (row["token"] or "").upper() not in wanted:
            continue
        grouped[row["individual_id"]].append(_fact_row(row, lang))
    return grouped


_FAMILY_FACTS_SQL = f"""
WITH {PLACES_CTE},
lang AS (
    SELECT family_fact_id, header, data_language,
           ROW_NUMBER() OVER (
               PARTITION BY family_fact_id ORDER BY {LANG_RANK.format(col="data_language")}
           ) AS rn
    FROM family_fact_lang_data
)
SELECT f.family_fact_id AS fact_id, f.family_id, f.token, f.fact_type, f.spouse_age AS age,
       f.date, f.sorted_date, f.lower_bound_search_date, f.upper_bound_search_date,
       f.is_current, p.place AS place, l.header, l.data_language AS text_language
FROM family_fact_main_data f
LEFT JOIN places p ON p.place_id = f.place_id AND p.rn = 1
LEFT JOIN lang l ON l.family_fact_id = f.family_fact_id AND l.rn = 1
WHERE f.delete_flag = 0 AND f.family_id IN ({{ids}})
ORDER BY f.family_id,
         CASE WHEN f.sorted_date = 999999999 THEN 1 ELSE 0 END, f.sorted_date
"""


def family_facts(
    db: FtbDatabase, family_ids: list[int], lang: int
) -> dict[int, list[dict[str, Any]]]:
    """Marriage, divorce and other family-level facts, grouped by family id."""
    if not family_ids:
        return {}
    sql = _FAMILY_FACTS_SQL.format(ids=", ".join(f":id{i}" for i in range(len(family_ids))))
    params: dict[str, Any] = {"lang": lang}
    params.update({f"id{i}": fid for i, fid in enumerate(family_ids)})

    grouped: dict[int, list[dict[str, Any]]] = {fid: [] for fid in family_ids}
    for row in db.query(sql, params):
        grouped[row["family_id"]].append(_fact_row(row, lang))
    return grouped


# --------------------------------------------------------------------------- families


def families_of(db: FtbDatabase, person_id: int) -> dict[str, list[int]]:
    """Split a person's families into those they parent in and those they were born into."""
    rows = db.query(
        """
        SELECT family_id, individual_role_type
        FROM family_individual_connection
        WHERE delete_flag = 0 AND individual_id = :pid
        """,
        {"pid": person_id},
    )
    return {
        "as_spouse": [r["family_id"] for r in rows if r["individual_role_type"] in SPOUSE_ROLES],
        "as_child": [r["family_id"] for r in rows if r["individual_role_type"] in CHILD_ROLES],
    }


def family_members(db: FtbDatabase, family_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """Members of each family with their role, children ordered as the user arranged them."""
    if not family_ids:
        return {}
    sql = f"""
        SELECT family_id, individual_id, individual_role_type, child_order_in_family
        FROM family_individual_connection
        WHERE delete_flag = 0
          AND family_id IN ({", ".join(f":id{i}" for i in range(len(family_ids)))})
        ORDER BY family_id,
                 CASE WHEN individual_role_type IN (2, 3) THEN 0 ELSE 1 END,
                 CASE WHEN child_order_in_family < 0 THEN 1 ELSE 0 END,
                 child_order_in_family
    """
    params = {f"id{i}": fid for i, fid in enumerate(family_ids)}

    grouped: dict[int, list[dict[str, Any]]] = {fid: [] for fid in family_ids}
    for row in db.query(sql, params):
        grouped[row["family_id"]].append(
            {
                "person_id": row["individual_id"],
                "role": label_for(ROLE_TYPE, row["individual_role_type"]),
                "role_code": row["individual_role_type"],
            }
        )
    return grouped


def family_records(db: FtbDatabase, family_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Core family rows keyed by family id."""
    if not family_ids:
        return {}
    sql = f"""
        SELECT family_id, status, guid FROM family_main_data
        WHERE delete_flag = 0
          AND family_id IN ({", ".join(f":id{i}" for i in range(len(family_ids)))})
    """
    params = {f"id{i}": fid for i, fid in enumerate(family_ids)}
    return {
        row["family_id"]: {
            "family_id": row["family_id"],
            "status": label_for(FAMILY_STATUS, row["status"]),
            "status_code": row["status"],
        }
        for row in db.query(sql, params)
    }


# ------------------------------------------------------------------- notes, citations


def _token_filter(item_type: int, entity_ids: list[int]) -> tuple[str, dict[str, Any]]:
    """Build a join condition selecting resolved token owners for given entities."""
    names = ", ".join(f":e{i}" for i in range(len(entity_ids)))
    params: dict[str, Any] = {"itype": item_type}
    params.update({f"e{i}": eid for i, eid in enumerate(entity_ids)})
    return f"o.item_type = :itype AND o.owner_id IN ({names})", params


def notes_for(
    db: FtbDatabase, entity_ids: list[int], item_type: int, lang: int
) -> dict[int, list[dict[str, Any]]]:
    """Notes attached to individuals or facts, grouped by the entity they belong to."""
    if not entity_ids:
        return {}
    condition, params = _token_filter(item_type, entity_ids)
    params["lang"] = lang

    sql = f"""
    WITH {token_owner_cte(db)},
    lang AS (
        SELECT note_id, note_text, data_language,
               ROW_NUMBER() OVER (
                   PARTITION BY note_id ORDER BY {LANG_RANK.format(col="data_language")}
               ) AS rn
        FROM note_lang_data
    )
    SELECT o.owner_id AS entity_id, n.note_id, n.special_note_key,
           l.note_text, l.data_language AS text_language
    FROM note_main_data n
    JOIN note_to_item_connection c
      ON c.note_id = n.note_id AND c.delete_flag = 0
    JOIN token_owner o ON o.token_on_item_id = c.external_token_on_item_id
    LEFT JOIN lang l ON l.note_id = n.note_id AND l.rn = 1
    WHERE n.delete_flag = 0 AND {condition}
    ORDER BY o.owner_id, n.note_id
    """

    grouped: dict[int, list[dict[str, Any]]] = {eid: [] for eid in entity_ids}
    for row in db.query(sql, params):
        text = clean_text(row["note_text"])
        if not text:
            continue
        grouped[row["entity_id"]].append(
            {
                "note_id": row["note_id"],
                "text": text,
                "gedcom_key": row["special_note_key"] or None,
                "language": language_code(row["text_language"]),
            }
        )
    return grouped


def citations_for(
    db: FtbDatabase, entity_ids: list[int], item_type: int, lang: int, limit: int = 200
) -> dict[int, list[dict[str, Any]]]:
    """Source citations attached to the given entities, grouped by entity id."""
    if not entity_ids:
        return {}
    condition, params = _token_filter(item_type, entity_ids)
    params.update({"lang": lang, "limit": limit})

    sql = f"""
    WITH {token_owner_cte(db)},
    cl AS (
        SELECT citation_id, description, data_language,
               ROW_NUMBER() OVER (
                   PARTITION BY citation_id ORDER BY {LANG_RANK.format(col="data_language")}
               ) AS rn
        FROM citation_lang_data
    ),
    sl AS (
        SELECT source_id, title, author, publisher, type, data_language,
               ROW_NUMBER() OVER (
                   PARTITION BY source_id ORDER BY {LANG_RANK.format(col="data_language")}
               ) AS rn
        FROM source_lang_data
    )
    SELECT o.owner_id AS entity_id, c.citation_id, c.source_id, c.page, c.confidence,
           c.event_type, c.event_role, cl.description,
           sl.title AS source_title, sl.author AS source_author,
           sl.publisher AS source_publisher, sl.type AS source_type
    FROM citation_main_data c
    JOIN token_owner o ON o.token_on_item_id = c.external_token_on_item_id
    LEFT JOIN cl ON cl.citation_id = c.citation_id AND cl.rn = 1
    LEFT JOIN sl ON sl.source_id = c.source_id AND sl.rn = 1
    WHERE c.delete_flag = 0 AND {condition}
    ORDER BY o.owner_id, c.citation_id
    LIMIT :limit
    """

    grouped: dict[int, list[dict[str, Any]]] = {eid: [] for eid in entity_ids}
    for row in db.query(sql, params):
        page = row["page"] or ""
        grouped[row["entity_id"]].append(
            {
                "citation_id": row["citation_id"],
                "source_id": row["source_id"],
                "source_title": row["source_title"],
                "source_author": row["source_author"] or None,
                "source_publisher": row["source_publisher"] or None,
                "source_type": row["source_type"] or None,
                # FTB overloads `page` with a record URL for online collections.
                "url": page if page.startswith("http") else None,
                "page": None if page.startswith("http") else (page or None),
                "confidence": row["confidence"] if row["confidence"] >= 0 else None,
                "event_type": row["event_type"] or None,
                "text": clean_text(row["description"]),
            }
        )
    return grouped


FACT_CITATION_FIELDS = ("citation_id", "source_id", "source_title", "page", "confidence", "text")


def fact_citations_for(
    db: FtbDatabase, fact_ids: list[int], item_type: int, lang: int
) -> dict[int, list[dict[str, Any]]]:
    """Brief citations attached to facts, grouped by fact id ([] when uncited)."""
    found = citations_for(db, fact_ids, item_type, lang)
    return {
        fact_id: [
            {field: citation[field] for field in FACT_CITATION_FIELDS}
            for citation in found.get(fact_id, [])
        ]
        for fact_id in fact_ids
    }


def individual_fact_tags(db: FtbDatabase, person_id: int) -> dict[int, str]:
    """Map a person's live individual fact ids to their GEDCOM tags."""
    rows = db.query(
        "SELECT individual_fact_id, token FROM individual_fact_main_data "
        "WHERE individual_id = :pid AND delete_flag = 0 ORDER BY individual_fact_id",
        {"pid": person_id},
    )
    return {row["individual_fact_id"]: row["token"] for row in rows}


def family_fact_tags(db: FtbDatabase, family_ids: list[int]) -> dict[int, tuple[int, str]]:
    """Map live family fact ids to (family_id, GEDCOM tag) for the given live families."""
    if not family_ids:
        return {}
    names = ", ".join(f":id{i}" for i in range(len(family_ids)))
    params = {f"id{i}": fid for i, fid in enumerate(family_ids)}
    sql = f"""
        SELECT ff.family_fact_id, ff.family_id, ff.token
        FROM family_fact_main_data ff
        JOIN family_main_data f ON f.family_id = ff.family_id AND f.delete_flag = 0
        WHERE ff.delete_flag = 0 AND ff.family_id IN ({names})
        ORDER BY ff.family_id, ff.family_fact_id
    """
    return {
        row["family_fact_id"]: (row["family_id"], row["token"]) for row in db.query(sql, params)
    }


def person_citations(
    db: FtbDatabase, person_id: int, lang: int, limit: int = 200
) -> list[dict[str, Any]]:
    """Citations on a person, their individual facts and their spouses' family facts."""
    results: list[dict[str, Any]] = []

    for citation in citations_for(db, [person_id], ITEM_TYPE_INDIVIDUAL, lang, limit).get(
        person_id, []
    ):
        results.append({**citation, "attached_to": "person"})

    fact_tags = individual_fact_tags(db, person_id)
    fact_found = citations_for(db, list(fact_tags), ITEM_TYPE_INDIVIDUAL_FACT, lang, limit)
    for fact_id, tag in fact_tags.items():
        for citation in fact_found.get(fact_id, []):
            results.append(
                {
                    **citation,
                    "attached_to": "individual_fact",
                    "fact_id": fact_id,
                    "fact_tag": tag,
                }
            )

    spouse_families = families_of(db, person_id)["as_spouse"]
    family_facts = family_fact_tags(db, spouse_families)
    family_found = citations_for(db, list(family_facts), ITEM_TYPE_FAMILY_FACT, lang, limit)
    for fact_id, (family_id, tag) in family_facts.items():
        for citation in family_found.get(fact_id, []):
            results.append(
                {
                    **citation,
                    "attached_to": "family_fact",
                    "fact_id": fact_id,
                    "fact_tag": tag,
                    "family_id": family_id,
                }
            )
    return results[:limit]


def search_sources(
    db: FtbDatabase, lang: int, source_id: int | None, query: str | None, limit: int
) -> list[dict[str, Any]]:
    """Sources, optionally filtered by id or free-text match on title/author/text."""
    params: dict[str, Any] = {"lang": lang, "limit": limit}
    where = ["s.delete_flag = 0"]
    if source_id is not None:
        where.append("s.source_id = :sid")
        params["sid"] = source_id
    if query:
        where.append(
            "(sl.title LIKE :q OR sl.author LIKE :q OR sl.publisher LIKE :q OR sl.text LIKE :q)"
        )
        params["q"] = f"%{query}%"

    sql = f"""
    WITH sl AS (
        SELECT source_id, title, abbreviation, author, publisher, agency, text, type, media,
               data_language,
               ROW_NUMBER() OVER (
                   PARTITION BY source_id ORDER BY {LANG_RANK.format(col="data_language")}
               ) AS rn
        FROM source_lang_data
    )
    SELECT s.source_id, sl.title, sl.abbreviation, sl.author, sl.publisher, sl.agency,
           sl.text, sl.type, sl.media, sl.data_language AS text_language,
           (SELECT COUNT(*) FROM citation_main_data c
             WHERE c.source_id = s.source_id AND c.delete_flag = 0) AS citation_count
    FROM source_main_data s
    LEFT JOIN sl ON sl.source_id = s.source_id AND sl.rn = 1
    WHERE {" AND ".join(where)}
    ORDER BY citation_count DESC, s.source_id
    LIMIT :limit
    """
    return [
        {
            "source_id": row["source_id"],
            "title": row["title"] or None,
            "abbreviation": row["abbreviation"] or None,
            "author": row["author"] or None,
            "publisher": row["publisher"] or None,
            "agency": row["agency"] or None,
            "type": row["type"] or None,
            "media": row["media"] or None,
            "text": clean_text(row["text"]),
            "citation_count": row["citation_count"],
            "language": language_code(row["text_language"]),
        }
        for row in db.query(sql, params)
    ]


def search_notes(
    db: FtbDatabase, lang: int, query: str, limit: int, offset: int = 0
) -> list[dict[str, Any]]:
    """Free-text search across note bodies, returning one page of matches.

    Matches the stored HTML, so a query can miss text that only appears once entities
    are resolved. Results always return cleaned text.
    """
    sql = f"""
    WITH {token_owner_cte(db)},
    lang AS (
        SELECT note_id, note_text, data_language,
               ROW_NUMBER() OVER (
                   PARTITION BY note_id ORDER BY {LANG_RANK.format(col="data_language")}
               ) AS rn
        FROM note_lang_data
    )
    SELECT n.note_id, l.note_text, l.data_language AS text_language,
           o.owner_id AS entity_id, o.item_type
    FROM note_main_data n
    JOIN lang l ON l.note_id = n.note_id AND l.rn = 1
    LEFT JOIN note_to_item_connection c
           ON c.note_id = n.note_id AND c.delete_flag = 0
    LEFT JOIN token_owner o ON o.token_on_item_id = c.external_token_on_item_id
    WHERE n.delete_flag = 0 AND l.note_text LIKE :q
    ORDER BY n.note_id
    LIMIT :limit OFFSET :offset
    """
    results = []
    for row in db.query(
        sql, {"lang": lang, "q": f"%{query}%", "limit": limit, "offset": max(0, offset)}
    ):
        results.append(
            {
                "note_id": row["note_id"],
                "text": clean_text(row["note_text"]),
                "attached_to": {
                    "type": "individual"
                    if row["item_type"] == ITEM_TYPE_INDIVIDUAL
                    else "individual_fact"
                    if row["item_type"] == ITEM_TYPE_INDIVIDUAL_FACT
                    else "family_fact"
                    if row["item_type"] == ITEM_TYPE_FAMILY_FACT
                    else None,
                    "id": row["entity_id"],
                }
                if row["entity_id"] is not None
                else None,
                "language": language_code(row["text_language"]),
            }
        )
    return results


def count_notes(db: FtbDatabase, lang: int, query: str) -> int:
    """Count note search matches, including distinct attachment rows."""
    sql = f"""
    WITH lang AS (
        SELECT note_id, note_text, data_language,
               ROW_NUMBER() OVER (
                   PARTITION BY note_id ORDER BY {LANG_RANK.format(col="data_language")}
               ) AS rn
        FROM note_lang_data
    )
    SELECT COUNT(*)
    FROM note_main_data n
    JOIN lang l ON l.note_id = n.note_id AND l.rn = 1
    LEFT JOIN note_to_item_connection c
           ON c.note_id = n.note_id AND c.delete_flag = 0
    LEFT JOIN token_on_item t ON t.token_on_item_id = c.external_token_on_item_id
    WHERE n.delete_flag = 0 AND l.note_text LIKE :q
    """
    return int(db.scalar(sql, {"lang": lang, "q": f"%{query}%"}) or 0)


# ---------------------------------------------------------------------------- places


def search_places(
    db: FtbDatabase, lang: int, query: str | None, limit: int
) -> list[dict[str, Any]]:
    """Places with event counts grouped by their trimmed, preferred-language text."""
    params: dict[str, Any] = {"lang": lang, "limit": limit}
    where = "p.rn = 1 AND TRIM(COALESCE(p.place, '')) <> ''"
    if query:
        where += " AND TRIM(p.place) LIKE :q"
        params["q"] = f"%{query}%"

    sql = f"""
    WITH {PLACES_CTE},
    place_event_counts AS (
        SELECT place_id, SUM(event_count) AS event_count
        FROM (
            SELECT f.place_id, COUNT(*) AS event_count
            FROM individual_fact_main_data f
            {LIVE_INDIVIDUAL_JOIN}
            WHERE f.place_id IS NOT NULL AND f.delete_flag = 0
            GROUP BY f.place_id
            UNION ALL
            SELECT f.place_id, COUNT(*) AS event_count
            FROM family_fact_main_data f
            {LIVE_FAMILY_JOIN}
            WHERE f.place_id IS NOT NULL AND f.delete_flag = 0
            GROUP BY f.place_id
        )
        GROUP BY place_id
    ),
    named_places AS (
        SELECT p.place_id, TRIM(p.place) AS place, p.data_language,
               CASE p.data_language WHEN :lang THEN 0 WHEN 20 THEN 1
                    WHEN 0 THEN 2 ELSE 3 END AS language_rank,
               COALESCE(c.event_count, 0) AS event_count
        FROM places p
        LEFT JOIN place_event_counts c ON c.place_id = p.place_id
        WHERE {where}
    ),
    grouped_places AS (
        SELECT place, SUM(event_count) AS event_count, COUNT(*) AS place_id_count
        FROM named_places
        GROUP BY place
    )
    SELECT g.place, g.event_count, g.place_id_count,
           (SELECT np.place_id FROM named_places np
            WHERE np.place = g.place ORDER BY np.place_id LIMIT 1) AS place_id,
           (SELECT np.data_language FROM named_places np
            WHERE np.place = g.place ORDER BY np.language_rank, np.place_id LIMIT 1)
               AS text_language,
           (SELECT GROUP_CONCAT(sorted.place_id, ',')
            FROM (
                SELECT np.place_id FROM named_places np
                WHERE np.place = g.place ORDER BY np.place_id LIMIT 20
            ) AS sorted) AS place_ids
    FROM grouped_places g
    ORDER BY g.event_count DESC, g.place
    LIMIT :limit
    """
    return [
        {
            # Retain the single-id key for existing callers; place_ids is authoritative
            # when multiple ids have the same displayed name.
            "place_id": row["place_id"],
            "place": row["place"],
            "event_count": row["event_count"],
            "place_ids": [int(place_id) for place_id in row["place_ids"].split(",")],
            "place_id_count": row["place_id_count"],
            "language": language_code(row["text_language"]),
        }
        for row in db.query(sql, params)
    ]


# ----------------------------------------------------------------------------- media


def media_for(
    db: FtbDatabase,
    lang: int,
    *,
    person_id: int | None = None,
    limit: int = 25,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Return paginated media metadata and every live entity link, never binary data."""
    has_images = db.scalar(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'media_item_auxiliary_images'"
    )
    image_cte = (
        """
        image_rows AS (
            SELECT media_item_id, width, height, extension,
                   ROW_NUMBER() OVER (
                       PARTITION BY media_item_id ORDER BY width * height DESC, width DESC
                   ) AS rn
            FROM media_item_auxiliary_images
        )
        """
        if has_images
        else ""
    )
    image_cte = f", {image_cte}" if has_images else ""
    image_join = (
        "LEFT JOIN image_rows im ON im.media_item_id = m.media_item_id AND im.rn = 1"
        if has_images
        else ""
    )
    image_fields = (
        "im.width AS image_width, im.height AS image_height, im.extension AS image_extension,"
        if has_images
        else "NULL AS image_width, NULL AS image_height, NULL AS image_extension,"
    )
    has_scanned = db.has_column("media_item_main_data", "is_scanned_document")
    scanned_field = "m.is_scanned_document" if has_scanned else "0 AS is_scanned_document"
    params: dict[str, Any] = {"lang": lang, "limit": limit, "offset": offset}
    if person_id is not None:
        params["person_id"] = person_id

    person_filter = ""
    if person_id is not None:
        person_filter = """
            AND EXISTS (
                SELECT 1 FROM links wanted
                WHERE wanted.media_item_id = m.media_item_id
                  AND (
                    wanted.person_id = :person_id
                    OR wanted.family_id IN (
                        SELECT fc.family_id
                        FROM family_individual_connection fc
                        WHERE fc.individual_id = :person_id
                          AND fc.individual_role_type IN (2, 3)
                          AND fc.delete_flag = 0
                    )
                  )
            )
        """
    sql = f"""
    WITH {PLACES_CTE},
    {token_owner_cte(db)},
    ml AS (
        SELECT media_item_id, title, description, data_language,
               ROW_NUMBER() OVER (
                   PARTITION BY media_item_id ORDER BY {LANG_RANK.format(col="data_language")}
               ) AS rn
        FROM media_item_lang_data
    ),
    links AS (
        SELECT mc.media_item_id, 'person' AS kind, NULL AS fact_id, NULL AS gedcom_tag,
               i.individual_id AS person_id, NULL AS family_id
        FROM media_item_to_item_connection mc
        JOIN token_owner o ON o.token_on_item_id = mc.external_token_on_item_id
        JOIN individual_main_data i ON i.individual_id = o.owner_id AND i.delete_flag = 0
        WHERE mc.delete_flag = 0 AND o.item_type = {ITEM_TYPE_INDIVIDUAL}
        UNION ALL
        SELECT mc.media_item_id, 'fact', f.individual_fact_id, f.token,
               i.individual_id, NULL
        FROM media_item_to_item_connection mc
        JOIN token_owner o ON o.token_on_item_id = mc.external_token_on_item_id
        JOIN individual_fact_main_data f
          ON f.individual_fact_id = o.owner_id AND f.delete_flag = 0
        JOIN individual_main_data i ON i.individual_id = f.individual_id AND i.delete_flag = 0
        WHERE mc.delete_flag = 0 AND o.item_type = {ITEM_TYPE_INDIVIDUAL_FACT}
        UNION ALL
        SELECT mc.media_item_id, 'family', NULL, NULL, NULL, f.family_id
        FROM media_item_to_item_connection mc
        JOIN token_owner o ON o.token_on_item_id = mc.external_token_on_item_id
        JOIN family_main_data f ON f.family_id = o.owner_id AND f.delete_flag = 0
        WHERE mc.delete_flag = 0 AND o.item_type = {ITEM_TYPE_FAMILY}
        UNION ALL
        SELECT mc.media_item_id, 'family_fact', ff.family_fact_id, ff.token, NULL, f.family_id
        FROM media_item_to_item_connection mc
        JOIN token_owner o ON o.token_on_item_id = mc.external_token_on_item_id
        JOIN family_fact_main_data ff
          ON ff.family_fact_id = o.owner_id AND ff.delete_flag = 0
        JOIN family_main_data f ON f.family_id = ff.family_id AND f.delete_flag = 0
        WHERE mc.delete_flag = 0 AND o.item_type = {ITEM_TYPE_FAMILY_FACT}
    )
    {image_cte},
    page AS (
        SELECT m.media_item_id
        FROM media_item_main_data m
        WHERE m.delete_flag = 0
        {person_filter}
        ORDER BY m.media_item_id
        LIMIT :limit OFFSET :offset
    )
    SELECT m.media_item_id, m.date, m.sorted_date, m.lower_bound_search_date,
           m.upper_bound_search_date, {scanned_field}, ml.title, ml.description,
           pl.place AS place, {image_fields}
           l.kind AS link_kind, l.fact_id, l.gedcom_tag, l.person_id, l.family_id
    FROM page p
    JOIN media_item_main_data m ON m.media_item_id = p.media_item_id
    LEFT JOIN ml ON ml.media_item_id = m.media_item_id AND ml.rn = 1
    LEFT JOIN places pl ON pl.place_id = m.place_id AND pl.rn = 1
    {image_join}
    LEFT JOIN links l ON l.media_item_id = m.media_item_id
    ORDER BY m.media_item_id, l.kind, l.fact_id, l.family_id
    """

    results: list[dict[str, Any]] = []
    by_id: dict[int, dict[str, Any]] = {}
    for row in db.query(sql, params):
        media_id = row["media_item_id"]
        entry = by_id.get(media_id)
        if entry is None:
            title = clean_text(row["title"])
            description = clean_text(row["description"])
            image = None
            if row["image_width"] is not None:
                extension = clean_text(row["image_extension"])
                image = {
                    "file": f"P{media_id}_{row['image_width']}_{row['image_height']}.{extension}",
                    "width": row["image_width"],
                    "height": row["image_height"],
                }
            entry = {
                "media_item_id": media_id,
                "title": title or None,
                "description": description or None,
                "date": norm_date(
                    row["date"],
                    row["sorted_date"],
                    row["lower_bound_search_date"],
                    row["upper_bound_search_date"],
                ),
                "place": row["place"] or None,
                "is_scanned_document": bool(row["is_scanned_document"]),
                "image": image,
                "linked_to": [],
            }
            by_id[media_id] = entry
            results.append(entry)

        if row["link_kind"] == "person":
            linked = {"kind": "person", "person_id": row["person_id"]}
        elif row["link_kind"] == "fact":
            linked = {
                "kind": "fact",
                "fact_id": row["fact_id"],
                "gedcom_tag": row["gedcom_tag"],
                "person_id": row["person_id"],
            }
        elif row["link_kind"] == "family":
            linked = {"kind": "family", "family_id": row["family_id"]}
        elif row["link_kind"] == "family_fact":
            linked = {
                "kind": "family_fact",
                "fact_id": row["fact_id"],
                "gedcom_tag": row["gedcom_tag"],
                "family_id": row["family_id"],
            }
        else:
            linked = None
        if linked is not None:
            entry["linked_to"].append(linked)
    return results


# ------------------------------------------------------------------------ statistics


def statistics(db: FtbDatabase, lang: int, metrics: list[str]) -> dict[str, Any]:
    """Aggregate statistics over the whole tree."""
    out: dict[str, Any] = {}

    if "demographics" in metrics:
        genders = {
            GENDER.get(row["gender"], row["gender"]): row["n"]
            for row in db.query(
                "SELECT gender, COUNT(*) n FROM individual_main_data "
                "WHERE delete_flag = 0 GROUP BY gender"
            )
        }
        living = {
            label_for(LIVING_STATUS, row["is_alive"]): row["n"]
            for row in db.query(
                "SELECT is_alive, COUNT(*) n FROM individual_main_data "
                "WHERE delete_flag = 0 GROUP BY is_alive"
            )
        }
        statuses = {
            label_for(FAMILY_STATUS, row["status"]): row["n"]
            for row in db.query(
                "SELECT status, COUNT(*) n FROM family_main_data "
                "WHERE delete_flag = 0 GROUP BY status"
            )
        }
        out["demographics"] = {
            "by_gender": genders,
            "by_living_status": living,
            "families_by_status": statuses,
        }

    if "lifespans" in metrics:
        rows = db.query(
            f"""
            WITH {VITALS_CTE}
            SELECT birth_sd / 10000 AS birth_year, death_sd / 10000 AS death_year
            FROM vitals
            WHERE birth_sd IS NOT NULL AND death_sd IS NOT NULL
            """
        )
        by_century: dict[str, list[int]] = {}
        for row in rows:
            span = row["death_year"] - row["birth_year"]
            if 0 <= span <= 120:
                century = f"{(row['birth_year'] // 100) + 1}th century"
                by_century.setdefault(century, []).append(span)
        out["lifespans"] = {
            "sample_size": sum(len(v) for v in by_century.values()),
            "average_years": round(
                sum(sum(v) for v in by_century.values())
                / max(1, sum(len(v) for v in by_century.values())),
                1,
            ),
            "by_birth_century": {
                century: {"count": len(spans), "average_years": round(sum(spans) / len(spans), 1)}
                for century, spans in sorted(by_century.items())
            },
        }

    if "places" in metrics:
        out["top_places"] = search_places(db, lang, None, 15)

    if "completeness" in metrics:
        # Every numerator counts the same population as the denominator: people who are
        # still in the tree. Counting a deleted person's birth record against a total
        # that excludes them is what let this report 112% of a tree as documented.
        total = db.count("individual_main_data")

        def documented(condition: str) -> int:
            return int(
                db.scalar(
                    f"SELECT COUNT(DISTINCT f.individual_id) FROM individual_fact_main_data f "
                    f"{LIVE_INDIVIDUAL_JOIN} WHERE f.delete_flag = 0 AND {condition}"
                )
                or 0
            )

        with_birth = documented("f.token IN ('BIRT','CHR','BAPM') AND f.sorted_date <> 999999999")
        with_death = documented("f.token IN ('DEAT','BURI') AND f.sorted_date <> 999999999")
        with_place = documented("f.place_id IS NOT NULL")
        cited = db.scalar(
            f"WITH {token_owner_cte(db)} "
            "SELECT COUNT(DISTINCT o.owner_id) FROM citation_main_data c "
            "JOIN token_owner o ON o.token_on_item_id = c.external_token_on_item_id "
            "JOIN individual_main_data owner "
            "  ON owner.individual_id = o.owner_id AND owner.delete_flag = 0 "
            "WHERE c.delete_flag = 0 AND o.item_type = :itype",
            {"itype": ITEM_TYPE_INDIVIDUAL},
        )

        def pct(part: int) -> float:
            return round(100.0 * part / total, 1) if total else 0.0

        out["completeness"] = {
            "individuals": total,
            "with_known_birth_date": {"count": with_birth, "percent": pct(with_birth)},
            "with_known_death_date": {"count": with_death, "percent": pct(with_death)},
            "with_any_place": {"count": with_place, "percent": pct(with_place)},
            "with_source_citation": {"count": cited, "percent": pct(cited)},
        }

    if "facts" in metrics:
        # Several (token, fact_type) pairs can share one label -- RESI/ADDR and
        # RESI/EMAIL are both a Residence, EVEN/MARR and EVEN/Marriage both a Marriage --
        # so the counts are summed per label. Keying a dict by label directly would let
        # the last pair overwrite the others, which silently lost 78 facts on a real
        # tree, reporting 65 residences as 1.
        totals: dict[str, int] = {}
        for row in db.query(
            f"SELECT f.token, f.fact_type, COUNT(*) n FROM individual_fact_main_data f "
            f"{LIVE_INDIVIDUAL_JOIN} WHERE f.delete_flag = 0 "
            f"GROUP BY f.token, f.fact_type"
        ):
            label = fact_label(row["token"], row["fact_type"])
            totals[label] = totals.get(label, 0) + row["n"]
        out["fact_frequency"] = dict(sorted(totals.items(), key=lambda item: (-item[1], item[0])))

    return out


FACT_TAGS = sorted(FACT_LABELS)
