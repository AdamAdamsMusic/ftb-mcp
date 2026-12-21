"""Tree consistency checks over Family Tree Builder facts and relationships.

The checks deliberately use conservative date intervals: an imprecise or open-ended
 date is only reported when every date represented by its stored bounds supports the
 issue.  Surname checks account for Polish feminine surname endings before comparing
 spellings.
"""

from __future__ import annotations

import calendar
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import date
from typing import Any

from .db import FtbDatabase
from .graph import TreeIndex, fold
from .queries import family_facts, person_facts
from .schema import ROLE_WIFE

CHECKS: dict[str, str] = {
    "death_before_birth": "Death is definitely dated before birth.",
    "child_born_after_parent_death": (
        "A child is definitely born after the mother's death, or more than 304 days after the "
        "father's death."
    ),
    "living_implausible_age": "A person not marked deceased is definitely older than 110 today.",
    "parent_too_young": "A parent is definitely younger than 15 when a child is born.",
    "parent_too_old": (
        "A mother is definitely older than 55, or a father older than 70, when a child is born."
    ),
    "event_after_death": "A non-burial event is definitely dated after death.",
    "event_before_birth": "A non-birth event is definitely dated before birth.",
    "surname_spelling_variant": (
        "A surname is within one edit of a more frequent spelling or Unicode-equivalent; "
        "Polish gender forms are ignored."
    ),
    "siblings_too_close": (
        "Siblings have definitely separated birth dates 2–300 days apart; twins (0–1 days) "
        "are excluded."
    ),
    "spouse_age_gap": "Spouses' birth dates are definitely at least 30 years apart.",
    "married_too_young": "A spouse is definitely younger than 15 at a recorded marriage.",
    "married_surname_as_birth_surname": (
        "A woman's recorded birth surname matches her husband's surname, including Polish "
        "gender forms."
    ),
    "place_looks_like_date": "A fact's place value looks like a year or calendar date.",
    "married_surname_mismatch": (
        "A woman's married surname is not her last husband's surname, or her former surname "
        "lacks an earlier husband's (marriages ordered by date, else by first child's birth)."
    ),
    "multiple_birth_facts": "A person has more than one live BIRT fact.",
    "multiple_death_facts": "A person has more than one live DEAT fact.",
    "disconnected_person": "A person has no recorded parents, spouses, or children.",
    "siblings_same_given_name": (
        "Siblings have the same normalized given name; details note a prior death and possible "
        "duplicate dates."
    ),
    "double_space_in_name": "A person's name contains repeated spaces.",
    "place_spelling_variant": (
        "A place differs by punctuation/case/spacing or up to two edits from a substantially "
        "more frequent place."
    ),
    "possible_duplicate_person": (
        "Two unrelated people with matching names, nearby birth years, and corroborating evidence "
        "may be the same person."
    ),
}


_SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}
_POST_DEATH_TAGS = frozenset({"BURI", "CREM", "PROB", "INHU", "INHUM"})
_BIRTH_TAGS = frozenset({"BIRT", "CHR", "BAPM"})
_BURIAL_WORDS = ("burial", "pogrzeb", "pochow")
_DEATH_EVENT_WORDS = ("death", "mierci", "smierci", "cremation")
_CONFUSABLES = str.maketrans(
    {
        "а": "a",
        "А": "A",
        "в": "b",
        "В": "B",
        "с": "c",
        "С": "C",
        "е": "e",
        "Е": "E",
        "һ": "h",
        "Һ": "H",
        "і": "i",
        "І": "I",
        "ј": "j",
        "Ј": "J",
        "к": "k",
        "К": "K",
        "м": "m",
        "М": "M",
        "ո": "n",
        "о": "o",
        "О": "O",
        "р": "p",
        "Р": "P",
        "ѕ": "s",
        "Ѕ": "S",
        "т": "t",
        "Т": "T",
        "х": "x",
        "Х": "X",
        "у": "y",
        "У": "Y",
        "ԁ": "d",
        "ɡ": "g",
        "ℓ": "l",
        "Α": "A",
        "Β": "B",
        "Ε": "E",
        "Ι": "I",
        "Κ": "K",
        "Μ": "M",
        "Ν": "N",
        "Ο": "O",
        "Ρ": "P",
        "Τ": "T",
        "Χ": "X",
        "Ζ": "Z",
    }
)


def _finding(
    check: str,
    person_ids: list[int] | tuple[int, ...],
    message: str,
    *,
    severity: str = "warning",
    fact_ids: list[int] | tuple[int, ...] = (),
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "check": check,
        "severity": severity,
        "person_ids": sorted(set(person_ids)),
        "message": message,
    }
    if fact_ids:
        result["fact_ids"] = sorted(set(fact_ids))
    if details:
        result["details"] = details
    return result


def _decode_bound(value: int | None, *, upper: bool) -> date | None:
    """Decode an inclusive FTB bound, expanding incomplete month/day fields."""
    if value is None or value <= 0 or abs(value) >= 99_999_999:
        return None
    year, month, day = value // 10_000, value // 100 % 100, value % 100
    if not 1 <= year <= 9999:
        return None
    if month == 0:
        if upper:
            return date(year, 12, 31)
        return date(year, 1, 1)
    if not 1 <= month <= 12:
        return None
    if day == 0:
        day = calendar.monthrange(year, month)[1] if upper else 1
    if not 1 <= day <= calendar.monthrange(year, month)[1]:
        return None
    return date(year, month, day)


