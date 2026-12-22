"""Write support for MyHeritage Family Tree Builder (.ftb) files.

Edits go to a working copy which is validated and then written over the project file, after a
timestamped backup. Family Tree Builder must be closed. FTB publishes the whole tree when it
next synchronises, so edits made here reach MyHeritage (verified 2026-12-20 with a spouse change).

Format facts this module relies on (all verified against a 4,261-person tree):

* ``*_fact_main_data.date`` is a protobuf message stored as TEXT: field 1 the GEDCOM display
  string, field 4 a struct with fields 1..18 always present. Struct: 1 kind (1 single date,
  4 FROM/TO, 5 BET), 2 qualifier (0 none, 1 BEF, 2 AFT, 3 ABT), 3 precision (0 day, 1 month,
  2 year), 4 day, 5 month, 6 year, 11 second year (999999 for single dates), 17 always 1,
  18 sort key (see ``_sort_values``). An undated fact stores '' and 999999999 in the three
  integer columns.
* Places are per fact: every fact owns its own ``places_main_data`` row, with one or two
  ``places_lang_data`` rows (language 16 = Polish, 0 = English).
* Fact descriptions are ``*_fact_lang_data.header`` (language 16 for this tree).
* Deletions are physical (FTB keeps ``delete_flag`` at 0 on main tables).
* ``individual_main_data.last_update`` (unix seconds) and the project parameter
  ``project_change_timestamp`` are bumped by FTB on every edit; we do the same.
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
import tempfile
import time
import uuid
import zlib
from dataclasses import dataclass, field
from html.entities import codepoint2name
from pathlib import Path

from PIL import Image

from . import decode

POLISH = 16
UNDATED = 999999999
LOCAL_ID_LIMIT = 500000
# gene_entities_identifier_main_data.gene_entity_type_id -> table and id column (each counter
# equals the highest local id + 1 in a tree FTB wrote)
ID_COUNTERS = {
    1: ("individual_main_data", "individual_id"),
    2: ("family_main_data", "family_id"),
    3: ("individual_fact_main_data", "individual_fact_id"),
    4: ("family_fact_main_data", "family_fact_id"),
    5: ("media_item_main_data", "media_item_id"),
    7: ("citation_main_data", "citation_id"),
    8: ("source_main_data", "source_id"),
    9: ("note_main_data", "note_id"),
    15: ("album_main_data", "album_id"),
    18: ("repository_main_data", "repository_id"),  # CRepositoryMgr::CreateNewRepository
    19: ("task_main_data", "task_id"),
    20: ("token_on_item", "token_on_item_id"),
}
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
QUALIFIERS = {"": 0, "BEF": 1, "AFT": 2, "ABT": 3}
_DATE_RE = re.compile(
    r"^(?:(ABT|BEF|AFT) )?(?:(?:(\d{1,2}) )?(" + "|".join(MONTHS) + r") )?(\d{3,4})$"
)


class EditError(RuntimeError):
    """An edit could not be applied safely."""


def _note_entities(text: str) -> str:
    """Escape note text the way FTB's editor does: ``&oacute;`` and ``&ndash;``, but ``ą``."""
    return "".join(
        f"&{codepoint2name[ord(c)]};" if ord(c) in codepoint2name and c != '"' else c for c in text
    )


def _note_html(text: str) -> str:
    """Plain text as the HTML FTB stores for a note."""
    paragraphs = []
    for block in re.split(r"\n\s*\n", text.strip()):
        parts = re.split(r"(https?://[^\s<>\"]*[^\s<>\".,;:)\]])", block)
        paragraphs.append(
            "<p>"
            + "".join(
                f'<a href="{_note_entities(part)}">{_note_entities(part)}</a>'
                if i % 2
                else _note_entities(part).replace("\n", "<br />")
                for i, part in enumerate(parts)
            )
            + "</p>"
        )
    return "\n".join(paragraphs)


def _date_coverage(keep: bytes, drop: bytes) -> str | None:
    """Which of two fact dates says everything the other says.

    'same' for identical dates, 'keep' when the drop date adds nothing (it is empty or a
    coarser form of keep's: '1810' vs '24 DEC 1810'), 'drop' when the drop date refines keep's,
    None when they disagree. Qualified dates (ABT, BEF, AFT) only match exactly.
    """
    if keep == drop:
        return "same"
    if not drop:
        return "keep"
    if not keep:
        return "drop"
    a = _DATE_RE.match(decode.pb_text(keep, (1,)).strip().upper())
    b = _DATE_RE.match(decode.pb_text(drop, (1,)).strip().upper())
    if not a or not b or a.group(1) or b.group(1) or a.group(4) != b.group(4):
        return None

    def covers(fine: re.Match, coarse: re.Match) -> bool:
        return all(
            c is None or c == f
            for f, c in zip(fine.groups()[1:3], coarse.groups()[1:3], strict=True)
        )

    if covers(a, b):
        return "keep"
    if covers(b, a):
        return "drop"
    return None


def _date_text(blob: bytes) -> str:
    """The display string of a stored fact date ('' for an undated fact)."""
    return decode.pb_text(blob, (1,)).strip() if blob else ""


def _date_covered(final: bytes, other: bytes) -> bool:
    """True when ``other`` says nothing ``final`` does not: empty, equal or coarser."""
    if not other or _date_text(final).upper() == _date_text(other).upper():
        return True
    return _date_coverage(final, other) in ("same", "keep")


# ------------------------------------------------------------------ protobuf


def _varint(n: int) -> bytes:
    if n < 0:
        n += 1 << 64
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _field(num: int, value: int | bytes) -> bytes:
    if isinstance(value, bytes):
        return _varint(num << 3 | 2) + _varint(len(value)) + value
    return _varint(num << 3) + _varint(value)


def _sort_values(qual: str, year: int, month: int, day: int) -> tuple[int, int, int, int]:
    """(sorted_date, lower_bound, upper_bound, struct field 18) as FTB writes them."""
    base = year * 10000 + month * 100 + day
    if qual == "BEF":
        prev = base - 1 if day or month else (year - 1) * 10000 + 9999
        return prev, -99999999, base, prev * 10 + 6
    if qual == "AFT":
        end = base if day else (year * 10000 + month * 100 + 99 if month else year * 10000 + 9999)
        return base + 1, base, 99999999, end * 10 + 5
    return base, base, base, base * 10 + (2 if qual == "ABT" else 0)


def encode_date(text: str) -> tuple[bytes, int, int, int]:
    """GEDCOM date ('3 SEP 1787', 'ABT 1850', 'BEF MAR 1900') -> (blob, sorted, lower, upper)."""
    text = " ".join(text.upper().split())
    m = _DATE_RE.match(text)
    if not m:
        raise EditError(
            f"unsupported date {text!r}; use D MON YYYY, MON YYYY or YYYY with ABT/BEF/AFT"
        )
    qual, day, mon, year = m.group(1) or "", int(m.group(2) or 0), m.group(3), int(m.group(4))
    month = MONTHS.index(mon) + 1 if mon else 0
    precision = 0 if day else (1 if month else 2)
    sorted_, lower, upper, key = _sort_values(qual, year, month, day)
    struct = b"".join(
        _field(n, v)
        for n, v in [
            (1, 1),
            (2, QUALIFIERS[qual]),
            (3, precision),
            (4, day),
            (5, month),
            (6, year),
            (7, 0),
            (8, 0),
            (9, 0),
            (10, 0),
            (11, 999999),
            (12, 0),
            (13, 0),
            (14, 0),
            (15, 0),
            (16, 0),
            (17, 1),
            (18, key),
        ]
    )
    return _field(1, text.encode()) + _field(4, struct), sorted_, lower, upper


def _sqlite_copy(source: Path, target: Path) -> None:
    """Copy a database through SQLite so pending WAL frames are included and the target's
    own WAL is updated and checkpointed (FTB keeps its .ftb in WAL mode; overwriting only the
    main file could let a leftover -wal replay stale pages over the edit)."""
    src = sqlite3.connect(source)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
        dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        dst.close()
        src.close()


# ------------------------------------------------------------------ session


def ftb_running() -> bool:
    """True when MyHeritage Family Tree Builder or its publisher runs on the Windows host."""
    try:
        out = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                "(Get-Process MyHeritage,FamilyTreePublisher -ErrorAction SilentlyContinue).Count",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EditError(f"cannot check whether FTB is running: {exc}") from exc
    counts = [int(x) for x in re.findall(r"^\s*(\d+)\s*$", out, re.M)]
    return bool(counts and counts[-1] > 0)


