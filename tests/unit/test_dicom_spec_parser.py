"""Unit tests for deterministic DICOM PS3.3 structured condition and value-domain parsers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from models.dictionary import ConditionExpr, ConditionOperator

from gosmart_dictionary_service.model.dicom.constants import strip_html_to_text
from gosmart_dictionary_service.model.dicom.spec_parser import (
    aggregate_global_element_value_domain,
    deserialize_structured_condition,
    detect_dicom_edition_from_references,
    parse_description_value_domain,
    parse_structured_condition,
    serialize_structured_condition,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_SOURCE_DICOM_DIR = PROJECT_ROOT / "data-source" / "dicom"


def test_parse_structured_condition_presence_and_absence() -> None:
    expr_present = parse_structured_condition(
        "Window Width for display. See Section C.11.2.1.2 for further explanation.\n"
        "Required if Window Center (0028,1050) is present."
    )
    assert expr_present == ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag="00281050")

    expr_absent = parse_structured_condition(
        "Window Center for display.\nRequired if VOI LUT Sequence (0028,3010) is not present. May be present otherwise."
    )
    assert expr_absent == ConditionExpr(
        operator=ConditionOperator.NOT,
        children=(ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag="00283010"),),
    )

    expr_either = parse_structured_condition(
        "Required if either Patient's Birth Date in Alternative Calendar (0010,0033) or "
        "Patient's Alternative Death Date in Calendar (0010,0034) is present."
    )
    assert expr_either == ConditionExpr(
        operator=ConditionOperator.OR,
        children=(
            ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag="00100033"),
            ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag="00100034"),
        ),
    )

    expr_neither = parse_structured_condition(
        "Required if neither Red Palette (0028,1101) nor Green Palette (0028,1102) is present."
    )
    assert expr_neither == ConditionExpr(
        operator=ConditionOperator.AND,
        children=(
            ConditionExpr(
                operator=ConditionOperator.NOT,
                children=(ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag="00281101"),),
            ),
            ConditionExpr(
                operator=ConditionOperator.NOT,
                children=(ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag="00281102"),),
            ),
        ),
    )


def test_parse_structured_condition_equality_membership_and_boolean_combinators() -> None:
    # Single equality (MR Inversion Time)
    expr_ir = parse_structured_condition("Time in msec. Required if Scanning Sequence (0018,0020) has values of IR.")
    assert expr_ir == ConditionExpr(operator=ConditionOperator.TAG_EQUALS, tag="00180020", value="IR")

    # Quoted value (Code Sequence macro)
    expr_ext = parse_structured_condition('Required if the value of Context Group Extension Flag (0008,010B) is "Y".')
    assert expr_ext == ConditionExpr(operator=ConditionOperator.TAG_EQUALS, tag="0008010B", value="Y")

    # OR with negated equality (MR Repetition Time)
    expr_tr = parse_structured_condition(
        "Required if Sequence Variant (0018,0021) is SK or if Scanning Sequence (0018,0020) is not EP. "
        "May be present otherwise."
    )
    assert expr_tr == ConditionExpr(
        operator=ConditionOperator.OR,
        children=(
            ConditionExpr(operator=ConditionOperator.TAG_EQUALS, tag="00180021", value="SK"),
            ConditionExpr(
                operator=ConditionOperator.NOT,
                children=(ConditionExpr(operator=ConditionOperator.TAG_EQUALS, tag="00180020", value="EP"),),
            ),
        ),
    )

    # OR with TAG_IN + "at the image level" (Palette Color LUT)
    expr_lut = parse_structured_condition(
        "Required if Photometric Interpretation (0028,0004) has a value of PALETTE COLOR or "
        "Pixel Presentation (0008,9205) at the image level equals COLOR or MIXED. See Section C.7.6.3.1.5."
    )
    assert expr_lut == ConditionExpr(
        operator=ConditionOperator.OR,
        children=(
            ConditionExpr(operator=ConditionOperator.TAG_EQUALS, tag="00280004", value="PALETTE COLOR"),
            ConditionExpr(operator=ConditionOperator.TAG_IN, tag="00089205", values=("COLOR", "MIXED")),
        ),
    )

    # AND with "is present and has a value of YES" (Patient De-identification Method Code Sequence)
    expr_deid = parse_structured_condition(
        "Required if Patient Identity Removed (0012,0062) is present and has a value of YES "
        "and De-identification Method (0012,0063) is not present."
    )
    assert expr_deid == ConditionExpr(
        operator=ConditionOperator.AND,
        children=(
            ConditionExpr(operator=ConditionOperator.TAG_EQUALS, tag="00120062", value="YES"),
            ConditionExpr(
                operator=ConditionOperator.NOT,
                children=(ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag="00120063"),),
            ),
        ),
    )

    # Positional Value 1 non-numeric CS tokens (Image Type)
    expr_img_type = parse_structured_condition(
        "Required if Image Type (0008,0008) Value 1 is ORIGINAL or MIXED. May be present otherwise."
    )
    assert expr_img_type == ConditionExpr(
        operator=ConditionOperator.TAG_IN,
        tag="00080008",
        values=("ORIGINAL", "MIXED"),
    )

    # SOP Class UID list (General Series PatientPosition)
    expr_pos = parse_structured_condition(
        "Required for images where Patient Orientation Code Sequence (0054,0410) is not present and "
        'whose SOP Class is one of the following: CT ("1.2.840.10008.5.1.4.1.1.2") or MR ("1.2.840.10008.5.1.4.1.1.4").'
    )
    assert expr_pos == ConditionExpr(
        operator=ConditionOperator.AND,
        children=(
            ConditionExpr(
                operator=ConditionOperator.NOT,
                children=(ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag="00540410"),),
            ),
            ConditionExpr(
                operator=ConditionOperator.TAG_IN,
                tag="00080016",
                values=("1.2.840.10008.5.1.4.1.1.2", "1.2.840.10008.5.1.4.1.1.4"),
            ),
        ),
    )


@pytest.mark.parametrize(
    "prose_text",
    [
        None,
        "",
        "Required if contrast media was used in this image",
        "Required if image is part of a Series in which the images are temporally related. May be present otherwise.",
        (
            "Required if the Patient is a non-human organism and if "
            "Patient Species Code Sequence (0010,2202) is not present."
        ),
        "Required if Extended Offset Table (7FE0,0001) is present and every frame is encoded as a single fragment.",
        "Required if Samples per Pixel (0028,0002) has a value greater than 1.",
        "Required if the body part examined is a paired structure and Image Laterality (0020,0062) is not present.",
        "Required if Frame Type (0008,9007) Value 1 of this frame is ORIGINAL.",
        "Required if Image Type (0008,0008) Value 1 is 0.",
        "Required if Window Center (0028,1050) is present.\nRequired if VOI LUT Sequence (0028,3010) is present.",
    ],
)
def test_parse_structured_condition_rejects_prose_and_ambiguous_clauses(prose_text: str | None) -> None:
    assert parse_structured_condition(prose_text) is None


def test_structured_condition_json_roundtrip() -> None:
    expr = ConditionExpr(
        operator=ConditionOperator.AND,
        children=(
            ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag="00281050"),
            ConditionExpr(operator=ConditionOperator.TAG_IN, tag="00080008", values=("ORIGINAL", "DERIVED")),
        ),
    )
    encoded = serialize_structured_condition(expr)
    assert isinstance(encoded, str) and "TAG_PRESENT" in encoded
    assert deserialize_structured_condition(encoded) == expr
    assert deserialize_structured_condition(None) is None
    assert deserialize_structured_condition("not valid json") is None


def test_value_domain_parsing_and_global_aggregation_safety() -> None:
    sex_desc = "Sex of the named Patient.\nEnumerated Values:\nM\nmale\nF\nfemale\nO\nother"
    assert parse_description_value_domain(sex_desc, "CS") == (("M", "F", "O"), ())

    # Consistent across multiple defining modules -> populated globally
    ev, dt = aggregate_global_element_value_domain([sex_desc, sex_desc], "CS")
    assert ev == ("M", "F", "O")
    assert dt == ()

    # Defined Terms only -> populated in defined_terms
    sv_desc = (
        "Variant of the Scanning Sequence.\nDefined Terms:\n"
        "SK\nsegmented k-space\nMTC\nmagnetization transfer contrast\nNONE\nno sequence"
    )
    ev_sv, dt_sv = aggregate_global_element_value_domain([sv_desc], "CS")
    assert ev_sv == ()
    assert dt_sv == ("SK", "MTC", "NONE")

    # Module-varying Enumerated Values (e.g., Modality / PhotometricInterpretation) -> suppressed globally
    ev_mod, dt_mod = aggregate_global_element_value_domain(
        [
            "Enumerated Values:\nCT",
            "Enumerated Values:\nMR",
            "See Section C.7.3.1.1.1 for Defined Terms.",
        ],
        "CS",
    )
    assert ev_mod == ()
    assert dt_mod == ()

    # Single module with Enumerated Values + another module referencing "Defined Terms" -> suppressed globally
    ev_mixed, dt_mixed = aggregate_global_element_value_domain(
        [
            "Enumerated Values:\nMONOCHROME2",
            "See Section C.7.6.3.1.2 for Defined Terms.",
        ],
        "CS",
    )
    assert ev_mixed == ()
    assert dt_mixed == ()

    # Positional Value 1 section skipped
    pos_desc = "For Value 1:\nEnumerated Values:\nORIGINAL\nDERIVED"
    assert parse_description_value_domain(pos_desc, "CS") == ((), ())

    # Integer VR accepts hex/dec tokens
    pr_desc = "Data representation.\nEnumerated Values:\n0000H\nunsigned integer\n0001H\n2's complement"
    assert parse_description_value_domain(pr_desc, "US") == (("0000H", "0001H"), ())


def test_detect_dicom_edition_from_references() -> None:
    assert detect_dicom_edition_from_references({"u1": "PS3.3 2022b and 2024a", "u2": "2023d"}) == "2024a"
    assert detect_dicom_edition_from_references({"u1": "No edition year here"}) is None


@pytest.mark.skipif(not DATA_SOURCE_DICOM_DIR.exists(), reason="Local Innolitics data-source/dicom not present")
def test_real_innolitics_seed_spot_checks() -> None:
    m2a = json.loads((DATA_SOURCE_DICOM_DIR / "module_to_attributes.json").read_text(encoding="utf-8"))
    by_mod_tag = {(row["moduleId"], row["tag"]): row for row in m2a if row["path"].count(":") == 1}

    # VOI LUT WindowWidth -> TAG_PRESENT(00281050)
    ww = by_mod_tag[("voi-lut", "(0028,1051)")]
    assert parse_structured_condition(strip_html_to_text(ww["description"])) == ConditionExpr(
        operator=ConditionOperator.TAG_PRESENT,
        tag="00281050",
    )

    # MR Image InversionTime -> TAG_EQUALS(00180020, "IR")
    ti = by_mod_tag[("mr-image", "(0018,0082)")]
    assert parse_structured_condition(strip_html_to_text(ti["description"])) == ConditionExpr(
        operator=ConditionOperator.TAG_EQUALS,
        tag="00180020",
        value="IR",
    )

    # General Image ContentDate -> prose-only (None)
    cd = by_mod_tag[("general-image", "(0008,0023)")]
    assert parse_structured_condition(strip_html_to_text(cd["description"])) is None

    # Patient PatientSpeciesDescription -> mixed non-human prose + tag (must stay None)
    psd = by_mod_tag[("patient", "(0010,2201)")]
    assert parse_structured_condition(strip_html_to_text(psd["description"])) is None