def _raw_date_bounds(
    db: FtbDatabase, *, fact_table: str, fact_id_column: str, owner_table: str, owner_id_column: str
) -> dict[int, tuple[int | None, int | None]]:
    rows = db.query(
        f"""SELECT f.{fact_id_column} AS fact_id, f.lower_bound_search_date AS low,
                   f.upper_bound_search_date AS high
            FROM {fact_table} f
            JOIN {owner_table} owner ON owner.{owner_id_column} = f.{owner_id_column}
            WHERE f.delete_flag = 0 AND owner.delete_flag = 0"""
    )
    return {row["fact_id"]: (row["low"], row["high"]) for row in rows}


def _attach_date_ranges(
    facts: dict[int, list[dict[str, Any]]], bounds: dict[int, tuple[int | None, int | None]]
) -> None:
    for grouped in facts.values():
        for fact in grouped:
            low, high = bounds.get(fact["fact_id"], (None, None))
            fact["_start"] = _decode_bound(low, upper=False)
            fact["_end"] = _decode_bound(high, upper=True)


def _person_name(index: TreeIndex, person_id: int) -> str:
    person = index.people.get(person_id)
    if not person:
        return f"person {person_id}"
    alternate_surnames = [
        value
        for value in (person.married_surname, person.former_name)
        if value and fold(value) not in fold(person.full_name)
    ]
    alternate = (
        f" (alternate surname: {'; '.join(alternate_surnames)})" if alternate_surnames else ""
    )
    return f"{person.full_name}{alternate}"


def _date_text(fact: dict[str, Any] | None) -> str:
    if not fact:
        return "an unknown date"
    date_info = fact.get("date")
    if isinstance(date_info, dict):
        shown = str(date_info.get("display") or "").strip()
        if shown:
            return shown
        year = date_info.get("year") or date_info.get("year_from") or date_info.get("year_to")
        if year is not None:
            return str(year)
    return "an unknown date"


def _first_date(facts: list[dict[str, Any]]) -> dict[str, Any] | None:
    dated = [fact for fact in facts if fact.get("_start") or fact.get("_end")]
    return (
        min(dated, key=lambda fact: (fact.get("_start") or date.max, fact["fact_id"]))
        if dated
        else None
    )


def _birth_facts(
    person_facts_by_id: dict[int, list[dict[str, Any]]], person_id: int
) -> list[dict[str, Any]]:
    facts = person_facts_by_id.get(person_id, [])
    births = [fact for fact in facts if fact["gedcom_tag"] == "BIRT"]
    if not births:
        births = [fact for fact in facts if fact["gedcom_tag"] in {"CHR", "BAPM"}]
    return births


def _birth_range(
    facts_by_id: dict[int, list[dict[str, Any]]], person_id: int
) -> tuple[date | None, date | None]:
    facts = _birth_facts(facts_by_id, person_id)
    starts = [fact["_start"] for fact in facts if fact.get("_start") is not None]
    ends = [fact["_end"] for fact in facts if fact.get("_end") is not None]
    return (min(starts) if starts else None, max(ends) if ends else None)


def _death_range(
    facts_by_id: dict[int, list[dict[str, Any]]], person_id: int
) -> tuple[date | None, date | None]:
    facts = [fact for fact in facts_by_id.get(person_id, []) if fact["gedcom_tag"] == "DEAT"]
    starts = [fact["_start"] for fact in facts if fact.get("_start") is not None]
    ends = [fact["_end"] for fact in facts if fact.get("_end") is not None]
    return (min(starts) if starts else None, max(ends) if ends else None)


def _age_years(on_date: date, birth_date: date) -> int:
    return (
        on_date.year
        - birth_date.year
        - ((on_date.month, on_date.day) < (birth_date.month, birth_date.day))
    )


def _age_range(
    birth: tuple[date | None, date | None], event: tuple[date | None, date | None]
) -> tuple[int | None, int | None]:
    born_start, born_end = birth
    event_start, event_end = event
    least = _age_years(event_start, born_end) if event_start and born_end else None
    most = _age_years(event_end, born_start) if event_end and born_start else None
    return least, most


def _fact_range(fact: dict[str, Any]) -> tuple[date | None, date | None]:
    return fact.get("_start"), fact.get("_end")


def _polish_gender_pair(left: str, right: str) -> bool:
    """Whether two surnames are Polish masculine/feminine or old feminine forms."""
    left, right = fold(left).strip(), fold(right).strip()
    endings = (("dzki", "dzka"), ("ski", "ska"), ("cki", "cka"), ("y", "a"), ("i", "a"))
    for masculine, feminine in endings:
        if (
            left.endswith(masculine)
            and right.endswith(feminine)
            and left[: -len(masculine)] == right[: -len(feminine)]
        ):
            return True
        if (
            right.endswith(masculine)
            and left.endswith(feminine)
            and right[: -len(masculine)] == left[: -len(feminine)]
        ):
            return True
    for feminine in ("owna", "anka", "owa"):
        if left.endswith(feminine) and left[: -len(feminine)] == right:
            return True
        if right.endswith(feminine) and right[: -len(feminine)] == left:
            return True
    return False


def _same_surname_or_gender_form(left: str, right: str) -> bool:
    return fold(left).strip() == fold(right).strip() or _polish_gender_pair(left, right)


def _surname_parts(value: str) -> list[str]:
    """The whole surname plus each recorded alternative: parts split at '/', ',', ' vel ',
    hyphens, brackets and spaces, without '?' marks ('Pawelec/Grot?' -> Pawelec, Grot)."""
    value = value.replace("?", "").strip()
    if not value:
        return []
    parts = re.split(r"\s*[/,()\-]\s*|\s+vel\s+|\s+", value)
    return list(dict.fromkeys([value, *(part for part in parts if part)]))


def _surnames_overlap(left: list[str], right: list[str]) -> bool:
    return any(_same_surname_or_gender_form(a, b) for a in left for b in right)


