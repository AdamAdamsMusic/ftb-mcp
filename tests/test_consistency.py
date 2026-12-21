"""Focused tests for the conservative tree consistency checks."""

from __future__ import annotations

import unicodedata

import pytest

from ftb_mcp.consistency import _surname_parts, _surnames_overlap, check_consistency
from ftb_mcp.gedcom_import import open_gedcom
from ftb_mcp.graph import TreeIndex

GEDCOM = b"""0 HEAD
1 CHAR UTF-8
1 LANG English
0 @I1@ INDI
1 NAME Adam /Same/
1 SEX M
1 BIRT
2 DATE 1 JAN 1900
1 DEAT
2 DATE 1 JAN 1910
1 FAMC @F1@
0 @I2@ INDI
1 NAME Adam /Same/
1 SEX M
1 BIRT
2 DATE 1 JAN 1912
1 BIRT
2 DATE 2 JAN 1912
1 FAMC @F1@
1 EVEN
2 TYPE Work
2 DATE 1 JAN 1930
2 PLAC Town, Poland
1 EVEN
2 TYPE Work
2 DATE 1 JAN 1932
2 PLAC Town, Poland
0 @I3@ INDI
1 NAME Mary /Parent/
1 SEX F
1 BIRT
2 DATE 1 JAN 1888
1 DEAT
2 DATE 1 JAN 1910
1 FAMS @F1@
0 @I4@ INDI
1 NAME Peter /Parent/
1 SEX M
1 BIRT
2 DATE 1 JAN 1870
1 DEAT
2 DATE 1 JAN 1910
1 FAMS @F1@
0 @F1@ FAM
1 HUSB @I4@
1 WIFE @I3@
1 CHIL @I1@
1 CHIL @I2@
0 @I5@ INDI
1 NAME Young /Mother/
1 SEX F
1 BIRT
2 DATE 1 JAN 1900
1 DEAT
2 DATE 1 JAN 1910
1 FAMS @F8@
0 @I6@ INDI
1 NAME Older /Father/
1 SEX M
1 BIRT
2 DATE 1 JAN 1870
1 FAMS @F8@
0 @I7@ INDI
1 NAME Child /Late/
1 SEX F
1 BIRT
2 DATE 1 JAN 1912
1 EVEN
2 TYPE Work
2 DATE 1 JAN 1931
2 PLAC town poland
1 FAMC @F8@
0 @F8@ FAM
1 HUSB @I6@
1 WIFE @I5@
1 CHIL @I7@
0 @I8@ INDI
1 NAME Katarzyna /Tkaczyk/
1 SEX F
1 BIRT
2 DATE 1 JAN 1784
1 DEAT
2 DATE 1 JAN 1780
1 EVEN
2 TYPE Pogrzeb
2 DATE 2 JAN 1780
0 @I9@ INDI
1 NAME Jan /Kandys/
1 SEX M
0 @I10@ INDI
1 NAME Anna /Kanadys/
1 SEX F
0 @I11@ INDI
1 NAME Tomasz /Kanadys/
1 SEX M
0 @I12@ INDI
1 NAME Jan /Kowalski/
1 SEX M
0 @I13@ INDI
1 NAME Zofia /Kowalska/
1 SEX F
0 @I14@ INDI
1 NAME Piotr /Kowalski/
1 SEX M
0 @I15@ INDI
1 NAME Daria /Multi/
1 SEX F
1 BIRT
2 DATE 1 JAN 1800
1 BIRT
2 DATE 2 JAN 1800
"""

for _id, _surname in (
    (16, "Woźniak"),
    (17, "Woźniak"),
    (18, unicodedata.normalize("NFD", "Woźniak")),
):
    GEDCOM += f"0 @I{_id}@ INDI\n1 NAME Person /{_surname}/\n1 SEX U\n".encode()
GEDCOM += b"0 TRLR\n"


def load_fixture(tmp_path):
    path = tmp_path / "consistency.ged"
    path.write_bytes(GEDCOM)
    db = open_gedcom(path)
    index = TreeIndex(db, lang=0)
    return db, index


