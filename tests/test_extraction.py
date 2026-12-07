"""Tests for source-code extraction from published algorithm text."""

from __future__ import annotations

from concept_mapper.extraction import extract_codes

SENTINEL_STYLE = """
<h2>Type 2 Diabetes</h2>
<p>Patients were identified using the following diagnosis codes.</p>
<table>
<tr><th>Concept</th><th>Code</th><th>Vocabulary</th></tr>
<tr><td>Type 2 diabetes mellitus without complications</td><td>250.00</td><td>ICD-9-CM</td></tr>
<tr><td>Type 2 diabetes mellitus with ketoacidosis</td><td>E11.10</td><td>ICD-10-CM</td></tr>
</table>
<p>ICD-10-CM codes E11.9, E11.65 and E11.21 were included. ICD-9-CM 250.02 was also included.</p>
"""


def codes(result) -> list[str]:
    return [c.code for c in result.codes]


def test_extracts_codes_with_evidence():
    result = extract_codes(SENTINEL_STYLE)
    found = codes(result)
    assert "250.00" in found
    assert "E11.10" in found
    assert "E11.9" in found
    assert "E11.65" in found
    candidate = next(c for c in result.codes if c.code == "E11.65")
    assert candidate.vocabulary_id == "ICD10CM"
    assert candidate.confidence == "explicit"
    assert "E11.65" in candidate.snippet
    assert candidate.start >= 0 and candidate.end > candidate.start


def test_table_rows_are_attributed_to_their_vocabulary():
    result = extract_codes(SENTINEL_STYLE)
    by_code = {c.code: c for c in result.codes}
    assert by_code["250.00"].vocabulary_id == "ICD9CM"
    assert by_code["E11.10"].vocabulary_id == "ICD10CM"


def test_counts_in_prose_are_not_codes():
    text = (
        "We followed 300 patients. ICD-10-CM: I50.20, I50.30. "
        "Tables 3 and 12 contain 2016 enrolments."
    )
    found = codes(extract_codes(text))
    # A labelled list is cut at the sentence end, so its first code is taken and
    # the next sentence's counts are not; a list without a full stop keeps all.
    assert "I50.20" in found
    same_list = codes(extract_codes("ICD-10-CM: I50.20, I50.30"))
    assert "I50.30" in same_list
    assert "300" not in found
    assert "2016" not in found


def test_ambiguous_numeric_requires_context():
    # A bare three-digit code with no cue, list or table is a number.
    assert "123" not in codes(extract_codes("This affected 123 people in total."))
    # Quoted or bracketed digits are codes, not counts.
    assert "123" in codes(extract_codes('The code "123" was used.'))


def test_verification_marks_missing_codes_unverified():
    def verify(pairs):
        return {"E11.9": {"ICD10CM"}}

    result = extract_codes(
        "ICD-10-CM E11.9 and E99.999; ICD9CM 250.00", verify=verify
    )
    by_code = {c.code: c for c in result.codes}
    assert by_code["E11.9"].verified is True
    assert by_code["E11.9"].matched_vocabulary == "ICD10CM"
    assert by_code["E99.999"].verified is False
    assert by_code["E99.999"].confidence == "unverified"


def test_dotted_candidates_are_grouped_by_matched_vocabulary():
    """Grouping key is (matched vocabulary, undotted code).

    ``250.0`` and ``250.00`` are *different* groupings here because the undotted
    forms differ; the mapping engine resolves both spellings of an ICD-9 code to
    the same source concept later, so neither is lost.
    """
    import concept_mapper.extraction as extraction_module

    result = extraction_module.extract_codes("ICD-9-CM: 250.0, 250.00")
    codes = [c.code for c in result.codes]
    assert codes == ["250.0", "250.00"]
    # Unverified candidates carry the shape-derived vocabulary, which is what the
    # grouping key uses; both spellings agree on it.
    assert {c.vocabulary_id for c in result.codes} == {"ICD9CM"}


def test_unverified_candidates_are_not_called_explicit():
    result = extract_codes("ICD-10-CM E99.999", verify=lambda pairs: {})
    assert result.codes[0].confidence == "unverified"
    assert result.codes[0].verified is False


def test_vocabulary_filter_limits_results():
    text = "ICD-10-CM E11.9; ICD-9-CM 250.00"
    only10 = extract_codes(text, ["ICD10CM"])
    assert codes(only10) == ["E11.9"]
    only9 = extract_codes(text, ["ICD9CM"])
    assert codes(only9) == ["250.00"]


def test_require_cue_drops_unlabelled_codes():
    text = "E11.9 was used. ICD-10-CM F32.9 was also used."
    relaxed = codes(extract_codes(text))
    assert "E11.9" in relaxed
    strict = codes(extract_codes(text, require_cue=True))
    assert "E11.9" not in strict
    assert "F32.9" in strict


def test_no_codes_gives_actionable_note():
    result = extract_codes("There are no codes in this sentence at all.")
    assert result.codes == []
    assert result.notes and "No codes matched" in result.notes[0]


def test_loinc_codes_are_optional():
    text = "HbA1c is LOINC 4548-4 and creatinine is 2160-0."
    found = codes(extract_codes(text, ["ICD10CM", "ICD9CM", "LOINC"]))
    assert "4548-4" in found


def test_extraction_output_is_json_ready():
    payload = extract_codes("ICD-10-CM E11.9").as_dict()
    assert payload["codes"][0]["code"] == "E11.9"
    assert "by_vocabulary" in payload
