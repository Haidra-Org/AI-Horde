# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unit coverage for ``PromptChecker`` suspicion scoring.

The compiled filters normally come from the database via redis. These tests pin
known regexes onto the shared checker and freeze its refresh window, so the
scoring rules (one point per filter group, emoji triggers on ``filter_10``,
single-filter targeting) are exercised without any moderation data.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
import regex as re

from horde.argparser import args
from horde.detection import REPLACEMENT_PASS_LIMIT, prompt_checker, replace_longest_matches


@pytest.fixture
def checker(monkeypatch):
    monkeypatch.setattr(args, "disable_filters", False)
    monkeypatch.setattr(prompt_checker, "next_refresh", datetime.utcnow() + timedelta(days=1))
    monkeypatch.setattr(
        prompt_checker,
        "compiled",
        {
            "filter_10": re.compile(r"zebracorn", re.IGNORECASE),
            "filter_11": re.compile(r"quixotle", re.IGNORECASE),
            "filter_20": re.compile(r"vermillex", re.IGNORECASE),
        },
    )
    return prompt_checker


def test_clean_prompt_is_not_suspicious(checker):
    assert checker("a perfectly ordinary prompt") == (0, [])


def test_first_group_filter_scores_once(checker):
    suspicion, matches = checker("this is zebracorn content")
    assert suspicion == 1
    assert matches == ["zebracorn"]


def test_second_filter_of_first_group_scores(checker):
    suspicion, matches = checker("this is quixotle content")
    assert suspicion == 1
    assert matches == ["quixotle"]


def test_both_groups_matching_scores_twice(checker):
    suspicion, matches = checker("zebracorn and vermillex")
    assert suspicion == 2
    assert matches == ["zebracorn", "vermillex"]


def test_child_emoji_triggers_first_group(checker):
    suspicion, matches = checker("an otherwise clean prompt 👧")
    assert suspicion == 1
    assert matches == ["👧"]


def test_unrelated_emoji_does_not_trigger(checker):
    assert checker("an otherwise clean prompt 🚀") == (0, [])


def test_emoji_does_not_affect_later_group_filters(checker):
    """Emoji only gate ``filter_10``; other filters score off their regex alone."""
    suspicion, matches = checker("🚀 vermillex 🚀")
    assert suspicion == 1
    assert matches == ["vermillex"]


def test_child_emoji_and_second_group_score_together(checker):
    suspicion, matches = checker("👧 vermillex")
    assert suspicion == 2
    assert matches == ["👧", "vermillex"]


def test_targeted_filter_id_ignores_other_filters(checker):
    assert checker("quixotle and vermillex", 10) == (0, [])
    assert checker("vermillex", 20)[0] == 1


def test_negative_prompt_is_excluded_from_scan(checker):
    assert checker("clean prompt###zebracorn") == (0, [])


def test_disabled_filters_short_circuit(checker, monkeypatch):
    monkeypatch.setattr(args, "disable_filters", True)
    assert checker("zebracorn and vermillex") == (0, [])


def _replacement_rows(*rows):
    return [
        {
            "regex": re.compile(pattern, re.IGNORECASE),
            "replacement": replacement,
        }
        for pattern, replacement in rows
    ]


OVERLAPPING_ROWS = (
    ("zebracorn", "horse"),
    ("little", "small"),
    ("little zebracorn", "foal"),
    ("very little zebracorn", "newborn"),
    (r"\bzebracorn herd\b", "herd"),
)
"""Rows where the text of one row contains the text of another."""


@pytest.mark.parametrize(
    ("prompt", "replaced"),
    [
        ("a little zebracorn and a zebracorn", "a foal and a horse"),
        ("a very little zebracorn", "a newborn"),
        ("zebracorn herd of zebracorn herds", "herd of horse herds"),
        ("little else", "small else"),
        ("belittle zebracorns", "befoals"),
        ("nothing to replace", "nothing to replace"),
    ],
)
def test_replacement_takes_the_longest_match_in_any_row_order(prompt, replaced):
    assert replace_longest_matches(prompt, _replacement_rows(*OVERLAPPING_ROWS)) == replaced
    assert replace_longest_matches(prompt, _replacement_rows(*reversed(OVERLAPPING_ROWS))) == replaced


