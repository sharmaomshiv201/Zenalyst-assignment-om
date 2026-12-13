"""Unit tests for the rules. No database: these pin down what the service means by each rule."""
import datetime as dt

import pytest

from schoolsync import rules
from schoolsync.rules import CheckResult, Column, cast_value, classify_change, is_empty


def col(name, meaning="other", type_="text", empty=False, pid=False, fmt=None, ev=()):
    return Column(name, meaning, type_, empty, pid, fmt, tuple(ev))


# ------------------------------------------------------------------------------------------ emptiness

@pytest.mark.parametrize("raw, empties, expected", [
    (None, (), True),                 # missing
    ("", (), True),
    ("   ", (), True),
    (" \t ", (), True),          # non-breaking space from a spreadsheet
    ("AB", ("AB",), True),
    ("  AB  ", ("AB",), True),        # trimmed before the comparison
    ("ab", ("AB",), False),           # exact, case-sensitive
    ("0", (), False),
    ("AB", (), False),
])
def test_is_empty(raw, empties, expected):
    assert is_empty(raw, empties) is expected


# ------------------------------------------------------------------------------------------ casting

@pytest.mark.parametrize("value, ok", [
    ("12", True), ("-12", True), ("+7", True), ("0078", True), ("0", True),
    ("12.5", False), ("1,000", False), ("1e3", False), ("--1", False), ("12 3", False), ("abc", False),
    ("123456789012345678", True),             # 18 digits
    ("1234567890123456789", False),           # 19 digits: beyond the limit
    ("000000000000000000000012", True),       # leading zeros do not count towards the limit
    ("١٢", False),                  # Arabic-Indic digits are not digits here
])
def test_integer_casting(value, ok):
    assert cast_value(value, "integer")[0] is ok


@pytest.mark.parametrize("value, ok", [
    ("78.5", True), (".5", True), ("100", True), ("-0.25", True), ("+3.0", True),
    ("5.", False), (".", False), ("1e3", False), ("1,5", False), ("1.2.3", False), ("", False),
])
def test_decimal_casting(value, ok):
    assert cast_value(value, "decimal")[0] is ok


@pytest.mark.parametrize("value, expected", [
    ("Y", True), ("yes", True), ("TRUE", True), ("t", True), ("1", True),
    ("N", False), ("No", False), ("false", False), ("F", False), ("0", False),
])
def test_boolean_casting(value, expected):
    assert cast_value(value, "boolean") == (True, expected)


@pytest.mark.parametrize("value", ["maybe", "2", "yep", "present"])
def test_boolean_rejects_other_words(value):
    assert cast_value(value, "boolean")[0] is False


@pytest.mark.parametrize("value, fmt, expected", [
    ("05/07/2026", "DD/MM/YYYY", dt.date(2026, 7, 5)),
    ("05/07/2026", "MM/DD/YYYY", dt.date(2026, 5, 7)),
    ("05-07-2026", "DD-MM-YYYY", dt.date(2026, 7, 5)),
    ("07-05-2026", "MM-DD-YYYY", dt.date(2026, 7, 5)),
    ("2026-07-05", "YYYY-MM-DD", dt.date(2026, 7, 5)),
    ("05-Jul-2026", "DD-Mon-YYYY", dt.date(2026, 7, 5)),
    ("05-JUL-2026", "DD-Mon-YYYY", dt.date(2026, 7, 5)),
    ("29/02/2024", "DD/MM/YYYY", dt.date(2024, 2, 29)),      # leap year
    ("29/02/2000", "DD/MM/YYYY", dt.date(2000, 2, 29)),      # divisible by 400
])
def test_valid_dates(value, fmt, expected):
    assert cast_value(value, "date", fmt) == (True, expected)


@pytest.mark.parametrize("value, fmt", [
    ("29/02/2023", "DD/MM/YYYY"), ("29/02/1900", "DD/MM/YYYY"),       # not leap years
    ("31/04/2026", "DD/MM/YYYY"), ("00/01/2026", "DD/MM/YYYY"), ("01/13/2026", "DD/MM/YYYY"),
    ("5/7/2026", "DD/MM/YYYY"),                                       # must match the format exactly
    ("05-07-2026", "DD/MM/YYYY"),                                     # wrong separator
    ("2026-07-05", "DD/MM/YYYY"), ("05/07/26", "DD/MM/YYYY"),
    ("05-Foo-2026", "DD-Mon-YYYY"), ("05-July-2026", "DD-Mon-YYYY"),
    ("0000-01-01", "YYYY-MM-DD"),
    ("05/07/2026", "YYYY/MM/DD"),                                     # unknown format: nothing converts
])
def test_invalid_dates(value, fmt):
    assert cast_value(value, "date", fmt)[0] is False


def test_text_always_converts_and_is_trimmed():
    assert cast_value("  hello  ", "text") == (True, "hello")


# ------------------------------------------------------------------------------------------ judgement checks

@pytest.mark.parametrize("value, expected", [
    ("000123", True), ("07.5", True), ("-007", True), ("0", False), ("0.5", False), ("123", False), ("10", False),
])
def test_leading_zeros(value, expected):
    assert rules.has_leading_zero(value) is expected


