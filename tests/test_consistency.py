"""Focused tests for the conservative tree consistency checks."""

from __future__ import annotations

import unicodedata

from ftb_mcp.consistency import check_consistency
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