def _edit_distance(left: str, right: str, cutoff: int = 2) -> int:
    if left == right:
        return 0
    if abs(len(left) - len(right)) > cutoff:
        return cutoff + 1
    previous = list(range(len(right) + 1))
    for i, char_left in enumerate(left, 1):
        current = [i]
        row_min = i
        for j, char_right in enumerate(right, 1):
            value = min(
                current[j - 1] + 1,
                previous[j] + 1,
                previous[j - 1] + (char_left != char_right),
            )
            current.append(value)
            row_min = min(row_min, value)
        if row_min > cutoff:
            return cutoff + 1
        previous = current
    return previous[-1]


def _visual_surname_key(value: str) -> str:
    return unicodedata.normalize("NFC", value).translate(_CONFUSABLES).casefold()


def _year_age_gap(
    left: tuple[date | None, date | None], right: tuple[date | None, date | None]
) -> tuple[int | None, int | None]:
    """Return conservative min/max whole-year separation for disjoint birth ranges."""
    left_start, left_end = left
    right_start, right_end = right
    if not all((left_start, left_end, right_start, right_end)):
        return None, None
    if left_end < right_start:
        return _age_years(right_start, left_end), _age_years(right_end, left_start)
    if right_end < left_start:
        return _age_years(left_start, right_end), _age_years(left_end, right_start)
    return 0, max(_age_years(left_end, right_start), _age_years(right_end, left_start))


def _place_key(value: str) -> str:
    text = unicodedata.normalize("NFC", value).casefold()
    return "".join(char for char in text if char.isalnum())


def _date_looking(value: str) -> bool:
    text = value.strip()
    return bool(
        re.fullmatch(r"~?\s*\d{3,4}", text)
        or re.fullmatch(r"~?\s*\d{1,2}[./-]\d{1,2}[./-]\d{2,4}", text)
        or re.fullmatch(r"~?\s*\d{4}[./-]\d{1,2}(?:[./-]\d{1,2})?", text)
    )


def _fact_details(fact: dict[str, Any]) -> dict[str, Any]:
    details = {"type": fact.get("type"), "date": _date_text(fact)}
    if fact.get("place"):
        details["place"] = fact["place"]
    return details