@dataclass
class Session:
    """Edits on a working copy of ``project``; ``commit`` validates and writes back."""

    project: Path
    backup_dir: Path
    work: Path = field(init=False)
    db: sqlite3.Connection = field(init=False)
    touched: set[int] = field(default_factory=set)
    log: list[str] = field(default_factory=list)
    _files: list[tuple[bytes | Image.Image, Path]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.project = Path(self.project)
        self.work = Path(tempfile.mkdtemp(prefix="ftb-edit-")) / self.project.name
        _sqlite_copy(self.project, self.work)  # reads committed WAL frames, unlike a file copy
        self.db = sqlite3.connect(self.work)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("BEGIN")

    # -- helpers
    def _one(self, sql: str, args: tuple[object, ...]) -> tuple[object, ...]:
        row = self.db.execute(sql, args).fetchone()
        if row is None:
            raise EditError(f"not found: {sql} {args}")
        return row

    def _fact_table(self, kind: str) -> tuple[str, str]:
        if kind not in ("individual", "family"):
            raise EditError("kind must be individual or family")
        return f"{kind}_fact_main_data", f"{kind}_fact_id"

    def _people_of_fact(self, kind: str, fact_id: int) -> list[int]:
        if kind == "individual":
            return [
                self._one(
                    "SELECT individual_id FROM individual_fact_main_data "
                    "WHERE individual_fact_id=?",
                    (fact_id,),
                )[0]
            ]
        fam = self._one(
            "SELECT family_id FROM family_fact_main_data WHERE family_fact_id=?", (fact_id,)
        )[0]
        return [
            r[0]
            for r in self.db.execute(
                "SELECT individual_id FROM family_individual_connection "
                "WHERE family_id=? AND delete_flag=0 AND individual_role_type IN (2,3)",
                (fam,),
            )
        ]

    def _next_id(self, entity_type: int) -> int:
        """Allocate an id the way FTB does: from gene_entities_identifier_main_data.

        FTB keeps one counter per entity type for ids it creates locally (below 500000; ids
        from 500000 come from MyHeritage). Never below the highest local id in use, and the
        counter is advanced so FTB's next allocation cannot collide with ours.
        """
        table, key = ID_COUNTERS[entity_type]
        used = self.db.execute(
            f"SELECT max({key}) FROM {table} WHERE {key} < ?", (LOCAL_ID_LIMIT,)
        ).fetchone()[0]
        new_id = (used or 0) + 1
        if self._has_table("gene_entities_identifier_main_data"):
            row = self.db.execute(
                "SELECT next_identifier_value FROM gene_entities_identifier_main_data "
                "WHERE gene_entity_type_id=?",
                (entity_type,),
            ).fetchone()
            if row is not None:
                new_id = max(new_id, row[0])
                self.db.execute(
                    "UPDATE gene_entities_identifier_main_data SET next_identifier_value=? "
                    "WHERE gene_entity_type_id=?",
                    (new_id + 1, entity_type),
                )
        return new_id

    def _sync_counters(self) -> None:
        """Raise every FTB id counter that lags behind the local ids already in use."""
        if not self._has_table("gene_entities_identifier_main_data"):
            return
        for entity_type, (table, key) in ID_COUNTERS.items():
            if not self._has_table(table):
                continue
            used = self.db.execute(
                f"SELECT max({key}) FROM {table} WHERE {key} < ?", (LOCAL_ID_LIMIT,)
            ).fetchone()[0]
            if used is not None:
                self.db.execute(
                    "UPDATE gene_entities_identifier_main_data SET next_identifier_value=? "
                    "WHERE gene_entity_type_id=? AND next_identifier_value <= ?",
                    (used + 1, entity_type, used),
                )

    def add_person(
        self,
        first_name: str,
        last_name: str,
        gender: str,
        *,
        married_surname: str = "",
        aka: str = "",
        deceased: bool = True,
    ) -> int:
        """Create a person with one Polish name set; returns the new person id."""
        if gender not in ("M", "F", "U"):
            raise EditError("gender must be M, F or U")
        person = self._next_id(1)
        now_ms = int(time.time() * 1000)
        self.db.execute(
            "INSERT INTO individual_main_data (individual_id, privacy_level, gender, last_update, "
            "create_timestamp, guid, is_alive, research_completed, dna_test_results, "
            "delete_flag, token_on_item_id) VALUES (?,0,?,?,?,?,?,0,'',0,NULL)",
            (person, gender, now_ms // 1000, now_ms, uuid.uuid4().hex, 2 if deceased else 3),
        )
        data_set = self.db.execute(
            "INSERT INTO individual_data_set (delete_flag, individual_id, token_on_item_id) "
            "VALUES (0,?,NULL)",
            (person,),
        ).lastrowid
        self.db.execute(
            "INSERT INTO individual_lang_data (individual_data_set_id, data_language, first_name, "
            "last_name, married_surname, aka) VALUES (?,?,?,?,?,?)",
            (data_set, POLISH, first_name, last_name, married_surname, aka),
        )
        self.touched.add(person)
        self.log.append(f"added person {person}: {first_name} {last_name}")
        return person

    def set_deceased(self, person: int, deceased: bool = True) -> None:
        """Mark a person deceased (FTB is_alive 2) or living (3), as FTB's checkbox does."""
        (current,) = self._one(
            "SELECT is_alive FROM individual_main_data WHERE individual_id=? AND delete_flag=0",
            (person,),
        )
        value = 2 if deceased else 3
        if current == value:
            return
        self.db.execute(
            "UPDATE individual_main_data SET is_alive=? WHERE individual_id=?", (value, person)
        )
        self.touched.add(person)
        state = "deceased" if deceased else "living"
        self.log.append(f"person {person}: {state} (is_alive {current} -> {value})")

    def set_gender(self, person: int, gender: str) -> None:
        """Set M, F or U. Refused for a spouse: the family stores husband and wife roles."""
        if gender not in {"M", "F", "U"}:
            raise EditError("gender must be M, F or U")
        (current,) = self._one(
            "SELECT gender FROM individual_main_data WHERE individual_id=? AND delete_flag=0",
            (person,),
        )
        if current == gender:
            return
        spouse = self.db.execute(
            "SELECT family_id FROM family_individual_connection WHERE individual_id=? "
            "AND delete_flag=0 AND individual_role_type IN (2,3)",
            (person,),
        ).fetchone()
        if spouse:
            raise EditError(f"person {person} is a spouse in family {spouse[0]}")
        self.db.execute(
            "UPDATE individual_main_data SET gender=? WHERE individual_id=?", (gender, person)
        )
        self.touched.add(person)
        self.log.append(f"person {person}: gender {current} -> {gender}")

    def _link(self, family: int, person: int, role: int) -> None:
        self.db.execute(
            "INSERT INTO family_individual_connection (delete_flag, create_timestamp, family_id, "
            "individual_id, individual_role_type, child_order_in_family) VALUES (0,?,?,?,?,-1)",
            (int(time.time() * 1000), family, person, role),
        )
        self.touched.add(person)

    def add_family(self, husband: int | None, wife: int | None, status: int = 3) -> int:
        """Create a family (status 3 = married, FTB's usual value); returns the family id."""
        for person in (husband, wife):
            if person is not None:
                self._one("SELECT 1 FROM individual_main_data WHERE individual_id=?", (person,))
        if husband is None and wife is None:
            raise EditError("a family needs at least one spouse")
        family = self._next_id(2)
        self.db.execute(
            "INSERT INTO family_main_data (family_id, status, guid, delete_flag, create_timestamp, "
            "token_on_item_id) VALUES (?,?,?,0,?,NULL)",
            (family, status, uuid.uuid4().hex, int(time.time() * 1000)),
        )
        if husband is not None:
            self._link(family, husband, 2)
        if wife is not None:
            self._link(family, wife, 3)
        self.log.append(f"added family {family}: husband {husband}, wife {wife}")
        return family

    def link_child(self, family: int, person: int) -> None:
        """Add ``person`` as a natural child of ``family``."""
        self._one("SELECT 1 FROM family_main_data WHERE family_id=?", (family,))
        self._one("SELECT 1 FROM individual_main_data WHERE individual_id=?", (person,))
        if self.db.execute(
            "SELECT 1 FROM family_individual_connection WHERE family_id=? AND individual_id=? "
            "AND delete_flag=0",
            (family, person),
        ).fetchone():
            raise EditError(f"person {person} is already linked to family {family}")
        self._link(family, person, 5)
        self.touched.update(person for person, _role in self._spouses(family))
        self.log.append(f"family {family}: child {person} linked")

    def add_family_fact(
        self,
        family: int,
        token: str,
        date: str | None = None,
        place: str | None = None,
        description: str | None = None,
    ) -> int:
        self._one("SELECT 1 FROM family_main_data WHERE family_id=?", (family,))
        fact_id = self._next_id(4)
        self.db.execute(
            "INSERT INTO family_fact_main_data (family_fact_id, family_id, token, fact_type, "
            "spouse_age, sorted_date, lower_bound_search_date, upper_bound_search_date, date, "
            "is_current, privacy_level, guid, place_id, delete_flag, token_on_item_id) "
            "VALUES (?,?,?,'','',?,?,?,'',1,0,?,NULL,0,NULL)",
            (fact_id, family, token, UNDATED, UNDATED, UNDATED, uuid.uuid4().hex),
        )
        if date:
            self.set_date("family", fact_id, date)
        if place:
            self.set_place("family", fact_id, place)
        if description:
            self.set_description("family", fact_id, description)
        self.log.append(f"family {family}: added {token} fact {fact_id}")
        if token == "DIV":  # FTB keeps the two together: a DIV fact and status 5
            self.db.execute("UPDATE family_main_data SET status=5 WHERE family_id=?", (family,))
            self.log.append(f"family {family}: status -> divorced")
        return fact_id

    # -- operations
    def set_date(self, kind: str, fact_id: int, date: str | None) -> None:
        table, key = self._fact_table(kind)
        self._one(f"SELECT 1 FROM {table} WHERE {key}=?", (fact_id,))
        if date:
            blob, s, lo, hi = encode_date(date)
            self.db.execute(
                f"UPDATE {table} SET date=CAST(? AS TEXT), sorted_date=?, "
                f"lower_bound_search_date=?, upper_bound_search_date=? WHERE {key}=?",
                (blob, s, lo, hi, fact_id),
            )
        else:
            self.db.execute(
                f"UPDATE {table} SET date='', sorted_date=?, lower_bound_search_date=?, "
                f"upper_bound_search_date=? WHERE {key}=?",
                (UNDATED, UNDATED, UNDATED, fact_id),
            )
        self.touched.update(self._people_of_fact(kind, fact_id))
        self.log.append(f"{kind} fact {fact_id}: date -> {date or '(none)'}")

    def set_description(self, kind: str, fact_id: int, text: str) -> None:
        table, key = self._fact_table(kind)
        self._one(f"SELECT 1 FROM {table} WHERE {key}=?", (fact_id,))
        lang = f"{kind}_fact_lang_data"
        rows = self.db.execute(
            f"SELECT rowid FROM {lang} WHERE {key}=? AND data_language=?", (fact_id, POLISH)
        ).fetchall()
        if rows:
            self.db.execute(
                f"UPDATE {lang} SET header=? WHERE {key}=? AND data_language=?",
                (text, fact_id, POLISH),
            )
        else:
            self.db.execute(
                f"INSERT INTO {lang} ({key}, data_language, header) VALUES (?,?,?)",
                (fact_id, POLISH, text),
            )
        self.touched.update(self._people_of_fact(kind, fact_id))
        self.log.append(f"{kind} fact {fact_id}: description -> {text}")

    def set_cause(self, fact_id: int, text: str) -> None:
        """Set the Polish cause of death of a DEAT fact."""
        person, token = self._one(
            "SELECT individual_id, token FROM individual_fact_main_data WHERE individual_fact_id=?",
            (fact_id,),
        )
        if token != "DEAT":
            raise EditError(f"individual fact {fact_id} is {token}, not a death")
        cur = self.db.execute(
            "UPDATE individual_fact_lang_data SET cause_of_death=? "
            "WHERE individual_fact_id=? AND data_language=?",
            (text, fact_id, POLISH),
        )
        if cur.rowcount == 0:
            self.db.execute(
                "INSERT INTO individual_fact_lang_data "
                "(individual_fact_id, data_language, cause_of_death) VALUES (?,?,?)",
                (fact_id, POLISH, text),
            )
        self.touched.add(person)
        self.log.append(f"individual fact {fact_id}: cause of death -> {text}")

    def set_event_type(self, fact_id: int, label: str) -> None:
        """Name a custom individual fact: an EVEN fact with the name in ``fact_type``.

        FTB can also use the name itself as the tag and then drops its non-ASCII letters.
        """
        person, token = self._one(
            "SELECT individual_id, token FROM individual_fact_main_data WHERE individual_fact_id=?",
            (fact_id,),
        )
        if re.fullmatch(r"[A-Z_]+", token) and token != "EVEN":
            raise EditError(f"individual fact {fact_id} is {token}, not a custom fact")
        if not 0 < len(label.strip()) <= 100:
            raise EditError("a custom fact name needs 1-100 characters")
        self.db.execute(
            "UPDATE individual_fact_main_data SET token='EVEN', fact_type=? "
            "WHERE individual_fact_id=?",
            (label.strip(), fact_id),
        )
        self.touched.add(person)
        self.log.append(f"individual fact {fact_id}: custom type {label.strip()}")

    def set_place(self, kind: str, fact_id: int, place: str) -> None:
        table, key = self._fact_table(kind)
        place_id = self._one(f"SELECT place_id FROM {table} WHERE {key}=?", (fact_id,))[0]
        if place_id is None:
            place_id = self.db.execute("INSERT INTO places_main_data DEFAULT VALUES").lastrowid
            self.db.execute(f"UPDATE {table} SET place_id=? WHERE {key}=?", (place_id, fact_id))
        shared = self.db.execute(
            "SELECT (SELECT count(*) FROM individual_fact_main_data WHERE place_id=?)"
            " + (SELECT count(*) FROM family_fact_main_data WHERE place_id=?)",
            (place_id, place_id),
        ).fetchone()[0]
        if shared > 1:
            raise EditError(
                f"place {place_id} is shared by {shared} facts; refusing to change all of them"
            )
        if self.db.execute(
            "SELECT 1 FROM places_lang_data WHERE place_id=? AND data_language=?",
            (place_id, POLISH),
        ).fetchone():
            self.db.execute(
                "UPDATE places_lang_data SET place=? WHERE place_id=?", (place, place_id)
            )
        else:
            self.db.execute(
                "UPDATE places_lang_data SET place=? WHERE place_id=?", (place, place_id)
            )
            self.db.execute(
                "INSERT INTO places_lang_data (place_id, data_language, place) VALUES (?,?,?)",
                (place_id, POLISH, place),
            )
        self.touched.update(self._people_of_fact(kind, fact_id))
        self.log.append(f"{kind} fact {fact_id}: place -> {place}")

    def add_individual_fact(
        self,
        person_id: int,
        token: str,
        date: str | None = None,
        place: str | None = None,
        description: str | None = None,
    ) -> int:
        self._one("SELECT 1 FROM individual_main_data WHERE individual_id=?", (person_id,))
        fact_id = self._next_id(3)
        self.db.execute(
            "INSERT INTO individual_fact_main_data (individual_fact_id, individual_id, token, "
            "fact_type, age, sorted_date, lower_bound_search_date, upper_bound_search_date, date, "
            "is_current, privacy_level, guid, place_id, delete_flag, token_on_item_id) "
            "VALUES (?,?,?,'','',?,?,?,'',1,0,?,NULL,0,NULL)",
            (fact_id, person_id, token, UNDATED, UNDATED, UNDATED, uuid.uuid4().hex),
        )
        if date:
            self.set_date("individual", fact_id, date)
        if place:
            self.set_place("individual", fact_id, place)
        if description:
            self.set_description("individual", fact_id, description)
        self.touched.add(person_id)
        self.log.append(f"person {person_id}: added {token} fact {fact_id}")
        return fact_id

    def replace_spouse(self, family_id: int, old_person: int, new_person: int) -> None:
        cur = self.db.execute(
            "UPDATE family_individual_connection SET individual_id=? WHERE family_id=? "
            "AND individual_id=? AND individual_role_type IN (2,3) AND delete_flag=0",
            (new_person, family_id, old_person),
        )
        if cur.rowcount != 1:
            raise EditError(
                f"family {family_id}: expected one spouse link for {old_person}, got {cur.rowcount}"
            )
        self.touched.update({old_person, new_person})
        self.log.append(f"family {family_id}: spouse {old_person} -> {new_person}")

    def unlink_spouse(self, family_id: int, person_id: int) -> None:
        """Remove a wrong spouse link. The person stays, and so does the family with its other
        spouse, children and events; a family is never left without a spouse."""
        links = {
            r[0]: r[1]
            for r in self.db.execute(
                "SELECT individual_id, family_individual_connection_id "
                "FROM family_individual_connection WHERE family_id=? AND delete_flag=0 "
                "AND individual_role_type IN (2,3)",
                (family_id,),
            )
        }
        if person_id not in links:
            raise EditError(f"family {family_id}: {person_id} is not a spouse")
        if len(links) == 1:
            raise EditError(f"family {family_id}: {person_id} is its only spouse")
        self.db.execute(
            "DELETE FROM family_individual_connection WHERE family_individual_connection_id=?",
            (links[person_id],),
        )
        if self._has_table("individual_family_connection_order"):
            self.db.execute(
                "DELETE FROM individual_family_connection_order WHERE family_id=? "
                "AND individual_id=?",
                (family_id, person_id),
            )
        self.touched.update(links)
        self.log.append(f"family {family_id}: spouse {person_id} unlinked")

    def unlink_child(self, family_id: int, person_id: int) -> None:
        """Remove a wrong child link (the person stays, only this parent family is detached)."""
        rows = self.db.execute(
            "SELECT family_individual_connection_id FROM family_individual_connection "
            "WHERE family_id=? AND individual_id=? AND delete_flag=0 "
            "AND individual_role_type NOT IN (2,3)",
            (family_id, person_id),
        ).fetchall()
        if len(rows) != 1:
            raise EditError(
                f"family {family_id}: expected one child link for {person_id}, got {len(rows)}"
            )
        self.db.execute(
            "DELETE FROM family_individual_connection WHERE family_individual_connection_id=?",
            rows[0],
        )
        if self._has_table("individual_family_connection_order"):
            self.db.execute(
                "DELETE FROM individual_family_connection_order WHERE family_id=? "
                "AND individual_id=?",
                (family_id, person_id),
            )
        self.touched.update(
            [person_id]
            + [
                r[0]
                for r in self.db.execute(
                    "SELECT individual_id FROM family_individual_connection WHERE family_id=? "
                    "AND delete_flag=0 AND individual_role_type IN (2,3)",
                    (family_id,),
                )
            ]
        )
        self.log.append(f"family {family_id}: child {person_id} unlinked")

    NAME_FIELDS = ("first_name", "last_name", "married_surname", "former_name", "aka", "nickname")

    def _name_sets(self, person: int) -> list[int]:
        return [
            r[0]
            for r in self.db.execute(
                "SELECT individual_data_set_id FROM individual_data_set "
                "WHERE individual_id=? AND delete_flag=0 ORDER BY individual_data_set_id",
                (person,),
            )
        ]

    def set_name(
        self, person: int, data_set: int | None = None, *, language: int = POLISH, **fields: str
    ) -> None:
        """Set name fields on one name set of ``person`` (default: the main set, which FTB
        shows as the name) in its ``language`` row. A row in another language changes only
        where it held the same text as that row, so a distinct translation or spelling
        (``Kafkova`` next to ``Kafková``) is kept."""
        unknown = set(fields) - set(self.NAME_FIELDS)
        if unknown or not fields:
            raise EditError(f"name fields must be among {', '.join(self.NAME_FIELDS)}")
        sets = self._name_sets(person)
        if not sets:
            raise EditError(f"person {person} has no name set")
        data_set = sets[0] if data_set is None else data_set
        if data_set not in sets:
            raise EditError(f"name set {data_set} does not belong to person {person}")
        names = list(fields)
        rows = self.db.execute(
            f"SELECT individual_lang_data_id, data_language, {', '.join(names)} "
            "FROM individual_lang_data WHERE individual_data_set_id=?",
            (data_set,),
        ).fetchall()
        main = next((r for r in rows if r[1] == language), None)
        if main is None:
            raise EditError(f"name set {data_set} has no row in language {language}")
        for row in rows:
            changes = {
                name: fields[name]
                for i, name in enumerate(names)
                if row is main or (row[2 + i] or "") == (main[2 + i] or "")
            }
            if changes:
                self.db.execute(
                    f"UPDATE individual_lang_data SET {', '.join(f'{n}=?' for n in changes)} "
                    "WHERE individual_lang_data_id=?",
                    (*changes.values(), row[0]),
                )
        self.touched.add(person)
        shown = ", ".join(f"{name}={value!r}" for name, value in fields.items())
        label = "" if language == POLISH else f" (language {language})"
        self.log.append(f"person {person}: name set {data_set}{label}: {shown}")

    def remove_name_set(self, person: int, data_set: int) -> None:
        """Delete an alternate name set; the main set and sets with sources, notes or media
        stay."""
        sets = self._name_sets(person)
        if data_set not in sets:
            raise EditError(f"name set {data_set} does not belong to person {person}")
        if data_set == sets[0]:
            raise EditError(f"name set {data_set} is the main name of person {person}")
        if self._has_refs(
            self._tokens("individual_data_set", "individual_data_set_id", data_set, 5)
        ):
            raise EditError(f"name set {data_set} has sources, notes or media attached")
        label = " / ".join(f"{r[1]} {r[2]}".strip() for r in self._name_rows(data_set))
        self.db.execute(
            "DELETE FROM individual_data_set WHERE individual_data_set_id=?", (data_set,)
        )
        self.touched.add(person)
        self.log.append(f"person {person}: alternate name {data_set} removed ({label})")

    def attach_image(self, kind: str, fact_id: int, image_path: Path, title: str) -> int:
        """Attach a JPEG to a fact the way FTB 8 does (media item, thumbnails, connection).

        Files land in the project's Photos folder as P<id>_<w>_<h>.jpg plus 256/128 px
        thumbnails P<id>_AUX_<w>_<h>.jpg; they are written on commit.
        """
        table, key = self._fact_table(kind)
        token = self._one(f"SELECT token_on_item_id FROM {table} WHERE {key}=?", (fact_id,))[0]
        item_type = 3 if kind == "individual" else 4
        if token is None:
            token = self._next_id(20)
            self.db.execute(
                "INSERT INTO token_on_item (token_on_item_id, entity_id, item_type) VALUES (?,?,?)",
                (token, fact_id, item_type),
            )
            self.db.execute(
                f"UPDATE {table} SET token_on_item_id=? WHERE {key}=?", (token, fact_id)
            )
        data = Path(image_path).read_bytes()
        with Image.open(image_path) as source:
            image = source.convert("RGB")
        if not data.startswith(b"\xff\xd8"):
            raise EditError(f"{image_path} is not a JPEG")
        media_id = self._next_id(5)
        place_id = self.db.execute("INSERT INTO places_main_data DEFAULT VALUES").lastrowid
        self.db.execute(
            "INSERT INTO media_item_main_data (media_item_id, place_id, guid, date, sorted_date, "
            "lower_bound_search_date, upper_bound_search_date, item_type, import_url, "
            "is_privatized, is_scanned_document, is_hide_face_detection, file_size, file_crc, "
            "is_deleted_online, "
            "pending_download, file, parent_photo_id, photo_file_last_modified, "
            "reverse_photo_file_last_modified, photo_file_id, delete_flag, token_on_item_id) "
            "VALUES (?,?,?,'',?,?,?,1,'',0,0,0,?,?,0,0,'',0,0,0,-1,0,NULL)",
            (
                media_id,
                place_id,
                uuid.uuid4().hex,
                UNDATED,
                UNDATED,
                UNDATED,
                len(data),
                zlib.crc32(data) ^ 0xFFFFFFFF,
            ),
        )
        self.db.execute(
            "INSERT INTO media_item_lang_data (media_item_id, data_language, title, description) "
            "VALUES (?,0,?,'')",
            (media_id, title),
        )
        photos = self.project.parent.parent / "Photos"
        w, h = image.size
        self._files.append((data, photos / f"P{media_id}_{w}_{h}.jpg"))
        self.db.execute(
            "INSERT INTO media_item_auxiliary_images (media_item_id, width, height, extension, "
            "item_type) VALUES (?,?,?,'jpg',1)",
            (media_id, w, h),
        )
        for side in (256, 128):
            scale = side / max(w, h)
            thumb = image.resize((max(1, round(w * scale)), max(1, round(h * scale))))
            tw, th = thumb.size
            self._files.append((thumb, photos / f"P{media_id}_AUX_{tw}_{th}.jpg"))
            self.db.execute(
                "INSERT INTO media_item_auxiliary_images (media_item_id, width, height, extension, "
                "item_type) VALUES (?,?,?,'jpg',1)",
                (media_id, tw, th),
            )
        self.db.execute(
            "INSERT INTO media_item_to_item_connection (media_item_id, guid, delete_flag, "
            "token_entity_id, token_item_type, external_token_on_item_id) VALUES (?,?,0,?,?,?)",
            (media_id, uuid.uuid4().hex, fact_id, item_type, token),
        )
        self.touched.update(self._people_of_fact(kind, fact_id))
        self.log.append(f"{kind} fact {fact_id}: attached media {media_id} '{title}'")
        return media_id

    def _media_links(self, media_id: int) -> list[tuple[int, int | None]]:
        """Active (connection id, target token) links of a media item."""
        self._one(
            "SELECT 1 FROM media_item_main_data WHERE media_item_id=? AND delete_flag=0",
            (media_id,),
        )
        return self.db.execute(
            "SELECT media_item_to_item_connection_id, external_token_on_item_id "
            "FROM media_item_to_item_connection WHERE media_item_id=? AND delete_flag=0",
            (media_id,),
        ).fetchall()

    def link_media(self, media_id: int, kind: str, target_id: int) -> None:
        """Also show an existing scan or photo on a person, family or fact; its other links
        stay."""
        links = self._media_links(media_id)
        token, owners = self._citation_target(kind, target_id)
        if any(linked == token for _, linked in links):
            raise EditError(f"media {media_id} is already on {kind} {target_id}")
        self.db.execute(
            "INSERT INTO media_item_to_item_connection (media_item_id, guid, delete_flag, "
            "token_entity_id, token_item_type, external_token_on_item_id) VALUES (?,?,0,?,?,?)",
            (
                media_id,
                uuid.uuid4().hex,
                target_id,
                self.CITATION_KINDS.index(kind) + 1,
                token,
            ),
        )
        self.touched.update(owners)
        self.log.append(f"media {media_id}: linked to {kind} {target_id}")

    def unlink_media(
        self, media_id: int, kind: str, target_id: int, *, allow_last: bool = False
    ) -> None:
        """Remove one wrong link of a scan or photo with FTB's soft delete. The last link goes
        only with ``allow_last``: the item then stays in the photo library, on nobody."""
        links = self._media_links(media_id)
        token, owners = self._citation_target(kind, target_id)
        wrong = [connection for connection, linked in links if linked == token]
        if not wrong:
            raise EditError(f"media {media_id} is not on {kind} {target_id}")
        if len(wrong) == len(links) and not allow_last:
            raise EditError(f"{kind} {target_id} is the only link of media {media_id}")
        self.db.executemany(
            "UPDATE media_item_to_item_connection SET delete_flag=1 "
            "WHERE media_item_to_item_connection_id=?",
            [(connection,) for connection in wrong],
        )
        self.touched.update(owners)
        self.log.append(f"media {media_id}: unlinked from {kind} {target_id}")

    def set_media_title(self, media_id: int, title: str) -> None:
        """Rename a scan or photo in every language row; the file keeps its name."""
        if not title.strip():
            raise EditError("media title must not be empty")
        links = self._media_links(media_id)
        updated = self.db.execute(
            "UPDATE media_item_lang_data SET title=? WHERE media_item_id=?", (title, media_id)
        ).rowcount
        if not updated:
            self.db.execute(
                "INSERT INTO media_item_lang_data (media_item_id, data_language, title, "
                "description) VALUES (?,0,?,'')",
                (media_id, title),
            )
        for _, token in links:
            self.touched.update(self._citation_owners(token))
        self.log.append(f"media {media_id}: title -> {title}")

    # -- sources, repositories and citations
    SOURCE_FIELDS = ("title", "author", "publisher", "abbreviation", "text", "type")
    CITATION_KINDS = ("person", "family", "individual_fact", "family_fact")

    def _require_repository_tables(self) -> None:
        """Raise a readable error when the tree lacks the repository tables."""
        if not (
            self._has_table("repository_main_data") and self._has_table("repository_lang_data")
        ):
            raise EditError("this tree has no repository tables")

    def add_repository(
        self,
        name: str,
        *,
        address: str = "",
        website: str = "",
        email: str = "",
        phone: str = "",
    ) -> int:
        """Create a repository with one Polish name/address row; returns its id.

        FTB's repository INSERT writes ``phone`` into ``phone1`` and a GUID. The id comes
        from counter 18, as in FTB (an unset counter starts at 1).
        """
        self._require_repository_tables()
        repository_id = self._next_id(18)
        self.db.execute(
            "INSERT INTO repository_main_data (repository_id, phone1, phone2, fax, email, "
            "website, delete_flag, guid, token_on_item_id) VALUES (?,?,'','',?,?,0,?,NULL)",
            (repository_id, phone, email, website, uuid.uuid4().hex),
        )
        self.db.execute(
            "INSERT INTO repository_lang_data (repository_id, data_language, name, address) "
            "VALUES (?,?,?,?)",
            (repository_id, POLISH, name, address),
        )
        self.log.append(f"added repository {repository_id}: {name}")
        return repository_id

    def add_source(
        self,
        title: str,
        *,
        author: str = "",
        publisher: str = "",
        abbreviation: str = "",
        text: str = "",
        type: str = "",
        repository_id: int | None = None,
    ) -> int:
        """Create a source with its FTB token and one Polish language row; returns its id."""
        self._require_repository_tables()
        if (
            repository_id is not None
            and self.db.execute(
                "SELECT 1 FROM repository_main_data WHERE repository_id=?", (repository_id,)
            ).fetchone()
            is None
        ):
            raise EditError(f"repository {repository_id} not found")
        source_id = self._next_id(8)
        token = self._next_id(20)
        now_ms = int(time.time() * 1000)
        self.db.execute(
            "INSERT INTO token_on_item (token_on_item_id, entity_id, item_type) VALUES (?,?,8)",
            (token, source_id),
        )
        self.db.execute(
            "INSERT INTO source_main_data (source_id, create_timestamp, delete_flag, "
            "token_on_item_id, repository_id) VALUES (?,?,0,?,?)",
            (source_id, now_ms, token, repository_id),
        )
        self.db.execute(
            "INSERT INTO source_lang_data (source_id, data_language, title, abbreviation, "
            "author, publisher, agency, text, type, media) VALUES (?,?,?,?,?,?,'',?,?,'')",
            (source_id, POLISH, title, abbreviation, author, publisher, text, type),
        )
        label = f" (repository {repository_id})" if repository_id is not None else ""
        self.log.append(f"added source {source_id}: {title}{label}")
        return source_id

    def set_source(self, source_id: int, *, language: int = POLISH, **fields: str) -> None:
        """Set source text fields in one language row; a row in another language changes
        only where it held the same text as that row (like ``set_name``)."""
        unknown = set(fields) - set(self.SOURCE_FIELDS)
        if unknown or not fields:
            raise EditError(f"source fields must be among {', '.join(self.SOURCE_FIELDS)}")
        self._one("SELECT 1 FROM source_main_data WHERE source_id=?", (source_id,))
        names = list(fields)
        rows = self.db.execute(
            f"SELECT source_lang_data_id, data_language, {', '.join(names)} "
            "FROM source_lang_data WHERE source_id=?",
            (source_id,),
        ).fetchall()
        main = next((r for r in rows if r[1] == language), None)
        if main is None:
            raise EditError(f"source {source_id} has no row in language {language}")
        for row in rows:
            changes = {
                name: fields[name]
                for i, name in enumerate(names)
                if row is main or (row[2 + i] or "") == (main[2 + i] or "")
            }
            if changes:
                self.db.execute(
                    f"UPDATE source_lang_data SET {', '.join(f'{n}=?' for n in changes)} "
                    "WHERE source_lang_data_id=?",
                    (*changes.values(), row[0]),
                )
        shown = ", ".join(f"{name}={value!r}" for name, value in fields.items())
        label = "" if language == POLISH else f" (language {language})"
        self.log.append(f"source {source_id}{label}: {shown}")

    def add_citation(
        self,
        source_id: int,
        kind: str,
        target_id: int,
        *,
        page: str = "",
        description: str = "",
        confidence: int | None = None,
    ) -> int:
        """Cite ``source_id`` on a person, family, individual fact or family fact.

        ``confidence`` is FTB's 0-4 scale (0 not specified, 3 secondary evidence, 4 direct
        and primary evidence; the schema also allows -1) and defaults to 4, the
        direct/primary record level of FTB's citation editor.
        """
        if kind not in self.CITATION_KINDS:
            raise EditError(f"kind must be one of {', '.join(self.CITATION_KINDS)}")
        if confidence is not None and (
            isinstance(confidence, bool)
            or not isinstance(confidence, int)
            or not -1 <= confidence <= 4
        ):
            raise EditError("confidence must be an integer from -1 to 4")
        if (
            self.db.execute(
                "SELECT 1 FROM source_main_data WHERE source_id=?", (source_id,)
            ).fetchone()
            is None
        ):
            raise EditError(f"source {source_id} not found")
        token, owners = self._citation_target(kind, target_id)
        citation_id = self._next_id(7)
        used_confidence = 4 if confidence is None else confidence
        self.db.execute(
            "INSERT INTO citation_main_data (citation_id, page, confidence, event_type, "
            "event_role, date, sorted_date, lower_bound_search_date, upper_bound_search_date, "
            "delete_flag, source_id, token_on_item_id, external_token_on_item_id) "
            "VALUES (?,?,?,'','','',?,?,?,0,?,NULL,?)",
            (
                citation_id,
                page,
                used_confidence,
                UNDATED,
                UNDATED,
                UNDATED,
                source_id,
                token,
            ),
        )
        if description:
            self.db.execute(
                "INSERT INTO citation_lang_data (citation_id, data_language, description) "
                "VALUES (?,?,?)",
                (citation_id, POLISH, description),
            )
        self.touched.update(owners)
        self.log.append(f"{kind} {target_id}: added citation {citation_id} from source {source_id}")
        return citation_id

    def set_citation(
        self,
        citation_id: int,
        *,
        page: str | None = None,
        description: str | None = None,
        confidence: int | None = None,
    ) -> None:
        """Change a citation's page, Polish description or confidence; the source and the
        cited record stay. A description is written to the Polish row (created if missing)."""
        if page is None and description is None and confidence is None:
            raise EditError("give at least one of page, description, confidence")
        if confidence is not None and (
            isinstance(confidence, bool)
            or not isinstance(confidence, int)
            or not -1 <= confidence <= 4
        ):
            raise EditError("confidence must be an integer from -1 to 4")
        (token,) = self._one(
            "SELECT external_token_on_item_id FROM citation_main_data "
            "WHERE citation_id=? AND delete_flag=0",
            (citation_id,),
        )
        changes: dict[str, object] = {}
        if page is not None:
            changes["page"] = page
        if confidence is not None:
            changes["confidence"] = confidence
        if changes:
            self.db.execute(
                f"UPDATE citation_main_data SET {', '.join(f'{n}=?' for n in changes)} "
                "WHERE citation_id=?",
                (*changes.values(), citation_id),
            )
        if description is not None:
            updated = self.db.execute(
                "UPDATE citation_lang_data SET description=? "
                "WHERE citation_id=? AND data_language=?",
                (description, citation_id, POLISH),
            ).rowcount
            if not updated:
                self.db.execute(
                    "INSERT INTO citation_lang_data (citation_id, data_language, description) "
                    "VALUES (?,?,?)",
                    (citation_id, POLISH, description),
                )
            changes["description"] = description
        self.touched.update(self._citation_owners(token))
        shown = ", ".join(f"{name}={value!r}" for name, value in changes.items())
        self.log.append(f"citation {citation_id}: {shown}")

    def _citation_owners(self, token: int | None) -> list[int]:
        """People whose record, family or fact holds ``token`` (the citation's owner)."""
        if token is None:
            return []
        row = self.db.execute(
            "SELECT individual_id FROM individual_main_data WHERE token_on_item_id=?", (token,)
        ).fetchone()
        if row:
            return [row[0]]
        row = self.db.execute(
            "SELECT individual_fact_id FROM individual_fact_main_data WHERE token_on_item_id=?",
            (token,),
        ).fetchone()
        if row:
            return self._people_of_fact("individual", row[0])
        row = self.db.execute(
            "SELECT family_fact_id FROM family_fact_main_data WHERE token_on_item_id=?", (token,)
        ).fetchone()
        if row:
            return self._people_of_fact("family", row[0])
        row = self.db.execute(
            "SELECT family_id FROM family_main_data WHERE token_on_item_id=?", (token,)
        ).fetchone()
        if row is None:
            return []
        return [
            r[0]
            for r in self.db.execute(
                "SELECT individual_id FROM family_individual_connection WHERE family_id=? "
                "AND delete_flag=0 AND individual_role_type IN (2,3)",
                (row[0],),
            )
        ]

    def _citation_target(self, kind: str, target_id: int) -> tuple[int, list[int]]:
        """Main-row token of a person, family or fact (created if missing) and its people."""
        if kind not in self.CITATION_KINDS:
            raise EditError(f"kind must be one of {', '.join(self.CITATION_KINDS)}")
        if kind == "person":
            table, key, item_type = "individual_main_data", "individual_id", 1
        elif kind == "family":
            table, key, item_type = "family_main_data", "family_id", 2
        elif kind == "individual_fact":
            table, key, item_type = "individual_fact_main_data", "individual_fact_id", 3
        else:
            table, key, item_type = "family_fact_main_data", "family_fact_id", 4
        row = self.db.execute(
            f"SELECT token_on_item_id FROM {table} WHERE {key}=? AND delete_flag=0", (target_id,)
        ).fetchone()
        if row is None:
            raise EditError(f"{kind} {target_id} not found")
        token = row[0]
        if token is None:
            token = self._main_token(table, key, target_id, item_type)
        if kind == "person":
            owners = [target_id]
        elif kind == "family":
            owners = [
                r[0]
                for r in self.db.execute(
                    "SELECT individual_id FROM family_individual_connection WHERE family_id=? "
                    "AND delete_flag=0 AND individual_role_type IN (2,3)",
                    (target_id,),
                )
            ]
        elif kind == "individual_fact":
            owners = self._people_of_fact("individual", target_id)
        else:
            owners = self._people_of_fact("family", target_id)
        return token, owners

    def add_note(self, kind: str, target_id: int, text: str, *, private: bool = False) -> int:
        """Attach a new Polish note to a person, family or fact, as FTB's Notes tab does.

        ``text`` is plain: a blank line starts a paragraph and web addresses become links.
        """
        if not text.strip():
            raise EditError("a note needs text")
        token, owners = self._citation_target(kind, target_id)
        note_id = self._next_id(9)
        self.db.execute(
            "INSERT INTO note_main_data (note_id, guid, special_note_key, privacy_level, "
            "delete_flag, token_on_item_id) VALUES (?,?,'',?,0,NULL)",
            (note_id, uuid.uuid4().hex, int(private)),
        )
        self.db.execute(
            "INSERT INTO note_lang_data (note_id, data_language, note_text) VALUES (?,?,?)",
            (note_id, POLISH, _note_html(text)),
        )
        self.db.execute(
            "INSERT INTO note_to_item_connection (note_id, delete_flag, external_token_on_item_id) "
            "VALUES (?,0,?)",
            (note_id, token),
        )
        self.touched.update(owners)
        self.log.append(f"{kind} {target_id}: added note {note_id}: {text.strip()}")
        return note_id

    def edit_note(self, note_id: int, find: str, replace: str) -> None:
        """Replace ``find``, which must occur exactly once, in a note; its markup stays."""
        if not find or find == replace:
            raise EditError("edit_note needs a text to find and a different replacement")
        self._one("SELECT 1 FROM note_main_data WHERE note_id=? AND delete_flag=0", (note_id,))
        rows = self.db.execute(
            "SELECT note_lang_data_id, note_text FROM note_lang_data WHERE note_id=?", (note_id,)
        ).fetchall()
        # FTB's editor stores some letters as entities (&oacute;), synced notes as plain text;
        # a text without such letters is one form, not two
        forms = {find: replace, _note_entities(find): _note_entities(replace)}
        hits = [
            (row_id, text, old, new)
            for row_id, text in rows
            for old, new in forms.items()
            for _ in range(text.count(old))
        ]
        if len(hits) != 1:
            raise EditError(f"note {note_id}: {find!r} occurs {len(hits)} times, expected once")
        row_id, text, old, new = hits[0]
        self.db.execute(
            "UPDATE note_lang_data SET note_text=? WHERE note_lang_data_id=?",
            (text.replace(old, new), row_id),
        )
        for (token,) in self.db.execute(
            "SELECT external_token_on_item_id FROM note_to_item_connection "
            "WHERE note_id=? AND delete_flag=0",
            (note_id,),
        ).fetchall():
            self.touched.update(self._citation_owners(token))
        self.log.append(f"note {note_id}: {find!r} -> {replace!r}")

    def move_citation(self, citation_id: int, kind: str, target_id: int) -> None:
        """Re-attach a citation to another person, family or fact; its source, page and
        description stay. Old and new owners are stamped so the change publishes."""
        (old_token,) = self._one(
            "SELECT external_token_on_item_id FROM citation_main_data "
            "WHERE citation_id=? AND delete_flag=0",
            (citation_id,),
        )
        token, owners = self._citation_target(kind, target_id)
        if token == old_token:
            raise EditError(f"citation {citation_id} is already on {kind} {target_id}")
        old_owners = self._citation_owners(old_token)
        self.db.execute(
            "UPDATE citation_main_data SET external_token_on_item_id=? WHERE citation_id=?",
            (token, citation_id),
        )
        self.touched.update(old_owners)
        self.touched.update(owners)
        self.log.append(f"citation {citation_id}: moved to {kind} {target_id}")

    def merge_sources(self, keep: int, drop: int) -> None:
        """Merge source ``drop`` into ``keep`` when drop adds no text keep lacks; delete drop.

        Every non-empty field of drop's language rows must equal keep's or be contained in
        it. All citations and any notes/media on drop's token move to keep first; drop is
        deleted only after nothing is left pointing at it.
        """
        if keep == drop:
            raise EditError("keep and drop are the same source")
        for source_id in (keep, drop):
            if (
                self.db.execute(
                    "SELECT 1 FROM source_main_data WHERE source_id=?", (source_id,)
                ).fetchone()
                is None
            ):
                raise EditError(f"source {source_id} not found")
        lang_fields = (
            "title",
            "abbreviation",
            "author",
            "publisher",
            "agency",
            "text",
            "type",
            "media",
        )
        columns = ", ".join(lang_fields)
        keep_lang = {
            r[0]: r[1:]
            for r in self.db.execute(
                f"SELECT data_language, {columns} FROM source_lang_data WHERE source_id=?",
                (keep,),
            )
        }
        drop_lang = self.db.execute(
            f"SELECT data_language, {columns} FROM source_lang_data WHERE source_id=?", (drop,)
        ).fetchall()
        conflicts: list[str] = []
        for language, *drop_values in drop_lang:
            keep_values = keep_lang.get(language)
            for i, name in enumerate(lang_fields):
                drop_text = drop_values[i] or ""
                if not drop_text:
                    continue
                keep_text = (keep_values[i] if keep_values else "") or ""
                if drop_text not in keep_text:
                    conflicts.append(name)
        if conflicts:
            names = ", ".join(dict.fromkeys(conflicts))
            raise EditError(f"source {drop} has fields not in source {keep}: {names}")
        self._require_repository_tables()
        moved = self.db.execute(
            "UPDATE citation_main_data SET source_id=? WHERE source_id=?", (keep, drop)
        ).rowcount
        tokens = self._tokens("source_main_data", "source_id", drop, 8)
        notes = media = 0
        if tokens and self._has_refs(tokens):
            target = self._main_token("source_main_data", "source_id", keep, 8)
            refs = self._move_refs(tokens, target, keep, 8)
            moved += refs["citations"]
            notes, media = refs["notes"], refs["media"]
        self.db.execute("DELETE FROM source_lang_data WHERE source_id=?", (drop,))
        self.db.execute("DELETE FROM source_main_data WHERE source_id=?", (drop,))
        for token in tokens:
            if not self._token_used(token):
                self.db.execute("DELETE FROM token_on_item WHERE token_on_item_id=?", (token,))
        self.log.append(
            f"source {drop} merged into {keep}: {moved} citations, {notes} notes, "
            f"{media} media moved"
        )

    def delete_source(self, source_id: int) -> None:
        """Delete an unused source and its token; refuse when citations, notes or media use it."""
        if (
            self.db.execute(
                "SELECT 1 FROM source_main_data WHERE source_id=?", (source_id,)
            ).fetchone()
            is None
        ):
            raise EditError(f"source {source_id} not found")
        cited = self.db.execute(
            "SELECT count(*) FROM citation_main_data WHERE source_id=?", (source_id,)
        ).fetchone()[0]
        if cited:
            raise EditError(f"source {source_id} is used by {cited} citations")
        tokens = self._tokens("source_main_data", "source_id", source_id, 8)
        if tokens and self._has_refs(tokens):
            raise EditError(f"source {source_id} has notes or media attached")
        self._require_repository_tables()
        title_row = self.db.execute(
            "SELECT title FROM source_lang_data WHERE source_id=? AND data_language=?",
            (source_id, POLISH),
        ).fetchone()
        if title_row is None:
            title_row = self.db.execute(
                "SELECT title FROM source_lang_data WHERE source_id=? LIMIT 1", (source_id,)
            ).fetchone()
        title = title_row[0] if title_row else ""
        self.db.execute("DELETE FROM source_lang_data WHERE source_id=?", (source_id,))
        self.db.execute("DELETE FROM source_main_data WHERE source_id=?", (source_id,))
        for token in tokens:
            if not self._token_used(token):
                self.db.execute("DELETE FROM token_on_item WHERE token_on_item_id=?", (token,))
        self.log.append(f"source {source_id} deleted: {title}")

    # -- merging duplicate people
    def _has_table(self, name: str) -> bool:
        return bool(
            self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
            ).fetchone()
        )

    def _tokens(self, main_table: str, key: str, entity: int, item_type: int) -> set[int]:
        """Every token an entity owns: the id in its main row plus rows naming it.

        The main-row token can carry a temporary (negative) entity id written by an import or
        sync, so both sources are needed to find all citations, notes and media of an entity.
        """
        tokens = {
            r[0]
            for r in self.db.execute(
                "SELECT token_on_item_id FROM token_on_item WHERE entity_id=? AND item_type=?",
                (entity, item_type),
            )
        }
        row = self.db.execute(
            f"SELECT token_on_item_id FROM {main_table} WHERE {key}=?", (entity,)
        ).fetchone()
        if row and row[0] is not None:
            tokens.add(row[0])
        return tokens

    def _main_token(self, main_table: str, key: str, entity: int, item_type: int) -> int:
        """The token stored in an entity's main row, created when missing."""
        token = self._one(f"SELECT token_on_item_id FROM {main_table} WHERE {key}=?", (entity,))[0]
        if token is None:
            token = self._next_id(20)
            self.db.execute(
                "INSERT INTO token_on_item (token_on_item_id, entity_id, item_type) VALUES (?,?,?)",
                (token, entity, item_type),
            )
            self.db.execute(
                f"UPDATE {main_table} SET token_on_item_id=? WHERE {key}=?", (token, entity)
            )
        return token

    def _move_refs(self, tokens: set[int], target: int, entity: int, item_type: int) -> dict:
        """Point citations, notes and media connections of ``tokens`` at ``target``."""
        moved = {"citations": 0, "notes": 0, "media": 0}
        for token in tokens - {target}:
            moved["citations"] += self.db.execute(
                "UPDATE citation_main_data SET external_token_on_item_id=? "
                "WHERE external_token_on_item_id=?",
                (target, token),
            ).rowcount
            moved["notes"] += self.db.execute(
                "UPDATE note_to_item_connection SET external_token_on_item_id=? "
                "WHERE external_token_on_item_id=?",
                (target, token),
            ).rowcount
            moved["media"] += self.db.execute(
                "UPDATE media_item_to_item_connection SET external_token_on_item_id=?, "
                "token_entity_id=?, token_item_type=? WHERE external_token_on_item_id=?",
                (target, entity, item_type, token),
            ).rowcount
        return moved

    def _has_refs(self, tokens: set[int]) -> bool:
        for token in tokens:
            for table in (
                "citation_main_data",
                "note_to_item_connection",
                "media_item_to_item_connection",
            ):
                if self.db.execute(
                    f"SELECT 1 FROM {table} WHERE external_token_on_item_id=? LIMIT 1", (token,)
                ).fetchone():
                    return True
        return False

    def _token_used(self, token: int) -> bool:
        """True when any main, citation or connection row still points at ``token``."""
        places = (
            ("individual_main_data", "token_on_item_id"),
            ("individual_data_set", "token_on_item_id"),
            ("individual_fact_main_data", "token_on_item_id"),
            ("family_main_data", "token_on_item_id"),
            ("family_fact_main_data", "token_on_item_id"),
            ("media_item_main_data", "token_on_item_id"),
            ("note_main_data", "token_on_item_id"),
            ("source_main_data", "token_on_item_id"),
            ("citation_main_data", "token_on_item_id"),
            ("citation_main_data", "external_token_on_item_id"),
            ("media_item_to_item_connection", "external_token_on_item_id"),
            ("note_to_item_connection", "external_token_on_item_id"),
        )
        for table, column in places:
            if (
                self._has_table(table)
                and self.db.execute(
                    f"SELECT 1 FROM {table} WHERE {column}=? LIMIT 1", (token,)
                ).fetchone()
            ):
                return True
        return False

    def _fact_cols(self, kind: str) -> tuple[str, str, str, str, int]:
        """Main table, key, age column, cause-of-death column (or '') and token item type."""
        if kind == "individual":
            return "individual_fact_main_data", "individual_fact_id", "age", "cause_of_death", 3
        if kind == "family":
            return "family_fact_main_data", "family_fact_id", "spouse_age", "", 4
        raise EditError("kind must be individual or family")

    def _fact_state(self, fact_id: int, kind: str = "individual") -> dict:
        table, key, age_col, cause_col, _ = self._fact_cols(kind)
        row = self._one(
            f"SELECT token, fact_type, {age_col}, CAST(date AS BLOB), place_id FROM {table} "
            f"WHERE {key}=?",
            (fact_id,),
        )
        places = (
            {
                lang: (text or "").strip()
                for lang, text in self.db.execute(
                    "SELECT data_language, CAST(place AS BLOB) FROM places_lang_data "
                    "WHERE place_id=?",
                    (row[4],),
                )
            }
            if row[4] is not None
            else {}
        )
        cause = f"CAST({cause_col} AS BLOB)" if cause_col else "NULL"
        langs = {
            lang: (header or b"", cause_value or b"")
            for lang, header, cause_value in self.db.execute(
                f"SELECT data_language, CAST(header AS BLOB), {cause} "
                f"FROM {kind}_fact_lang_data WHERE {key}=?",
                (fact_id,),
            )
        }
        return {
            "token": row[0],
            # FTB writes fact_type either '' or the tag itself for standard events
            "type": "" if (row[1] or "") == row[0] else row[1] or "",
            "age": row[2] or "",
            "date": row[3] or b"",
            "place_id": row[4],
            "places": {k: v for k, v in places.items() if v},
            "langs": langs,
        }

    def _release_place(self, place_id: int | None) -> None:
        """Delete a place row nothing uses any more. A row still used elsewhere stays: its
        foreign keys would silently clear the place of every fact sharing it."""
        if place_id is None:
            return
        used = sum(
            self.db.execute(
                f"SELECT count(*) FROM {table} WHERE place_id=?", (place_id,)
            ).fetchone()[0]
            for table in (
                "individual_fact_main_data",
                "family_fact_main_data",
                "media_item_main_data",
            )
            if self._has_table(table)
        )
        if not used:
            self.db.execute("DELETE FROM places_main_data WHERE place_id=?", (place_id,))

    @staticmethod
    def _merge_texts(k: dict, d: dict) -> dict[int, tuple[bytes, bytes]] | None:
        """Description and cause of death per language of two records of one fact.

        A drop text already contained in the kept one is not repeated, otherwise the two are
        joined with '|'. None when two RESI descriptions differ: they are protobuf, not text.
        """
        merged: dict[int, tuple[bytes, bytes]] = {}
        for lang, (dh, dc) in d["langs"].items():
            kh, kc = k["langs"].get(lang, (b"", b""))
            parts = []
            for kv, dv in ((kh, dh), (kc, dc)):
                if not dv or dv in kv:
                    parts.append(kv)
                elif not kv:
                    parts.append(dv)
                elif k["token"] == "RESI":
                    return None
                else:
                    parts.append(kv + b"|" + dv)
            merged[lang] = (parts[0], parts[1])
        return merged

    def _copy_date(self, kind: str, source: int, target: int) -> None:
        table, key, *_ = self._fact_cols(kind)
        self.db.execute(
            f"UPDATE {table} SET date=(SELECT date FROM {table} WHERE {key}=?), "
            f"sorted_date=(SELECT sorted_date FROM {table} WHERE {key}=?), "
            f"lower_bound_search_date=(SELECT lower_bound_search_date FROM {table} "
            f"WHERE {key}=?), upper_bound_search_date=(SELECT upper_bound_search_date "
            f"FROM {table} WHERE {key}=?) WHERE {key}=?",
            (source, source, source, source, target),
        )

    def _fold_fact(
        self,
        kind: str,
        keep_fact: int,
        drop_fact: int,
        k: dict,
        d: dict,
        merged: dict[int, tuple[bytes, bytes]],
        *,
        take_place: bool,
    ) -> dict:
        """Write ``merged`` texts into ``keep_fact``, give it the drop fact's age (and place,
        when ``take_place`` and it has none), move the drop fact's citations, notes and media
        to it and delete ``drop_fact``. Returns the moved reference counts."""
        table, key, age_col, cause_col, item_type = self._fact_cols(kind)
        lang_table = f"{kind}_fact_lang_data"
        for lang, (header, cause) in merged.items():
            if lang in k["langs"]:
                self.db.execute(
                    f"UPDATE {lang_table} SET header=CAST(? AS TEXT) "
                    f"WHERE {key}=? AND data_language=?",
                    (header, keep_fact, lang),
                )
            else:
                self.db.execute(
                    f"INSERT INTO {lang_table} ({key}, data_language, header) "
                    "VALUES (?,?,CAST(? AS TEXT))",
                    (keep_fact, lang, header),
                )
            if cause_col:
                self.db.execute(
                    f"UPDATE {lang_table} SET {cause_col}=CAST(? AS TEXT) "
                    f"WHERE {key}=? AND data_language=?",
                    (cause, keep_fact, lang),
                )
        if d["age"] and not k["age"]:
            self.db.execute(f"UPDATE {table} SET {age_col}=? WHERE {key}=?", (d["age"], keep_fact))
        drop_place = d["place_id"]
        if take_place and d["places"] and not k["places"]:
            # hand the drop fact's place row to the keep fact
            self.db.execute(f"UPDATE {table} SET place_id=? WHERE {key}=?", (drop_place, keep_fact))
            self.db.execute(f"UPDATE {table} SET place_id=NULL WHERE {key}=?", (drop_fact,))
            self._release_place(k["place_id"])
            drop_place = None
        moved = {"citations": 0, "notes": 0, "media": 0}
        tokens = self._tokens(table, key, drop_fact, item_type)
        if self._has_refs(tokens):
            target = self._main_token(table, key, keep_fact, item_type)
            moved = self._move_refs(tokens, target, keep_fact, item_type)
        self.db.execute(f"DELETE FROM {table} WHERE {key}=?", (drop_fact,))
        self._release_place(drop_place)
        return moved

    def _try_absorb_fact(
        self, keep_fact: int, drop_fact: int, kind: str = "individual"
    ) -> str | None:
        """Fold ``drop_fact`` into ``keep_fact`` when nothing would be lost; return why not."""
        k, d = self._fact_state(keep_fact, kind), self._fact_state(drop_fact, kind)
        if (k["token"], k["type"]) != (d["token"], d["type"]):
            return "different event"
        coverage = _date_coverage(k["date"], d["date"])
        if coverage is None:
            return "different date"
        if (
            d["places"]
            and k["places"]
            and not set(d["places"].values()) <= set(k["places"].values())
        ):
            return "different place"
        if d["age"] and k["age"] and d["age"] != k["age"]:
            return "different age"
        merged = self._merge_texts(k, d)
        if merged is None:
            return "different description"
        # nothing is lost: apply
        if coverage == "drop":
            self._copy_date(kind, drop_fact, keep_fact)
        self._fold_fact(kind, keep_fact, drop_fact, k, d, merged, take_place=True)
        return None

    # -- merging, moving and deleting single facts
    def _fact_owner(self, kind: str, fact_id: int) -> tuple[str, int]:
        table, key, *_ = self._fact_cols(kind)
        column = "individual_id" if kind == "individual" else "family_id"
        return column, self._one(f"SELECT {column} FROM {table} WHERE {key}=?", (fact_id,))[0]

    def merge_facts(
        self,
        kind: str,
        keep_fact: int,
        drop_fact: int,
        *,
        date: str | None = None,
        place: str | None = None,
        note: str | None = None,
    ) -> list[str]:
        """Merge two records of one event of one person (or family) into ``keep_fact``.

        The kept fact gets ``date`` and ``place`` when given, else its own values, completed
        by the drop fact's where they refine them (a finer date, a place where it has none).
        Every date, place and age of either record that the result no longer shows is added
        to the kept fact's Polish description as 'inny zapis: ...'; descriptions and causes
        of death are joined, ``note`` is appended, and citations, notes and media move to
        the kept fact. Then the drop fact is deleted. Returns the 'inny zapis' entries.
        """
        if keep_fact == drop_fact:
            raise EditError(f"{kind} fact {keep_fact}: keep and drop are the same fact")
        column, keep_owner = self._fact_owner(kind, keep_fact)
        _, drop_owner = self._fact_owner(kind, drop_fact)
        if keep_owner != drop_owner:
            raise EditError(
                f"{kind} facts {keep_fact} and {drop_fact} belong to {column} {keep_owner} and "
                f"{drop_owner}; move_fact first if they record the same event"
            )
        k, d = self._fact_state(keep_fact, kind), self._fact_state(drop_fact, kind)
        if (k["token"], k["type"]) != (d["token"], d["type"]):
            raise EditError(
                f"{kind} facts {keep_fact} ({k['token']} {k['type']}) and {drop_fact} "
                f"({d['token']} {d['type']}) are different events"
            )
        merged = self._merge_texts(k, d)
        if merged is None:
            raise EditError(
                f"{kind} facts {keep_fact} and {drop_fact}: their RESI descriptions differ "
                "and are not plain text; merge them in Family Tree Builder"
            )
        if date is not None:
            final_date = encode_date(date)[0]
        elif _date_coverage(k["date"], d["date"]) == "drop":
            final_date = d["date"]
        else:
            final_date = k["date"]
        # place texts are stored bytes; compare as bytes, write into the note as text
        final_places = (
            {place.encode()} if place is not None else set((k["places"] or d["places"]).values())
        )
        final_age = k["age"] or d["age"]
        recorded = []
        seen: set[str] = set()  # a value both records share is written once
        for state in (k, d):
            parts = []
            if not _date_covered(final_date, state["date"]):
                parts.append(f"data {_date_text(state['date'])}")
            if state["places"] and not set(state["places"].values()) <= final_places:
                text = state["places"].get(POLISH) or next(iter(state["places"].values()))
                parts.append(f"miejsce {text.decode('utf-8', 'replace')}")
            if state["age"] and state["age"] != final_age:
                parts.append(f"wiek {state['age']}")
            parts = [part for part in parts if part not in seen]
            seen.update(parts)
            if parts:
                recorded.append("inny zapis: " + "; ".join(parts))
        extra = recorded + ([note] if note else [])
        if extra:
            if k["token"] == "RESI":
                raise EditError(
                    f"{kind} facts {keep_fact} and {drop_fact}: a RESI description is not plain "
                    "text, so the other record cannot be written into it"
                )
            header, cause = merged.get(POLISH, k["langs"].get(POLISH, (b"", b"")))
            text = "|".join(extra).encode()
            merged[POLISH] = (header + b"|" + text if header else text, cause)
        people = self._people_of_fact(kind, keep_fact)
        if date is not None:
            self.set_date(kind, keep_fact, date)
        elif final_date != k["date"]:
            self._copy_date(kind, drop_fact, keep_fact)
            self.log.append(f"{kind} fact {keep_fact}: date -> {_date_text(final_date)}")
        if place is not None:
            self.set_place(kind, keep_fact, place)
        for lang, (header, _cause) in merged.items():
            if header != k["langs"].get(lang, (b"", b""))[0]:
                label = "" if lang == POLISH else f" (language {lang})"
                shown = header.decode("utf-8", "replace")
                self.log.append(f"{kind} fact {keep_fact}: description{label} -> {shown}")
        moved = self._fold_fact(kind, keep_fact, drop_fact, k, d, merged, take_place=place is None)
        self.touched.update(people)
        refs = ", ".join(f"{n} {name}" for name, n in moved.items() if n)
        self.log.append(
            f"{kind} fact {drop_fact} ({d['token']}) merged into {keep_fact}"
            + (f"; moved {refs}" if refs else "")
        )
        return recorded

    def move_fact(self, kind: str, fact_id: int, to: int) -> None:
        """Give a fact, with its description, place, citations, notes and media, to another
        person (individual facts) or family (family facts)."""
        table, key, *_ = self._fact_cols(kind)
        column, current = self._fact_owner(kind, fact_id)
        if current == to:
            raise EditError(f"{kind} fact {fact_id} already belongs to {column} {to}")
        owner_table = "individual_main_data" if kind == "individual" else "family_main_data"
        self._one(f"SELECT 1 FROM {owner_table} WHERE {column}=?", (to,))
        before = self._people_of_fact(kind, fact_id)
        self.db.execute(f"UPDATE {table} SET {column}=? WHERE {key}=?", (to, fact_id))
        self.touched.update(before + self._people_of_fact(kind, fact_id))
        token = self._one(f"SELECT token FROM {table} WHERE {key}=?", (fact_id,))[0]
        self.log.append(f"{kind} fact {fact_id} ({token}): moved from {current} to {to}")

    def delete_fact(self, kind: str, fact_id: int) -> None:
        """Delete a fact that records nothing: no date, place, age, type, description, cause
        of death, citation, note or media. Anything else is merged (``merge_facts``) or moved
        (``move_fact``), so no information is lost. An empty death or burial of a person who
        is not marked deceased stays: it is the only sign of the death."""
        table, key, _age, _cause, item_type = self._fact_cols(kind)
        s = self._fact_state(fact_id, kind)
        held = [
            name
            for name, value in (
                ("a date", s["date"]),
                ("a place", s["places"]),
                ("an age", s["age"]),
                ("a type", s["type"]),
                ("a description", any(h or c for h, c in s["langs"].values())),
                (
                    "citations, notes or media",
                    self._has_refs(self._tokens(table, key, fact_id, item_type)),
                ),
            )
            if value
        ]
        if held:
            raise EditError(
                f"{kind} fact {fact_id} ({s['token']}) holds {', '.join(held)}; merge it into "
                "another record of the event (merge_facts) instead of deleting it"
            )
        people = self._people_of_fact(kind, fact_id)
        if kind == "individual" and s["token"] in ("DEAT", "BURI"):
            alive = self._one(
                "SELECT is_alive FROM individual_main_data WHERE individual_id=?", (people[0],)
            )[0]
            if alive != 2:
                raise EditError(
                    f"individual fact {fact_id} ({s['token']}) is the only sign that person "
                    f"{people[0]} died (not marked deceased); keep it"
                )
        self.db.execute(f"DELETE FROM {table} WHERE {key}=?", (fact_id,))
        self._release_place(s["place_id"])
        self.touched.update(people)
        self.log.append(f"{kind} fact {fact_id} ({s['token']}) deleted (it recorded nothing)")

    def _fold_or_move_facts(
        self, kind: str, owner_col: str, keep: int, drop: int, report: dict
    ) -> None:
        table, key, *_ = self._fact_cols(kind)
        keep_facts = [
            r[0]
            for r in self.db.execute(
                f"SELECT {key} FROM {table} WHERE {owner_col}=? ORDER BY {key}", (keep,)
            )
        ]
        for df, tag in self.db.execute(
            f"SELECT {key}, token FROM {table} WHERE {owner_col}=? ORDER BY {key}", (drop,)
        ).fetchall():
            reasons = []
            for kf in keep_facts:
                why = self._try_absorb_fact(kf, df, kind)
                if why is None:
                    report["facts_folded"].append({"tag": tag, "fact": df, "into": kf})
                    break
                reasons.append(why)
            else:
                self.db.execute(f"UPDATE {table} SET {owner_col}=? WHERE {key}=?", (keep, df))
                report["facts_moved"].append({"tag": tag, "fact": df})
                if any(r != "different event" for r in reasons):
                    report["conflicts"].append(
                        {
                            "tag": tag,
                            "fact": df,
                            "reason": sorted(set(reasons) - {"different event"}),
                        }
                    )

    def _name_rows(self, data_set: int) -> set[tuple]:
        return {
            tuple(r)
            for r in self.db.execute(
                "SELECT data_language, first_name, last_name, prefix, suffix, nickname, "
                "religious_name, former_name, married_surname, alias_name, aka "
                "FROM individual_lang_data WHERE individual_data_set_id=?",
                (data_set,),
            )
        }

    @staticmethod
    def _names_covered(drop: set[tuple], keep: set[tuple]) -> bool:
        """True when every language row of ``drop`` adds nothing to keep's row in that
        language. Whole words only: every word of drop's first name is in keep's first name,
        and every word of drop's other fields is somewhere in keep's surname fields, so
        ``Agnieszka Sobiesiak`` is covered by maiden name Drozd + married surname Sobiesiak and
        an empty surname adds nothing, while ``Kowal`` is not covered by ``Kowalska``."""

        def words(*values: str | None) -> set[str]:
            return {w for v in values for w in (v or "").split()}

        by_lang = {row[0]: row for row in keep}
        for row in drop:
            other = by_lang.get(row[0])
            if other is None or not words(row[1]) <= words(other[1]):
                return False
            if not words(*row[2:]) <= words(*other[2:]):
                return False
        return True

    def merge_persons(self, keep: int, drop: int) -> dict:
        """Merge person ``drop`` into ``keep`` and delete ``drop``, losing nothing.

        * Names: a name set identical to one of keep's is dropped, any other becomes an
          alternate name of keep.
        * Facts: a fact equal to one of keep's (same event, same date, compatible place,
          its texts already contained or added) is folded in; every other fact moves to keep,
          so differing dates or places stay side by side for review (listed as conflicts).
        * Families: drop's spouse and child links move to keep; a link keep already has in the
          same family and role is removed. Families that now repeat the same couple are listed
          (``duplicate_families``) but not merged.
        * Citations, notes and media on the person move to keep; face tags, tasks and family
          order rows move too.
        """
        if keep == drop:
            raise EditError("keep and drop are the same person")
        pk = self._one(
            "SELECT gender, is_alive, research_completed, dna_test_results "
            "FROM individual_main_data "
            "WHERE individual_id=?",
            (keep,),
        )
        pd = self._one(
            "SELECT gender, is_alive, research_completed, dna_test_results "
            "FROM individual_main_data "
            "WHERE individual_id=?",
            (drop,),
        )
        if "U" not in (pk[0], pd[0]) and pk[0] != pd[0]:
            raise EditError(f"genders differ ({pk[0]} vs {pd[0]})")
        report: dict = {
            "keep": keep,
            "drop": drop,
            "names_dropped_identical": [],
            "names_added_as_alternate": [],
            "facts_folded": [],
            "facts_moved": [],
            "conflicts": [],
            "links_moved": [],
            "links_removed_duplicate": [],
            "person_refs_moved": {},
            "duplicate_families": [],
        }

        # names
        keep_sets = [
            r[0]
            for r in self.db.execute(
                "SELECT individual_data_set_id FROM individual_data_set WHERE individual_id=?",
                (keep,),
            )
        ]
        keep_names = [self._name_rows(s) for s in keep_sets]
        for (ds,) in self.db.execute(
            "SELECT individual_data_set_id FROM individual_data_set WHERE individual_id=?", (drop,)
        ).fetchall():
            names = self._name_rows(ds)
            label = " / ".join(f"{r[1]} {r[2]}".strip() for r in names)
            refs = self._has_refs(
                self._tokens("individual_data_set", "individual_data_set_id", ds, 5)
            )
            covered = any(self._names_covered(names, kept) for kept in keep_names)
            if covered and not refs:
                report["names_dropped_identical"].append(label)
                continue
            self.db.execute(
                "UPDATE individual_data_set SET individual_id=? WHERE individual_data_set_id=?",
                (keep, ds),
            )
            report["names_added_as_alternate"].append(label)

        # facts
        self._fold_or_move_facts("individual", "individual_id", keep, drop, report)

        # person-level citations, notes, media
        tokens = self._tokens("individual_main_data", "individual_id", drop, 1)
        if self._has_refs(tokens):
            target = self._main_token("individual_main_data", "individual_id", keep, 1)
            report["person_refs_moved"] = self._move_refs(tokens, target, keep, 1)

        # family links
        # only an active duplicate of an active link is removed; soft-deleted links move as-is
        for cid, fam, role, deleted in self.db.execute(
            "SELECT family_individual_connection_id, family_id, individual_role_type, delete_flag "
            "FROM family_individual_connection WHERE individual_id=?",
            (drop,),
        ).fetchall():
            same = (
                not deleted
                and self.db.execute(
                    "SELECT 1 FROM family_individual_connection WHERE family_id=? "
                    "AND individual_id=? AND individual_role_type=? AND delete_flag=0",
                    (fam, keep, role),
                ).fetchone()
            )
            if same:
                self.db.execute(
                    "DELETE FROM family_individual_connection "
                    "WHERE family_individual_connection_id=?",
                    (cid,),
                )
                report["links_removed_duplicate"].append({"family": fam, "role": role})
            else:
                self.db.execute(
                    "UPDATE family_individual_connection SET individual_id=? "
                    "WHERE family_individual_connection_id=?",
                    (keep, cid),
                )
                report["links_moved"].append({"family": fam, "role": role})
            self.touched.update(
                r[0]
                for r in self.db.execute(
                    "SELECT individual_id FROM family_individual_connection WHERE family_id=? "
                    "AND delete_flag=0",
                    (fam,),
                )
            )
        orders = (
            self.db.execute(
                "SELECT individual_family_connection_order_id, family_id, connection_order_type "
                "FROM individual_family_connection_order WHERE individual_id=?",
                (drop,),
            ).fetchall()
            if self._has_table("individual_family_connection_order")
            else []
        )
        for oid, fam, kind in orders:
            if self.db.execute(
                "SELECT 1 FROM individual_family_connection_order WHERE individual_id=? "
                "AND family_id=? AND connection_order_type=?",
                (keep, fam, kind),
            ).fetchone():
                self.db.execute(
                    "DELETE FROM individual_family_connection_order "
                    "WHERE individual_family_connection_order_id=?",
                    (oid,),
                )
            else:
                self.db.execute(
                    "UPDATE individual_family_connection_order SET individual_id=? "
                    "WHERE individual_family_connection_order_id=?",
                    (keep, oid),
                )
        for table in ("image_to_individual_face_tagging", "task_to_individual_connection"):
            if self._has_table(table):
                self.db.execute(
                    f"UPDATE {table} SET individual_id=? WHERE individual_id=?", (keep, drop)
                )

        # person fields: keep's values win, drop fills gaps (is_alive: 2 deceased, 3 living,
        # FTB's default; a recorded death on either side wins)
        self.db.execute(
            "UPDATE individual_main_data SET gender=?, is_alive=?, research_completed=?, "
            "dna_test_results=? WHERE individual_id=?",
            (
                pk[0] if pk[0] != "U" else pd[0],
                2 if 2 in (pk[1], pd[1]) else pk[1],
                max(pk[2] or 0, pd[2] or 0),
                pk[3] or pd[3] or "",
                keep,
            ),
        )
        left = self.db.execute(
            "SELECT (SELECT count(*) FROM individual_fact_main_data WHERE individual_id=?)"
            " + (SELECT count(*) FROM family_individual_connection WHERE individual_id=?)",
            (drop, drop),
        ).fetchone()[0]
        if left:
            raise EditError(f"person {drop} still has {left} facts or family links after merging")
        self.db.execute("DELETE FROM individual_main_data WHERE individual_id=?", (drop,))

        couples: dict[tuple[int, ...], list[int]] = {}
        for fam, members in self.db.execute(
            "SELECT family_id, group_concat(individual_id) FROM (SELECT family_id, individual_id "
            "FROM family_individual_connection WHERE delete_flag=0 AND individual_role_type IN "
            "(2,3) ORDER BY individual_id) GROUP BY family_id HAVING count(*)=2"
        ):
            ids = tuple(int(x) for x in members.split(","))
            if keep in ids:
                couples.setdefault(ids, []).append(fam)
        report["duplicate_families"] = [fams for fams in couples.values() if len(fams) > 1]
        # a child of two families whose parents are not (yet) the same couple: either the
        # parents' duplicates still need merging or one of the two records is wrong
        parents = [
            r[0]
            for r in self.db.execute(
                "SELECT family_id FROM family_individual_connection WHERE individual_id=? "
                "AND delete_flag=0 AND individual_role_type NOT IN (2,3) ORDER BY family_id",
                (keep,),
            )
        ]
        report["parent_families"] = parents if len(parents) > 1 else []
        self.touched.add(keep)
        self.touched.discard(drop)
        self.log.append(
            f"person {drop} merged into {keep}: {len(report['facts_folded'])} facts folded, "
            f"{len(report['facts_moved'])} moved, {len(report['links_moved'])} family links moved"
        )
        return report

    def _spouses(self, family: int) -> set[tuple[int, int]]:
        """Active (person, role) spouse links; a couple is exactly one husband and one wife."""
        rows = [
            (r[0], r[1])
            for r in self.db.execute(
                "SELECT individual_id, individual_role_type FROM family_individual_connection "
                "WHERE family_id=? AND delete_flag=0 AND individual_role_type IN (2,3)",
                (family,),
            )
        ]
        if sorted(role for _person, role in rows) != [2, 3]:
            return set()
        return set(rows)

    def merge_families(self, keep: int, drop: int) -> dict:
        """Merge family ``drop`` into ``keep`` when both record the same couple; delete ``drop``.

        Children move (a child already in keep's family is not linked twice), marriage and other
        family events fold or move like person facts, and citations, notes and media on the
        family move to keep. A differing family status is reported, keep's is retained.
        """
        if keep == drop:
            raise EditError("keep and drop are the same family")
        sk = self._one("SELECT status FROM family_main_data WHERE family_id=?", (keep,))[0]
        sd = self._one("SELECT status FROM family_main_data WHERE family_id=?", (drop,))[0]
        couple = self._spouses(keep)
        if not couple or couple != self._spouses(drop):
            raise EditError(
                f"families {keep} and {drop} do not record the same couple "
                f"({sorted(couple)} vs {sorted(self._spouses(drop))}); merge the people first"
            )
        couple = {person for person, _role in couple}
        report: dict = {
            "keep": keep,
            "drop": drop,
            "children_moved": [],
            "children_already_linked": [],
            "facts_folded": [],
            "facts_moved": [],
            "conflicts": [],
            "family_refs_moved": {},
            "status": {"keep": sk, "drop": sd} if sk != sd else None,
        }
        for cid, person, role, deleted in self.db.execute(
            "SELECT family_individual_connection_id, individual_id, individual_role_type, "
            "delete_flag FROM family_individual_connection WHERE family_id=?",
            (drop,),
        ).fetchall():
            if role in (2, 3) and not deleted:
                self.db.execute(
                    "DELETE FROM family_individual_connection "
                    "WHERE family_individual_connection_id=?",
                    (cid,),
                )
                continue
            already = (
                not deleted
                and self.db.execute(
                    "SELECT 1 FROM family_individual_connection WHERE family_id=? "
                    "AND individual_id=? AND delete_flag=0 AND individual_role_type NOT IN (2,3)",
                    (keep, person),
                ).fetchone()
            )
            if already:
                self.db.execute(
                    "DELETE FROM family_individual_connection "
                    "WHERE family_individual_connection_id=?",
                    (cid,),
                )
                report["children_already_linked"].append(person)
            else:
                self.db.execute(
                    "UPDATE family_individual_connection SET family_id=? "
                    "WHERE family_individual_connection_id=?",
                    (keep, cid),
                )
                if role not in (2, 3):
                    report["children_moved"].append(person)
            self.touched.add(person)
        if self._has_table("individual_family_connection_order"):
            for oid, person, kind in self.db.execute(
                "SELECT individual_family_connection_order_id, individual_id, "
                "connection_order_type FROM individual_family_connection_order WHERE family_id=?",
                (drop,),
            ).fetchall():
                if self.db.execute(
                    "SELECT 1 FROM individual_family_connection_order WHERE family_id=? "
                    "AND individual_id=? AND connection_order_type=?",
                    (keep, person, kind),
                ).fetchone():
                    self.db.execute(
                        "DELETE FROM individual_family_connection_order "
                        "WHERE individual_family_connection_order_id=?",
                        (oid,),
                    )
                else:
                    self.db.execute(
                        "UPDATE individual_family_connection_order SET family_id=? "
                        "WHERE individual_family_connection_order_id=?",
                        (keep, oid),
                    )
        self._fold_or_move_facts("family", "family_id", keep, drop, report)
        tokens = self._tokens("family_main_data", "family_id", drop, 2)
        if self._has_refs(tokens):
            target = self._main_token("family_main_data", "family_id", keep, 2)
            report["family_refs_moved"] = self._move_refs(tokens, target, keep, 2)
        left = self.db.execute(
            "SELECT (SELECT count(*) FROM family_fact_main_data WHERE family_id=?)"
            " + (SELECT count(*) FROM family_individual_connection WHERE family_id=?)",
            (drop, drop),
        ).fetchone()[0]
        if left:
            raise EditError(f"family {drop} still has {left} events or links after merging")
        self.db.execute("DELETE FROM family_main_data WHERE family_id=?", (drop,))
        self.touched.update(couple)
        self.log.append(
            f"family {drop} merged into {keep}: {len(report['children_moved'])} children moved, "
            f"{len(report['facts_folded'])} events folded, {len(report['facts_moved'])} moved"
        )
        return report

    # -- finish
    def commit(self, *, check_running: bool = True) -> Path:
        now = int(time.time())
        if self.touched:
            self.db.executemany(
                "UPDATE individual_main_data SET last_update=? WHERE individual_id=?",
                [(now, pid) for pid in self.touched],
            )
        self._sync_counters()
        self.db.execute(
            "UPDATE project_parameters SET value=? WHERE category='project_general_settings' "
            "AND name='project_change_timestamp'",
            (str(now),),
        )
        self.db.commit()
        if self.db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise EditError("integrity_check failed on the working copy")
        if self.db.execute("PRAGMA foreign_key_check").fetchall():
            raise EditError("foreign_key_check failed on the working copy")
        self.db.close()
        if check_running and ftb_running():
            raise EditError(
                "Family Tree Builder is running; close it and retry (working copy kept at "
                f"{self.work})"
            )
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        backup = self.backup_dir / f"{self.project.stem}-{time.strftime('%Y%m%d-%H%M%S')}.ftb"
        _sqlite_copy(self.project, backup)
        _sqlite_copy(self.work, self.project)
        for content, target in self._files:
            if isinstance(content, bytes):
                target.write_bytes(content)
            else:
                content.save(target, "JPEG", quality=90)
        return backup

    def rollback(self) -> None:
        self.db.rollback()
        self.db.close()
        self.work.unlink(missing_ok=True)