def load_duplicate_fixture(tmp_path):
    additions = b"""0 @I20@ INDI
1 NAME Jan /Wysok/
1 SEX M
1 BIRT
2 DATE 1 JAN 1900
1 FAMC @F20@
0 @I21@ INDI
1 NAME Jan /Wysok/
1 SEX M
1 BIRT
2 DATE 1 JAN 1900
1 FAMC @F21@
0 @I22@ INDI
1 NAME Adam /Ojciec/
1 SEX M
0 @I23@ INDI
1 NAME Maria /Matka/
1 SEX F
0 @I24@ INDI
1 NAME Piotr /Ojciec/
1 SEX M
0 @I25@ INDI
1 NAME Anna /Matka/
1 SEX F
0 @F20@ FAM
1 HUSB @I22@
1 WIFE @I23@
1 CHIL @I20@
0 @F21@ FAM
1 HUSB @I24@
1 WIFE @I25@
1 CHIL @I21@
0 @I26@ INDI
1 NAME Stan /Kloc/
1 SEX M
1 BIRT
2 DATE 1 JAN 1901
1 FAMC @F22@
0 @I27@ INDI
1 NAME Stan /Kloc/
1 SEX M
1 BIRT
2 DATE 1 JAN 1902
1 FAMC @F23@
0 @I32@ INDI
1 NAME Tomasz /Ojciec/
1 SEX M
0 @I33@ INDI
1 NAME Zofia /Matka/
1 SEX F
0 @F23@ FAM
1 HUSB @I32@
1 WIFE @I33@
1 CHIL @I27@
0 @I28@ INDI
1 NAME Jan /Brat/
1 SEX M
0 @I29@ INDI
1 NAME Maria /Brat/
1 SEX F
0 @F22@ FAM
1 HUSB @I28@
1 WIFE @I29@
1 CHIL @I26@
0 @I30@ INDI
1 NAME Jan /Brat/
1 SEX M
1 BIRT
2 DATE 1 JAN 1900
1 FAMC @F24@
0 @I31@ INDI
1 NAME Jan /Brat/
1 SEX M
1 BIRT
2 DATE 1 JAN 1900
1 FAMC @F24@
0 @F24@ FAM
1 HUSB @I28@
1 WIFE @I29@
1 CHIL @I30@
1 CHIL @I31@
"""
    path = tmp_path / "duplicate-consistency.ged"
    path.write_bytes(GEDCOM.rsplit(b"0 TRLR", 1)[0] + additions + b"0 TRLR\n")
    db = open_gedcom(path)
    return db, TreeIndex(db, lang=0)


def test_possible_duplicate_person_uses_corroboration_and_excludes_siblings(tmp_path):
    db, index = load_duplicate_fixture(tmp_path)
    try:
        result = check_consistency(db, index, 0, checks=["possible_duplicate_person"], limit=100)
        pairs = {tuple(row["person_ids"]): row for row in result["results"]}
        # The GEDCOM importer assigns sequential person ids in record order.
        assert (19, 20) in pairs
        assert pairs[(19, 20)]["severity"] == "warning"
        assert pairs[(19, 20)]["details"]["evidence"] == ["exact_birth_date"]
        assert (25, 26) not in pairs
        assert (31, 32) not in pairs
    finally:
        db.close()


def test_chronology_relationship_surname_and_place_checks(tmp_path):
    db, index = load_fixture(tmp_path)
    try:
        result = check_consistency(db, index, 0, limit=500)
        findings = result["results"]
        by_check = {}
        for finding in findings:
            by_check.setdefault(finding["check"], []).append(finding)

        tkaczyk = index.search(first_name="Katarzyna", last_name="Tkaczyk")[0]
        assert any(
            row["person_ids"] == [tkaczyk.person_id] for row in by_check["death_before_birth"]
        )

        assert any(
            row["person_ids"] == [tkaczyk.person_id] for row in by_check["event_before_birth"]
        )
        late_child = index.search(first_name="Child", last_name="Late")[0]
        assert any(
            late_child.person_id in row["person_ids"]
            for row in by_check["child_born_after_parent_death"]
        )

        young_mother = index.search(first_name="Young", last_name="Mother")[0]
        young_findings = by_check["parent_too_young"]
        assert any(
            young_mother.person_id in row["person_ids"] and row["details"]["age_years"] == 12
            for row in young_findings
        )

        surname_findings = by_check["surname_spelling_variant"]
        assert any(
            row["details"]["surname"] == "Kandys" and row["details"]["common_surname"] == "Kanadys"
            for row in surname_findings
        )
        assert not any(
            {row["details"]["surname"], row["details"]["common_surname"]}
            == {"Kowalski", "Kowalska"}
            for row in surname_findings
        )
        decomposed = unicodedata.normalize("NFD", "Woźniak")
        assert any(
            row["details"]["surname"] == decomposed
            and row["details"]["common_surname"] == "Woźniak"
            and row["details"]["variant_kind"] == "visually identical Unicode spellings"
            for row in surname_findings
        )

        assert by_check["place_spelling_variant"]
        assert any(
            row["details"]["variant_kind"] == "case/whitespace/punctuation"
            for row in by_check["place_spelling_variant"]
        )

        repeated_birth = index.search(first_name="Daria", last_name="Multi")[0]
        assert any(
            row["person_ids"] == [repeated_birth.person_id] and row["details"]["count"] == 2
            for row in by_check["multiple_birth_facts"]
        )

        same_name = [
            row
            for row in by_check["siblings_same_given_name"]
            if row["details"]["elder_died_before_younger_born"] is True
        ]
        assert same_name
        assert any(
            row.get("details", {}).get("hint") == "custom burial event — convert to Burial"
            for row in by_check["event_after_death"]
        )
    finally:
        db.close()