def check_consistency(
    db: FtbDatabase,
    index: TreeIndex,
    lang: int,
    checks: list[str] | None = None,
    person_id: int | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Check tree facts, names, places, and relationships for likely inconsistencies."""
    valid = sorted(CHECKS)
    selected = valid if checks is None else list(dict.fromkeys(checks))
    unknown = sorted(set(selected) - set(CHECKS))
    if unknown:
        raise ValueError(
            f"Unknown check id(s): {', '.join(unknown)}. Valid ids: {', '.join(valid)}"
        )
    if limit < 0 or offset < 0:
        raise ValueError("limit and offset must be non-negative")
    if person_id is not None and person_id not in index.people:
        raise ValueError(f"No person with id {person_id} in this tree")
    if not selected:
        return {
            "total_count": 0,
            "offset": offset,
            "returned": 0,
            "has_more": False,
            "counts_by_check": {},
            "results": [],
        }

    person_ids = sorted(index.people)
    p_facts = person_facts(db, person_ids, lang)
    p_bounds = _raw_date_bounds(
        db,
        fact_table="individual_fact_main_data",
        fact_id_column="individual_fact_id",
        owner_table="individual_main_data",
        owner_id_column="individual_id",
    )
    _attach_date_ranges(p_facts, p_bounds)

    family_ids = sorted(set(index.family_spouses) | set(index.family_children))
    f_facts = family_facts(db, family_ids, lang)
    f_bounds = _raw_date_bounds(
        db,
        fact_table="family_fact_main_data",
        fact_id_column="family_fact_id",
        owner_table="family_main_data",
        owner_id_column="family_id",
    )
    _attach_date_ranges(f_facts, f_bounds)

    findings: list[dict[str, Any]] = []
    wanted = set(selected)

    def add(check: str, ids: list[int] | tuple[int, ...], message: str, **kwargs: Any) -> None:
        if check in wanted and ids:
            findings.append(_finding(check, ids, message, **kwargs))

    # Person-level dates and event ordering.
    for pid in person_ids:
        person = index.people[pid]
        facts = p_facts.get(pid, [])
        births = [fact for fact in facts if fact["gedcom_tag"] == "BIRT"]
        if not births:
            births = [fact for fact in facts if fact["gedcom_tag"] in {"CHR", "BAPM"}]
        deaths = [fact for fact in facts if fact["gedcom_tag"] == "DEAT"]
        for birth in births:
            for death in deaths:
                birth_start, _ = _fact_range(birth)
                _, death_end = _fact_range(death)
                if birth_start and death_end and death_end < birth_start:
                    add(
                        "death_before_birth",
                        [pid],
                        (
                            f"{_person_name(index, pid)} died on {_date_text(death)}, before "
                            f"the recorded birth on {_date_text(birth)}."
                        ),
                        severity="error",
                        fact_ids=[birth["fact_id"], death["fact_id"]],
                        details={"birth_date": _date_text(birth), "death_date": _date_text(death)},
                    )
        if person.living_status != 2:
            birth_range = _birth_range(p_facts, pid)
            if birth_range[1] and _age_years(date.today(), birth_range[1]) > 110:
                age = _age_years(date.today(), birth_range[1])
                birth = _first_date(births)
                add(
                    "living_implausible_age",
                    [pid],
                    (
                        f"{_person_name(index, pid)} is not marked deceased but was born "
                        f"{_date_text(birth)} and is at least {age} years old."
                    ),
                    severity="warning",
                    fact_ids=[birth["fact_id"]] if birth else [],
                    details={"minimum_age_years": age, "threshold_years": 110},
                )

        birth_range = _birth_range(p_facts, pid)
        birth_anchor = _first_date(births)
        death_range = _death_range(p_facts, pid)
        if death_range[1]:
            for fact in facts:
                tag = (fact.get("gedcom_tag") or "").upper()
                if (
                    tag in _BIRTH_TAGS
                    or tag == "DEAT"
                    or tag in _POST_DEATH_TAGS
                    or not fact.get("_start")
                ):
                    continue
                if fact["_start"] > death_range[1]:
                    label = str(fact.get("type") or "event")
                    text = (
                        f"{_person_name(index, pid)} has {label} dated {_date_text(fact)} "
                        f"after death on {_date_text(deaths[0] if deaths else None)}."
                    )
                    details = _fact_details(fact)
                    normalized_label = fold(" ".join((label, str(fact.get("detail") or ""))))
                    if any(word in normalized_label for word in _DEATH_EVENT_WORDS):
                        continue
                    if any(word in normalized_label for word in _BURIAL_WORDS):
                        details["hint"] = "custom burial event — convert to Burial"
                    add(
                        "event_after_death",
                        [pid],
                        text,
                        severity="error",
                        fact_ids=[fact["fact_id"], *[item["fact_id"] for item in deaths]],
                        details=details,
                    )
        if birth_range[0]:
            for fact in facts:
                tag = (fact.get("gedcom_tag") or "").upper()
                if tag == "BIRT" or tag in {"DEAT", "BURI"} or not fact.get("_end"):
                    continue
                if fact["_end"] < birth_range[0]:
                    add(
                        "event_before_birth",
                        [pid],
                        (
                            f"{_person_name(index, pid)} has {fact.get('type') or 'an event'} "
                            f"dated {_date_text(fact)} before birth on {_date_text(birth_anchor)}."
                        ),
                        severity="error",
                        fact_ids=[fact["fact_id"], *[item["fact_id"] for item in births]],
                        details=_fact_details(fact),
                    )

        for token, check_id, noun in (
            ("BIRT", "multiple_birth_facts", "birth"),
            ("DEAT", "multiple_death_facts", "death"),
        ):
            repeated = [fact for fact in facts if fact["gedcom_tag"] == token]
            if len(repeated) > 1:
                add(
                    check_id,
                    [pid],
                    f"{_person_name(index, pid)} has {len(repeated)} recorded {noun} facts.",
                    severity="warning",
                    fact_ids=[fact["fact_id"] for fact in repeated],
                    details={"count": len(repeated)},
                )

        if not index.parents(pid) and not index.spouses(pid) and not index.children(pid):
            add(
                "disconnected_person",
                [pid],
                f"{_person_name(index, pid)} has no recorded parents, spouse, or children.",
                severity="info",
            )

        repeated_fields = [
            (field_name, getattr(person, field_name))
            for field_name in ("prefix", "first_name", "last_name", "suffix", "married_surname")
            if "  " in getattr(person, field_name)
        ]
        if repeated_fields:
            add(
                "double_space_in_name",
                [pid],
                f"{_person_name(index, pid)} has repeated spaces in "
                + ", ".join(field for field, _ in repeated_fields)
                + ".",
                details={"fields": [field for field, _ in repeated_fields]},
            )

    # Family relationships and family-level marriage facts.
    family_roles: dict[int, dict[int, int]] = defaultdict(dict)
    for row in db.query(
        "SELECT family_id, individual_id, individual_role_type "
        "FROM family_individual_connection WHERE delete_flag = 0"
    ):
        if row["individual_id"] in index.people:
            family_roles[row["family_id"]][row["individual_id"]] = row["individual_role_type"]

    for fid, children_with_roles in index.family_children.items():
        parents = [pid for pid in index.family_spouses.get(fid, []) if pid in index.people]
        children = list(
            dict.fromkeys(pid for pid, _role in children_with_roles if pid in index.people)
        )
        for child_id in children:
            child_range = _birth_range(p_facts, child_id)
            child_birth = _first_date(_birth_facts(p_facts, child_id))
            if not child_range[0]:
                continue
            for parent_id in parents:
                parent = index.people[parent_id]
                parent_death = _death_range(p_facts, parent_id)
                if parent_death[1] and parent_death[1] < child_range[0]:
                    is_mother = (
                        parent.gender == "F" or family_roles[fid].get(parent_id) == ROLE_WIFE
                    )
                    gap_days = (child_range[0] - parent_death[1]).days
                    if is_mother or gap_days > 304:
                        parent_death_fact = _first_date(
                            [f for f in p_facts[parent_id] if f["gedcom_tag"] == "DEAT"]
                        )
                        add(
                            "child_born_after_parent_death",
                            [child_id, parent_id],
                            (
                                f"{_person_name(index, child_id)}, born {_date_text(child_birth)}, "
                                f"was born {gap_days} days after parent "
                                f"{_person_name(index, parent_id)}'s recorded death on "
                                f"{_date_text(parent_death_fact)}."
                            ),
                            severity="error",
                            fact_ids=([child_birth["fact_id"]] if child_birth else [])
                            + ([parent_death_fact["fact_id"]] if parent_death_fact else []),
                            details={
                                "gap_days": gap_days,
                                "parent_role": "mother" if is_mother else "father",
                                "father_threshold_days": 304,
                            },
                        )

                age_min, age_max = _age_range(_birth_range(p_facts, parent_id), child_range)
                if age_max is not None and age_max < 15:
                    parent_birth = _first_date(_birth_facts(p_facts, parent_id))
                    add(
                        "parent_too_young",
                        [child_id, parent_id],
                        (
                            f"{_person_name(index, parent_id)} was at most {age_max} when "
                            f"{_person_name(index, child_id)} was born {_date_text(child_birth)} "
                            "(under 15)."
                        ),
                        severity="warning",
                        fact_ids=([parent_birth["fact_id"]] if parent_birth else [])
                        + ([child_birth["fact_id"]] if child_birth else []),
                        details={
                            "age_years": age_max,
                            "minimum_age_years": age_min,
                            "threshold_years": 15,
                        },
                    )
                threshold = 55 if parent.gender == "F" else 70 if parent.gender == "M" else None
                if threshold is not None and age_min is not None and age_min > threshold:
                    parent_birth = _first_date(_birth_facts(p_facts, parent_id))
                    add(
                        "parent_too_old",
                        [child_id, parent_id],
                        (
                            f"{_person_name(index, parent_id)} was at least {age_min} when "
                            f"{_person_name(index, child_id)} was born {_date_text(child_birth)} "
                            f"(over {threshold})."
                        ),
                        severity="warning",
                        fact_ids=([parent_birth["fact_id"]] if parent_birth else [])
                        + ([child_birth["fact_id"]] if child_birth else []),
                        details={
                            "age_years": age_min,
                            "threshold_years": threshold,
                            "parent_role": "mother" if parent.gender == "F" else "father",
                        },
                    )

        for i, first_id in enumerate(children):
            first_birth = _birth_range(p_facts, first_id)
            if not all(first_birth):
                continue
            for second_id in children[i + 1 :]:
                if second_id == first_id:
                    continue
                second_birth = _birth_range(p_facts, second_id)
                if not all(second_birth):
                    continue
                if first_birth[1] < second_birth[0]:
                    older_id, younger_id = first_id, second_id
                    older_range, younger_range = first_birth, second_birth
                elif second_birth[1] < first_birth[0]:
                    older_id, younger_id = second_id, first_id
                    older_range, younger_range = second_birth, first_birth
                else:
                    continue
                gap_min = (younger_range[0] - older_range[1]).days
                gap_max = (younger_range[1] - older_range[0]).days
                if gap_min >= 2 and gap_max <= 300:
                    older_birth = _first_date(_birth_facts(p_facts, older_id))
                    younger_birth = _first_date(_birth_facts(p_facts, younger_id))
                    add(
                        "siblings_too_close",
                        [older_id, younger_id],
                        (
                            f"Siblings {_person_name(index, older_id)} and "
                            f"{_person_name(index, younger_id)} were born {gap_min} days apart, "
                            f"on {_date_text(older_birth)} and {_date_text(younger_birth)}."
                        ),
                        severity="warning",
                        fact_ids=([older_birth["fact_id"]] if older_birth else [])
                        + ([younger_birth["fact_id"]] if younger_birth else []),
                        details={
                            "gap_days": gap_min,
                            "maximum_possible_gap_days": gap_max,
                            "threshold_days": [2, 300],
                        },
                    )

    # Same-name siblings, deduplicated across half-sibling family records.
    sibling_pairs: set[tuple[int, int]] = set()
    for pid in person_ids:
        for sibling_id in index.siblings(pid):
            pair = tuple(sorted((pid, sibling_id)))
            if pair in sibling_pairs or pair[0] == pair[1]:
                continue
            sibling_pairs.add(pair)
            left, right = (index.people[pair[0]], index.people[pair[1]])
            if not left.first_name or fold(left.first_name) != fold(right.first_name):
                continue
            left_range = _birth_range(p_facts, pair[0])
            right_range = _birth_range(p_facts, pair[1])
            older_id: int | None = None
            younger_id: int | None = None
            if left_range[1] and right_range[0] and left_range[1] < right_range[0]:
                older_id, younger_id = pair
            elif right_range[1] and left_range[0] and right_range[1] < left_range[0]:
                older_id, younger_id = pair[1], pair[0]
            died_first = None
            if older_id is not None and younger_id is not None:
                elder_death = _death_range(p_facts, older_id)
                younger_birth_range = _birth_range(p_facts, younger_id)
                if elder_death[1] and younger_birth_range[0]:
                    died_first = elder_death[1] < younger_birth_range[0]
            year_a = left_range[0].year if left_range[0] else None
            year_b = right_range[0].year if right_range[0] else None
            similar_years = (
                abs(year_a - year_b) <= 2 if year_a is not None and year_b is not None else None
            )
            facts = []
            for sibling_pid in pair:
                facts.extend(fact["fact_id"] for fact in _birth_facts(p_facts, sibling_pid))
                facts.extend(
                    fact["fact_id"]
                    for fact in p_facts.get(sibling_pid, [])
                    if fact["gedcom_tag"] == "DEAT"
                )
            add(
                "siblings_same_given_name",
                list(pair),
                (
                    f"Siblings {_person_name(index, pair[0])} and "
                    f"{_person_name(index, pair[1])} share the given name {left.first_name!r}."
                ),
                severity="info",
                fact_ids=facts,
                details={
                    "elder_died_before_younger_born": died_first,
                    "similar_birth_years": similar_years,
                    "elder_person_id": older_id,
                    "younger_person_id": younger_id,
                },
            )
    # Potential duplicate records are compared only inside normalized name/surname buckets.
    duplicate_buckets: dict[tuple[str, str], list[int]] = defaultdict(list)

    def coarse_surname_key(value: str) -> str:
        folded = fold(value).strip()
        for ending in ("owna", "anka", "owa"):
            if folded.endswith(ending):
                return folded[: -len(ending)]
        for ending in ("dzki", "dzka", "ski", "ska", "cki", "cka"):
            if folded.endswith(ending):
                return folded[: -len(ending)]
        if folded.endswith(("y", "a", "i")):
            return folded[:-1]
        return folded

    for pid, person in index.people.items():
        given_key = fold(person.first_name).strip()
        surname = fold(person.last_name).strip()
        if given_key and surname and person.birth_year is not None:
            duplicate_buckets[(given_key, coarse_surname_key(surname))].append(pid)

    sibling_pairs = {
        tuple(sorted((pid, sibling_id)))
        for pid in person_ids
        for sibling_id in index.siblings(pid)
        if pid != sibling_id
    }

    def parents_by_gender(pid: int) -> dict[str, set[str]]:
        result = {"father": set(), "mother": set()}
        for parent_id in index.parents(pid):
            parent = index.people[parent_id]
            role = "father" if parent.gender == "M" else "mother" if parent.gender == "F" else None
            name = fold(parent.first_name).strip()
            if role and name:
                result[role].add(name)
        return result

    for bucket in duplicate_buckets.values():
        bucket.sort()
        for position, left_id in enumerate(bucket):
            left = index.people[left_id]
            for right_id in bucket[position + 1 :]:
                right = index.people[right_id]
                pair = (left_id, right_id)
                if (
                    abs(left.birth_year - right.birth_year) > 2
                    or (left.gender != "U" and right.gender != "U" and left.gender != right.gender)
                    or not _same_surname_or_gender_form(left.last_name, right.last_name)
                    or pair in sibling_pairs
                ):
                    continue

                left_births = _birth_facts(p_facts, left_id)
                right_births = _birth_facts(p_facts, right_id)
                exact_dates: list[tuple[date, dict[str, Any], dict[str, Any]]] = []
                for left_birth in left_births:
                    left_start, left_end = _fact_range(left_birth)
                    if left_start is None or left_start != left_end:
                        continue
                    for right_birth in right_births:
                        right_start, right_end = _fact_range(right_birth)
                        if right_start == right_end == left_start:
                            exact_dates.append((left_start, left_birth, right_birth))

                left_parents = parents_by_gender(left_id)
                right_parents = parents_by_gender(right_id)
                parent_matches: dict[str, list[str]] = {}
                parent_mismatch = False
                for role in ("father", "mother"):
                    left_names, right_names = left_parents[role], right_parents[role]
                    if left_names and right_names:
                        if left_names != right_names:
                            parent_mismatch = True
                            break
                        parent_matches[role] = sorted(left_names)

                left_spouses = {
                    fold(index.people[spouse_id].full_name).strip()
                    for spouse_id, _ in index.spouses(left_id)
                    if fold(index.people[spouse_id].full_name).strip()
                }
                right_spouses = {
                    fold(index.people[spouse_id].full_name).strip()
                    for spouse_id, _ in index.spouses(right_id)
                    if fold(index.people[spouse_id].full_name).strip()
                }
                spouse_match = bool(left_spouses & right_spouses)
                evidence = []
                if exact_dates:
                    evidence.append("exact_birth_date")
                if parent_matches and not parent_mismatch:
                    evidence.append("matching_parent_names")
                if spouse_match:
                    evidence.append("matching_spouse_name")
                if not evidence:
                    continue
                birth_pair = exact_dates[0] if exact_dates else None
                fact_ids = [fact["fact_id"] for fact in left_births + right_births]
                parent_details = {
                    role: {
                        "left": sorted(
                            index.people[parent_id].first_name
                            for parent_id in index.parents(left_id)
                            if index.people[parent_id].gender == ("M" if role == "father" else "F")
                            and index.people[parent_id].first_name
                        ),
                        "right": sorted(
                            index.people[parent_id].first_name
                            for parent_id in index.parents(right_id)
                            if index.people[parent_id].gender == ("M" if role == "father" else "F")
                            and index.people[parent_id].first_name
                        ),
                    }
                    for role in ("father", "mother")
                }
                add(
                    "possible_duplicate_person",
                    [left_id, right_id],
                    (
                        f"{_person_name(index, left_id)} and "
                        f"{_person_name(index, right_id)} may be duplicate records: their names "
                        "and birth years are close, with "
                        f"{', '.join(evidence).replace('_', ' ')}."
                    ),
                    severity="warning" if birth_pair or len(evidence) >= 2 else "info",
                    fact_ids=fact_ids,
                    details={
                        "evidence": evidence,
                        "birth_dates": [_date_text(fact) for fact in (left_births + right_births)],
                        "parents": parent_details,
                    },
                )

    # Marriage-age and surname data are recorded on family units.
    couples_seen: set[tuple[int, int, int]] = set()
    for fid, spouses in index.family_spouses.items():
        spouses = list(dict.fromkeys(pid for pid in spouses if pid in index.people))
        marriage_facts = [fact for fact in f_facts.get(fid, []) if fact["gedcom_tag"] == "MARR"]
        if len(spouses) >= 2:
            for a_pos, left_id in enumerate(spouses):
                for right_id in spouses[a_pos + 1 :]:
                    pair = tuple(sorted((left_id, right_id)))
                    couple_key = (fid, pair[0], pair[1])
                    if couple_key in couples_seen:
                        continue
                    couples_seen.add(couple_key)
                    left_birth = _birth_range(p_facts, pair[0])
                    right_birth = _birth_range(p_facts, pair[1])
                    min_gap, max_gap = _year_age_gap(left_birth, right_birth)
                    if min_gap is not None and min_gap >= 30:
                        left_birth_fact = _first_date(_birth_facts(p_facts, pair[0]))
                        right_birth_fact = _first_date(_birth_facts(p_facts, pair[1]))
                        add(
                            "spouse_age_gap",
                            list(pair),
                            (
                                f"Spouses {_person_name(index, pair[0])} and "
                                f"{_person_name(index, pair[1])} were born at least "
                                f"{min_gap} years apart."
                            ),
                            severity="warning",
                            fact_ids=([left_birth_fact["fact_id"]] if left_birth_fact else [])
                            + ([right_birth_fact["fact_id"]] if right_birth_fact else []),
                            details={
                                "age_gap_years": min_gap,
                                "maximum_age_gap_years": max_gap,
                                "threshold_years": 30,
                            },
                        )
                    left, right = index.people[pair[0]], index.people[pair[1]]
                    woman = left if left.gender == "F" else right if right.gender == "F" else None
                    man = left if left.gender == "M" else right if right.gender == "M" else None
                    if (
                        woman
                        and man
                        and woman.last_name
                        and man.last_name
                        and _same_surname_or_gender_form(woman.last_name, man.last_name)
                    ):
                        add(
                            "married_surname_as_birth_surname",
                            [woman.person_id, man.person_id],
                            (
                                f"{_person_name(index, woman.person_id)}'s recorded birth "
                                f"surname {woman.last_name!r} matches husband "
                                f"{_person_name(index, man.person_id)}'s surname "
                                f"{man.last_name!r}."
                            ),
                            severity="warning",
                            details={
                                "woman_birth_surname": woman.last_name,
                                "husband_surname": man.last_name,
                            },
                        )

        for marriage in marriage_facts:
            marriage_range = _fact_range(marriage)
            if not all(marriage_range):
                continue
            for spouse_id in spouses:
                age_min, age_max = _age_range(_birth_range(p_facts, spouse_id), marriage_range)
                if age_max is not None and age_max < 15:
                    birth_fact = _first_date(_birth_facts(p_facts, spouse_id))
                    add(
                        "married_too_young",
                        [spouse_id],
                        (
                            f"{_person_name(index, spouse_id)} was at most {age_max} at "
                            f"marriage on {_date_text(marriage)} (under 15)."
                        ),
                        severity="warning",
                        fact_ids=([birth_fact["fact_id"]] if birth_fact else [])
                        + [marriage["fact_id"]],
                        details={
                            "age_years": age_max,
                            "minimum_age_years": age_min,
                            "threshold_years": 15,
                        },
                    )

    # Married surnames follow the recorded marriages: the last husband's surname in
    # married_surname, the earlier husbands' in former_name. Marriages are ordered by
    # marriage date, else by the first child's birth; a woman with an undated marriage is
    # skipped. Unions recorded as partnerships (status 'life partners', 'engaged' or the
    # partner status 4 FTB uses for couples without a wedding) are not marriages. An empty
    # married surname is reported only for a deceased woman born before 1900 (Adam's
    # convention leaves it empty for modern women).
    unions = {
        row["family_id"]
        for row in db.query("SELECT family_id FROM family_main_data WHERE status IN (1, 4, 9)", {})
    }
    for woman_id, family_ids_of_woman in index.spouse_families.items():
        woman = index.people.get(woman_id)
        if woman is None or woman.gender != "F":
            continue
        if not woman.married_surname and not (
            woman.living_status == 2 and woman.birth_year is not None and woman.birth_year < 1900
        ):
            continue
        marriages: list[tuple[date, str, int]] = []
        undated = False
        for fid in dict.fromkeys(family_ids_of_woman):
            if fid in unions:
                continue
            husbands = [
                index.people[pid]
                for pid in index.family_spouses.get(fid, [])
                if pid != woman_id and pid in index.people and index.people[pid].last_name
            ]
            if not husbands:
                continue
            starts = [
                _fact_range(fact)[0]
                for fact in f_facts.get(fid, [])
                if fact["gedcom_tag"] == "MARR" and _fact_range(fact)[0]
            ] or [
                _birth_range(p_facts, child)[0]
                for child, _ in index.family_children.get(fid, [])
                if _birth_range(p_facts, child)[0]
            ]
            if not starts:
                undated = True
                break
            surname = husbands[0].last_name.strip()
            marriages.append((min(starts), surname, husbands[0].person_id))
        if undated or not marriages:
            continue
        marriages.sort()
        last_surname = marriages[-1][1]
        earlier = [surname for _, surname, _ in marriages[:-1]]
        former_parts = _surname_parts(woman.former_name or "")
        missing = [
            surname
            for surname in earlier
            if not _surnames_overlap(_surname_parts(surname), former_parts)
        ]
        # any recorded alternative counts: 'Wysok-Kloc' for Kloc, 'Kolan / Kolano' for Kolano,
        # 'Dragański vel Grabowski' for Grabowska, 'Jaksim (Jaxim)' for Jaksim
        married_parts = _surname_parts(woman.married_surname)
        if _surnames_overlap(married_parts, _surname_parts(last_surname)) and not missing:
            continue
        add(
            "married_surname_mismatch",
            [woman_id] + [pid for _, _, pid in marriages],
            (
                f"{_person_name(index, woman_id)}: married surname {woman.married_surname!r}, "
                f"former {woman.former_name!r}; marriages in order: "
                f"{', '.join(surname for _, surname, _ in marriages)}."
            ),
            severity="info",
            details={
                "expected_married_surname": last_surname,
                "expected_former_surnames": earlier,
                "missing_former_surnames": missing,
            },
        )

    # Places shared by person and family facts.
    place_occurrences: list[tuple[str, int, list[int], dict[str, Any]]] = []
    for pid, facts in p_facts.items():
        for fact in facts:
            place = str(fact.get("place") or "").strip()
            if place:
                place_occurrences.append((place, fact["fact_id"], [pid], fact))
    for fid, facts in f_facts.items():
        related_ids = list(dict.fromkeys(index.family_spouses.get(fid, []))) or [
            pid for pid, _ in index.family_children.get(fid, [])
        ]
        for fact in facts:
            place = str(fact.get("place") or "").strip()
            if place:
                place_occurrences.append((place, fact["fact_id"], related_ids, fact))

    for place, fact_id, related_ids, fact in place_occurrences:
        if _date_looking(place):
            names = (
                ", ".join(_person_name(index, pid) for pid in related_ids[:2]) or "a family fact"
            )
            add(
                "place_looks_like_date",
                related_ids,
                (
                    f"{names} has {fact.get('type') or 'an event'} with place {place!r}, "
                    "which looks like a date."
                ),
                severity="warning",
                fact_ids=[fact_id],
                details={"place": place},
            )

    exact_place_counts = Counter(place for place, _fact_id, _ids, _fact in place_occurrences)
    distinct_places = sorted(exact_place_counts)
    place_targets: dict[str, tuple[str, str]] = {}
    for target in distinct_places:
        target_count = exact_place_counts[target]
        target_key = _place_key(target)
        candidates: list[tuple[int, int, str, str]] = []
        for common in distinct_places:
            common_count = exact_place_counts[common]
            if common == target or common_count <= target_count:
                continue
            common_key = _place_key(common)
            if not target_key or not common_key:
                continue
            same_shape = target_key == common_key
            if not same_shape and fold(target) == fold(common):
                continue
            distance = _edit_distance(target_key, common_key, 2)
            close_typo = distance == 1 or (
                distance == 2
                and max(len(target_key), len(common_key)) >= 10
                and common_count >= max(10, target_count * 5)
            )
            if same_shape or close_typo:
                candidates.append(
                    (
                        0 if same_shape else distance,
                        -common_count,
                        common,
                        "case/whitespace/punctuation" if same_shape else "spelling",
                    )
                )
        if candidates:
            _distance, _count, common, kind = min(candidates)
            place_targets[target] = (common, kind)

    for place, fact_id, related_ids, fact in place_occurrences:
        candidate = place_targets.get(place)
        if candidate:
            common, kind = candidate
            names = (
                ", ".join(_person_name(index, pid) for pid in related_ids[:2]) or "A family event"
            )
            add(
                "place_spelling_variant",
                related_ids,
                (
                    f"{names} has {fact.get('type') or 'an event'} at {place!r}; the more "
                    f"common place spelling is {common!r}."
                ),
                severity="info",
                fact_ids=[fact_id],
                details={
                    "place": place,
                    "common_place": common,
                    "variant_kind": kind,
                    "place_count": exact_place_counts[place],
                    "common_count": exact_place_counts[common],
                },
            )

    # Compare exact recorded surnames; variants are emitted for people carrying the
    # less frequent spelling. Married/alternate surnames are intentionally not split
    # into guessed components: the main surname is the tree's canonical birth name.
    surname_ids: dict[str, list[int]] = defaultdict(list)
    for pid, person in index.people.items():
        surname = person.last_name.strip()
        if surname:
            surname_ids[surname].append(pid)
    surname_counts = {surname: len(ids) for surname, ids in surname_ids.items()}
    surname_targets: dict[str, tuple[str, str, int]] = {}
    surnames = sorted(surname_ids)
    for target in surnames:
        target_count = surname_counts[target]
        candidates: list[tuple[int, int, str, str]] = []
        for common in surnames:
            if common == target or surname_counts[common] <= target_count:
                continue
            if _polish_gender_pair(target, common):
                continue
            # Case-only differences are not spelling variants.
            normalized_target = unicodedata.normalize("NFC", target)
            normalized_common = unicodedata.normalize("NFC", common)
            if (
                normalized_target.casefold() == normalized_common.casefold()
                and normalized_target != normalized_common
            ):
                continue
            visual_equal = _visual_surname_key(target) == _visual_surname_key(common)
            left, right = fold(target), fold(common)
            distance = _edit_distance(left, right, 1)
            if visual_equal or distance <= 1:
                if visual_equal:
                    kind = "visually identical Unicode spellings"
                    rank = 0
                elif distance == 0:
                    kind, rank = "diacritic spelling difference", 1
                else:
                    kind, rank = "edit-distance spelling", distance + 1
                candidates.append((rank, -surname_counts[common], common, kind))
        if candidates:
            rank, _frequency, common, kind = min(candidates)
            surname_targets[target] = (common, kind, rank)
    for target, (common, kind, _rank) in surname_targets.items():
        for pid in surname_ids[target]:
            person = index.people[pid]
            add(
                "surname_spelling_variant",
                [pid],
                (
                    f"{_person_name(index, pid)} has surname spelling {target!r}; the more "
                    f"frequent nearby spelling is {common!r}."
                ),
                severity="info",
                details={
                    "surname": target,
                    "common_surname": common,
                    "variant_kind": kind,
                    "surname_count": surname_counts[target],
                    "common_count": surname_counts[common],
                },
            )

    if person_id is not None:
        findings = [finding for finding in findings if person_id in finding["person_ids"]]

    findings.sort(
        key=lambda finding: (
            _SEVERITY_ORDER[finding["severity"]],
            finding["check"],
            finding["person_ids"][0] if finding["person_ids"] else -1,
            tuple(finding["person_ids"]),
            tuple(finding.get("fact_ids", [])),
            finding["message"],
        )
    )
    counts_by_check = {
        check: sum(finding["check"] == check for finding in findings) for check in selected
    }
    total = len(findings)
    page = findings[offset : offset + limit]
    return {
        "total_count": total,
        "offset": offset,
        "returned": len(page),
        "has_more": offset + len(page) < total,
        "counts_by_check": counts_by_check,
        "results": page,
    }