@pytest.mark.parametrize("value, fmt, expected", [
    ("05/06/2026", "DD/MM/YYYY", True),     # could be 5 June or 6 May
    ("05/05/2026", "DD/MM/YYYY", True),     # day equals month: nothing shows which order is right
    ("25/06/2026", "DD/MM/YYYY", False),    # 25 cannot be a month
    ("06/25/2026", "DD/MM/YYYY", False),    # not valid under the format at all
    ("2026-06-05", "YYYY-MM-DD", False),    # swap does not apply
    ("31/12/2026", "DD/MM/YYYY", False),
])
def test_date_ambiguity(value, fmt, expected):
    assert rules.date_is_ambiguous(value, fmt) is expected


def test_failure_rate_threshold_is_one_in_a_thousand():
    assert rules.type_cast_passes(1, 1000) and not rules.type_cast_passes(2, 1000)
    assert rules.type_cast_passes(125, 250000) and not rules.type_cast_passes(160, 20000)
    assert rules.type_cast_passes(0, 0)


def test_date_ambiguous_fails_only_when_every_value_is_ambiguous():
    assert rules.date_ambiguous_passes(0, 0)
    assert rules.date_ambiguous_passes(10, 9)
    assert not rules.date_ambiguous_passes(10, 10)


# ------------------------------------------------------------------------------------------ decisions

def make_check(name, passed, column=None):
    return CheckResult(name, column, passed, 1, 0 if passed else 1)


def test_decision_rejected_when_a_column_is_missing():
    checks = [make_check("column_exists", False, "X"), make_check("not_empty", False, "X")]
    assert rules.decide(checks, False) == "rejected"


def test_decision_needs_review_for_any_other_failure_or_a_person_change():
    assert rules.decide([make_check("type_cast", False, "X")], False) == "needs_review"
    assert rules.decide([make_check("leading_zeros", False, "X")], False) == "needs_review"
    assert rules.decide([make_check("id_present", True)], True) == "needs_review"
    assert rules.decide([make_check("id_present", True)], False) == "approved"


def test_failure_rate_is_failed_over_checked():
    assert CheckResult("type_cast", "X", True, 20000, 160).failure_rate == pytest.approx(0.008)
    assert CheckResult("type_cast", "X", True, 0, 0).failure_rate == 0.0


# ------------------------------------------------------------------------------------------ change types

BASE = [col("Code", "student_id", pid=True), col("Marks", "marks", "integer")]


def test_first_version():
    assert classify_change(None, BASE) == rules.Change("first_version", False)


def test_identical_design_is_no_change_and_confidence_is_ignored():
    again = [Column("Code", "student_id", "text", False, True, confidence=0.4),
             Column("Marks", "marks", "integer", False, False, confidence=0.9)]
    assert classify_change(BASE, again).change_type is None
    assert classify_change(BASE, list(reversed(BASE))).change_type is None      # order is not design


def test_column_added():
    new = BASE + [col("House", "house", empty=True)]
    assert classify_change(BASE, new) == rules.Change("column_added", False)


def test_adding_an_id_column_needs_a_person():
    new = BASE + [col("Section", "section", pid=True)]
    assert classify_change(BASE, new) == rules.Change("column_added", True)


def test_column_removed_needs_a_person_only_if_it_was_required():
    old = BASE + [col("House", "house", empty=True)]
    assert classify_change(old, BASE) == rules.Change("column_removed", False)
    assert classify_change(BASE, [BASE[0]]) == rules.Change("column_removed", True)       # Marks was required


def test_removing_an_id_column_needs_a_person():
    old = [col("Code", "student_id", pid=True), col("Sec", "section", empty=True, pid=True)]
    assert classify_change(old, [old[0]]) == rules.Change("column_removed", True)


def test_rename_keeps_the_id():
    new = [col("Admission No", "student_id", pid=True), BASE[1]]
    assert classify_change(BASE, new) == rules.Change("column_renamed", False)


def test_rename_with_a_changed_type_is_not_a_rename():
    new = [BASE[0], col("Score", "marks", "decimal")]
    assert classify_change(BASE, new).change_type == "other"


def test_type_widened_integer_to_decimal():
    new = [BASE[0], col("Marks", "marks", "decimal")]
    assert classify_change(BASE, new) == rules.Change("type_widened", False)


@pytest.mark.parametrize("old_type, new_type", [("decimal", "integer"), ("text", "integer"), ("integer", "text")])
def test_other_type_changes_are_other(old_type, new_type):
    old = [BASE[0], col("Marks", "marks", old_type)]
    new = [BASE[0], col("Marks", "marks", new_type)]
    assert classify_change(old, new) == rules.Change("other", True)


def test_widening_plus_another_field_change_is_other():
    new = [BASE[0], col("Marks", "marks", "decimal", empty=True)]
    assert classify_change(BASE, new) == rules.Change("other", True)


def test_any_other_field_change_is_other():
    assert classify_change(BASE, [BASE[0], col("Marks", "marks", "integer", ev=("AB",))]).change_type == "other"
    assert classify_change(BASE, [BASE[0], col("Marks", "max_marks", "integer")]).change_type == "other"
    assert classify_change(BASE, [col("Code", "student_id"), BASE[1]]).change_type == "other"      # ID flag dropped


def test_date_format_is_part_of_the_design_only_for_dates():
    d1, d2 = col("D", "date", "date", fmt="DD/MM/YYYY"), col("D", "date", "date", fmt="MM/DD/YYYY")
    assert classify_change([BASE[0], d1], [BASE[0], d2]).change_type == "other"
    t1, t2 = col("T", "remarks", "text", fmt="x"), col("T", "remarks", "text", fmt="y")
    assert classify_change([BASE[0], t1], [BASE[0], t2]).change_type is None