def test_replacement_takes_the_leftmost_match_when_matches_overlap_partly():
    rows = _replacement_rows(("zebracorn foal", "young"), ("little zebracorn", "small"))
    assert replace_longest_matches("a little zebracorn foal", rows) == "a small foal"


def test_replacement_of_equal_matches_uses_the_earlier_row():
    rows = _replacement_rows(("zebracorn", "horse"), ("zebracor[n]", "pony"))
    assert replace_longest_matches("a zebracorn", rows) == "a horse"


SPACE_CONSUMING_ROWS = (
    ("( |^)zebracorn( |$)", " horse "),
    ("( |^)quixotle( |$)", " mill "),
    ("( |^)vermillex( |$)", " red "),
)
"""Rows that match the space on either side of their word, so two matches one space apart overlap."""


@pytest.mark.parametrize(
    ("prompt", "replaced"),
    [
        ("zebracorn quixotle", " horse mill "),
        ("a zebracorn quixotle vermillex b", "a horse mill red b"),
        ("zebracorn zebracorn zebracorn zebracorn", " horse horse horse horse "),
        ("a zebracorn b quixotle c", "a horse b mill c"),
    ],
)
def test_matches_that_share_a_space_are_all_replaced_in_any_row_order(prompt, replaced):
    assert replace_longest_matches(prompt, _replacement_rows(*SPACE_CONSUMING_ROWS)) == replaced
    assert replace_longest_matches(prompt, _replacement_rows(*reversed(SPACE_CONSUMING_ROWS))) == replaced


def test_no_row_matches_the_replaced_prompt_when_matches_share_a_space():
    rows = _replacement_rows(*SPACE_CONSUMING_ROWS)
    replaced = replace_longest_matches("zebracorn quixotle vermillex zebracorn", rows)
    assert not any(row["regex"].search(replaced) for row in rows)


def test_text_written_by_a_replacement_is_matched_by_the_next_pass():
    rows = _replacement_rows(("zebracorn", "quixotle"), ("quixotle", "vermillex"))
    assert replace_longest_matches("zebracorn and quixotle", rows) == "vermillex and vermillex"


def test_replacement_that_its_own_row_matches_stops_at_the_pass_limit():
    rows = _replacement_rows(("zebracorn", "zebracorn foal"))
    assert replace_longest_matches("a zebracorn", rows) == "a zebracorn" + " foal" * REPLACEMENT_PASS_LIMIT


def test_replacement_template_reads_the_groups_of_its_own_row():
    rows = _replacement_rows(("(quix)otle", "none"), (r"(zebra)(?P<tail>corn)", r"\g<tail>\1"))
    assert replace_longest_matches("a zebracorn", rows) == "a cornzebra"


def test_row_with_a_lookbehind_sees_the_text_before_an_earlier_replacement():
    rows = _replacement_rows(("quixotle", "x"), ("(?<=quixotle )zebracorn", "horse"))
    assert replace_longest_matches("quixotle zebracorn and zebracorn", rows) == "x horse and zebracorn"


@pytest.mark.parametrize(
    ("pattern", "replaced"),
    [
        ("x*", "a zebracorn q"),
        (r"\b", "a zebracorn q"),
        ("zebracorn|", "a - q"),
    ],
)
def test_empty_matches_are_not_replaced(pattern, replaced):
    rows = _replacement_rows((pattern, "-"), ("quixotle", "q"))
    assert replace_longest_matches("a zebracorn quixotle", rows) == replaced


def test_missing_replacement_deletes_the_match():
    rows = _replacement_rows(("zebracorn ", None), ("quixotle", ""))
    assert replace_longest_matches("a zebracorn quixotle here", rows) == "a  here"


def test_replacement_filter_replaces_the_normalized_prompt_and_keeps_the_negative_part(checker, monkeypatch):
    monkeypatch.setattr(checker, "replacements", _replacement_rows(("zebracorn", "horse"), ("little zebracorn", "foal")))
    replaced = checker.apply_replacement_filter("A (little:1.2) zebracorn, and a zebracorn###blurry")
    assert replaced == "A foal and a horse###child, infant, underage, immature, teenager, tween, blurry"


def test_replacement_filter_returns_none_when_nothing_is_left(checker, monkeypatch):
    monkeypatch.setattr(checker, "replacements", _replacement_rows(("zebracorn", "")))
    assert checker.apply_replacement_filter("zebracorn") is None