def test_consistency_paging_has_total_counts_and_stable_pages(tmp_path):
    db, index = load_fixture(tmp_path)
    try:
        all_rows = check_consistency(
            db, index, 0, checks=["death_before_birth", "multiple_birth_facts"], limit=100
        )
        first = check_consistency(
            db, index, 0, checks=["death_before_birth", "multiple_birth_facts"], limit=1, offset=0
        )
        second = check_consistency(
            db, index, 0, checks=["death_before_birth", "multiple_birth_facts"], limit=1, offset=1
        )
        assert first["total_count"] == all_rows["total_count"]
        assert first["counts_by_check"] == all_rows["counts_by_check"]
        assert first["returned"] == 1 and first["has_more"] is True
        assert second["returned"] == 1
        assert first["results"] + second["results"] == all_rows["results"][:2]
    finally:
        db.close()


def test_married_surname_follows_the_order_of_marriages(tmp_path):
    additions = """0 @I40@ INDI
1 NAME Magdalena /Foltyn/
2 _MARNM Woźniak pv Mazurek
1 SEX F
0 @I41@ INDI
1 NAME Jan /Mazurek/
1 SEX M
0 @I42@ INDI
1 NAME Józef /Woźniak/
1 SEX M
0 @I43@ INDI
1 NAME Anna /Nowak/
2 _MARNM Kowalska
1 NAME Mazur
2 TYPE former
1 SEX F
0 @I44@ INDI
1 NAME Piotr /Mazur/
1 SEX M
0 @I45@ INDI
1 NAME Jan /Kowalski/
1 SEX M
0 @F40@ FAM
1 HUSB @I41@
1 WIFE @I40@
1 MARR
2 DATE 1810
0 @F41@ FAM
1 HUSB @I42@
1 WIFE @I40@
1 MARR
2 DATE 1817
0 @F42@ FAM
1 HUSB @I44@
1 WIFE @I43@
1 MARR
2 DATE 1800
0 @F43@ FAM
1 HUSB @I45@
1 WIFE @I43@
1 MARR
2 DATE 1805
0 @I46@ INDI
1 NAME Zofia /Bąk/
1 SEX F
1 BIRT
2 DATE 1800
1 DEAT
2 DATE 1850
0 @I47@ INDI
1 NAME Jan /Wiśniewski/
1 SEX M
0 @I48@ INDI
1 NAME Ewa /Nowak/
1 SEX F
1 BIRT
2 DATE 1980
0 @I49@ INDI
1 NAME Piotr /Lis/
1 SEX M
0 @F44@ FAM
1 HUSB @I47@
1 WIFE @I46@
1 MARR
2 DATE 1820
0 @F45@ FAM
1 HUSB @I49@
1 WIFE @I48@
1 MARR
2 DATE 2005
""".encode()
    path = tmp_path / "married-names.ged"
    path.write_bytes(GEDCOM.rsplit(b"0 TRLR", 1)[0] + additions + b"0 TRLR\n")
    db = open_gedcom(path)
    try:
        index = TreeIndex(db, lang=0)
        result = check_consistency(db, index, 0, checks=["married_surname_mismatch"], limit=100)
        found = {
            row["details"]["expected_married_surname"]: row["details"] for row in result["results"]
        }
        # Magdalena: notation in the married surname and Mazurek missing from former;
        # Zofia (born 1800, deceased): married surname empty;
        # Anna (Kowalska after Kowalski, former Mazur) follows the convention and Ewa (born
        # 1980) may keep her own name
        assert found["Woźniak"] == {
            "expected_married_surname": "Woźniak",
            "expected_former_surnames": ["Mazurek"],
            "missing_former_surnames": ["Mazurek"],
        }
        assert found["Wiśniewski"]["missing_former_surnames"] == []
        assert "Kowalski" not in found
        assert "Lis" not in found
    finally:
        db.close()


@pytest.mark.parametrize(
    ("married", "husband", "matches"),
    [
        ("Wysok-Kloc", "Kloc", True),
        ("Kolan", "Kolan / Kolano", True),
        ("Grabowska", "Dragański vel Grabowski", True),
        ("Jaksim (Jaxim)", "Jaksim", True),
        ("Kowal", "Kowalska", False),
        ("Lehr-Spławińska", "Oleszczuk", False),
        ("", "Kloc", False),
    ],
)
def test_married_surname_alternatives(married, husband, matches):
    assert _surnames_overlap(_surname_parts(married), _surname_parts(husband)) is matches
