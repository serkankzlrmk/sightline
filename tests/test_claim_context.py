"""
Tests for sightline_read.claim_context: the pure context check that compares the
words around a found figure with the words around the claim's figure.

No database and no network; every input is a literal string.
"""

import re

import pytest

from sightline_read import claim_context as cc
from sightline_read import corpus


def _spans(text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in re.finditer(r"%?\d+(?:[.,]\d+)?%?", text)]


def _claim(text: str) -> cc.ClaimSide:
    sides = cc.claim_sides(text, _spans(text))
    assert len(sides) >= 1
    return sides[0]


def _pop(*members: str) -> tuple:
    return ("population", frozenset(members))


# ── Stemming, folding and stopwords ─────────────────────────────────────────


@pytest.mark.parametrize(
    "word, expected",
    [
        ("returnees", "returnee"),
        ("refugees", "refugee"),
        ("displaced", "displac"),
        ("classes", "class"),
        ("communities", "communiti"),
        ("community", "communiti"),
        ("hosting", "host"),
        ("returned", "return"),
        ("girls", "girl"),
        ("women", "women"),
        ("status", "status"),
        ("crisis", "crisis"),
        ("need", "need"),
    ],
)
def test_stem_is_light_and_keeps_short_or_s_ending_words(word, expected):
    assert cc.stem(word) == expected


def test_fold_removes_turkish_diacritics_and_dotted_capitals():
    assert cc.fold("Mültecilerin") == "multecilerin"
    assert cc.fold("İÇİNDE") == "icinde"
    assert cc.fold("yerinden edilmiş") == "yerinden edilmis"


def test_extra_stopwords_extend_the_corpus_list_and_the_alias_is_public():
    assert corpus.STOPWORDS is corpus._STOPWORDS
    assert "of" in corpus.STOPWORDS
    assert "million" in cc.STOPWORDS_EXTRA


# ── Qualifier groups ────────────────────────────────────────────────────────


def test_longest_alias_wins_over_its_shorter_part():
    side = _claim("8% of IDP returnees lack documents")
    assert side.qualifiers == (("population", "IDP returnees"),)
    assert _claim("8% of IDPs need shelter").qualifiers == (("population", "IDPs"),)


def test_man_made_is_not_the_men_group():
    assert _claim("5% of man-made disasters were reported").qualifiers == ()


def test_host_and_hosting_community_are_one_member():
    assert _claim("6% of host community members").qualifiers == (("population", "host community"),)
    assert _claim("6% of hosting communities").qualifiers == (("population", "host community"),)


def test_sex_and_age_groups_are_read():
    assert _claim("12% of women lack documents").qualifiers == (("sex_age", "women"),)
    assert _claim("3% of girls are out of school").qualifiers == (("sex_age", "girls"),)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("8% coverage in 2025", ("year", "2025")),
        ("8% coverage in Q3 2025", ("quarter", "Q3")),
        ("8% coverage in the third quarter", ("quarter", "Q3")),
        ("8% coverage in the 3. çeyrek", ("quarter", "Q3")),
    ],
)
def test_year_and_quarter_qualifiers(text, expected):
    assert expected in _claim(text).qualifiers


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Geri dönen mültecilerin %10'u belgesiz", ("population", "refugee returnees")),
        ("Ülke içinde yerinden edilmiş %10 kişi", ("population", "IDPs")),
        ("%6 ev sahibi topluluk", ("population", "host community")),
    ],
)
def test_turkish_aliases_are_prefix_matched_on_folded_words(text, expected):
    assert expected in _claim(text).qualifiers


# ── Claim sides: segmentation and terms ─────────────────────────────────────


def test_claim_english_like_needs_stopword_share():
    assert _claim("8% of refugee returnees lack civil documentation").english_like is True
    assert _claim("Geri dönen mültecilerin %10'u belgesiz").english_like is False


def test_claim_terms_skip_stopwords_qualifiers_and_figures():
    side = _claim("8% of refugee returnees lack civil documentation")
    assert [surface for surface, _ in side.terms] == ["lack", "civil", "documentation"]


def test_label_after_segment_is_used_for_a_single_figure_claim():
    side = _claim("18% of refugee returnees lack civil documentation")
    assert side.qualifiers == (("population", "refugee returnees"),)


def test_each_figure_of_a_multi_figure_claim_gets_its_own_group():
    text = "8% of refugee returnees and 10% of IDP returnees lack civil documentation"
    sides = cc.claim_sides(text, _spans(text))
    assert [s.qualifiers for s in sides] == [
        (("population", "refugee returnees"),),
        (("population", "IDP returnees"),),
    ]


def test_ambiguous_claim_skips_groups_with_two_members():
    text = "Among refugee returnees, 8% lacked documents, compared with 10% of IDP returnees."
    sides = cc.claim_sides(text, _spans(text))
    assert all(side.qualifiers == () for side in sides)


def test_segment_members_before_and_after_a_figure():
    text = "Refugee returnees 8% | IDP returnees 10%"
    assert cc.segment_members(text, _spans(text)) == [
        {("population", "refugee returnees")},
        {("population", "IDP returnees")},
    ]


def test_segment_members_is_none_when_a_segment_has_no_member():
    text = "Among refugee returnees, 8% lacked documents, compared with 10% of IDP returnees."
    assert cc.segment_members(text, _spans(text)) is None


# ── Passage sides: layout bases ─────────────────────────────────────────────


def _passage(text: str, figure_index: int) -> cc.PassageSide:
    passage = cc.passage_text(text, _spans(text))
    return cc.passage_side(passage, figure_index)


def test_pipe_cell_with_its_own_label_is_table_cell():
    side = _passage("Lack of civil documentation | Refugee returnees 8% | IDP returnees 10%", 1)
    assert side.basis == "table_cell"
    assert side.members == (_pop("IDP returnees"),)
    assert "civil" in side.stems and "documentation" in side.stems


def test_bare_pipe_cell_takes_the_header_cell_of_the_same_column():
    text = "Indicator | Refugee returnees | IDP returnees | Host community\nLack of civil documentation | 8% | 10% | 6%"
    side = _passage(text, 1)
    assert side.basis == "table_column"
    assert side.members == (_pop("IDP returnees"),)
    assert "lack" in side.stems


def test_aligned_values_take_the_header_member_at_the_same_position():
    text = "Indicator Refugee returnees IDP returnees Host community\nLack of civil documentation 8% 10% 6%"
    side = _passage(text, 1)
    assert side.basis == "table_aligned"
    assert side.members == (_pop("IDP returnees"),)


def test_one_value_per_line_under_a_header_is_table_aligned():
    text = "Refugee returnees IDP returnees Host community\n8%\n10%\n6%"
    side = _passage(text, 1)
    assert side.basis == "table_aligned"
    assert side.members == (_pop("IDP returnees"),)


def test_extra_column_breaks_alignment_and_the_row_is_ambiguous():
    text = "Indicator Total Refugee returnees IDP returnees Host community\nLack of civil documentation 12% 8% 10% 6%"
    side = _passage(text, 1)
    assert side.basis == "table_row"
    assert side.members == (_pop("refugee returnees", "IDP returnees", "host community"),)


def test_inline_figures_are_segmented_on_their_line():
    text = "Lack of civil documentation Refugee returnees 8% IDP returnees 10% Host community 6%"
    side = _passage(text, 1)
    assert side.basis == "segment"
    assert side.members == (_pop("IDP returnees"),)


def test_bare_value_with_a_label_line_above_is_label_above():
    side = _passage("Refugee returnees\n8%", 0)
    assert side.basis == "table_aligned"
    text = "Lack of civil documentation\n8%"
    side = _passage(text, 0)
    assert side.basis == "label_above"
    assert side.members == ()


def test_prose_figure_is_the_sentence_window():
    side = _passage("Funding coverage reached 8.2% of requirements. Water points were rehabilitated.", 0)
    assert side.basis == "sentence"
    assert "fund" in side.stems and "coverage" in side.stems
    assert "water" not in side.stems


def test_prose_with_two_figures_and_no_segment_is_sentence_ambiguous():
    side = _passage("Among refugee returnees, 8% lacked civil documentation, compared with 10% of IDP returnees.", 1)
    assert side.basis == "sentence"
    assert side.members == (_pop("refugee returnees", "IDP returnees"),)


def test_long_lines_are_not_treated_as_tables():
    long_line = "Refugee returnees 8% " + "word " * 120 + "IDP returnees 10%"
    side = _passage(long_line, 1)
    assert side.basis == "sentence"


# ── Comparison ──────────────────────────────────────────────────────────────

CLAIM_TERMS = (("lack", "lack"), ("civil", "civil"), ("documentation", "documentation"))
PASSAGE_TERMS = frozenset({"lack", "civil", "documentation"})


def _side(qualifiers, terms=CLAIM_TERMS, english=True) -> cc.ClaimSide:
    return cc.ClaimSide(terms=terms, qualifiers=qualifiers, english_like=english)


def _psg(members=(), stems=PASSAGE_TERMS, basis="table_cell") -> cc.PassageSide:
    return cc.PassageSide(basis=basis, members=tuple(members), stems=frozenset(stems))


def test_other_group_next_to_the_figure_is_a_conflict():
    result = cc.compare(_side((("population", "refugee returnees"),)), _psg([_pop("IDP returnees")]))
    assert result.status == "conflicting"
    assert result.conflicts == (("refugee returnees", "IDP returnees"),)
    assert result.basis == "table_cell"


def test_year_conflict_is_a_conflict():
    result = cc.compare(
        _side((("year", "2025"),)),
        _psg([("year", frozenset({"2024"}))], basis="table_cell"),
    )
    assert result.status == "conflicting"
    assert result.conflicts == (("2025", "2024"),)


def test_several_population_members_near_the_figure_cap_at_weak():
    result = cc.compare(
        _side((("population", "refugee returnees"),)),
        _psg([_pop("refugee returnees", "IDP returnees")]),
    )
    assert result.status == "weak"
    assert result.reason == "several groups named near the figure"


def test_several_years_near_the_figure_are_not_capped():
    result = cc.compare(
        _side((("year", "2025"),), terms=()),
        _psg([("year", frozenset({"2024", "2025"}))], basis="sentence"),
    )
    assert result.status == "unverified"
    assert result.reason == "no claim terms to compare"


def test_matching_group_with_shared_words_is_consistent():
    result = cc.compare(_side((("population", "refugee returnees"),)), _psg([_pop("refugee returnees")]))
    assert result.status == "consistent"
    assert result.terms_found == ("lack", "civil", "documentation")
    assert result.terms_missing == ()


def test_matching_group_without_shared_words_is_weak():
    result = cc.compare(
        _side((("population", "refugee returnees"),)),
        _psg([_pop("refugee returnees")], stems={"unrelated"}),
    )
    assert result.status == "weak"
    assert result.terms_missing == ("lack", "civil", "documentation")


def test_matching_group_in_a_non_english_claim_is_consistent():
    result = cc.compare(
        _side((("population", "refugee returnees"),), terms=(("belgesiz", "belgesiz"),), english=False),
        _psg([_pop("refugee returnees")], stems=set()),
    )
    assert result.status == "consistent"


def test_no_signal_with_shared_words_is_consistent_and_few_shared_words_weak():
    assert cc.compare(_side(()), _psg()).status == "consistent"
    assert cc.compare(_side((), terms=(("a1", "a1"), ("b2", "b2"))), _psg(stems=set())).status == "weak"


def test_no_signal_in_a_non_english_claim_is_unverified_with_reason():
    result = cc.compare(_side((), terms=(("belgesiz", "belgesiz"),), english=False), _psg())
    assert result.status == "unverified"
    assert result.reason == "claim language not comparable; only known qualifiers were checked"


def test_no_signal_and_no_terms_is_unverified_with_reason():
    result = cc.compare(_side((), terms=()), _psg())
    assert result.status == "unverified"
    assert result.reason == "no claim terms to compare"


def test_conflict_wins_over_match_for_another_figure_group():
    result = cc.compare(
        _side((("population", "refugee returnees"), ("sex_age", "women"))),
        _psg([_pop("IDP returnees"), ("sex_age", frozenset({"women"}))]),
    )
    assert result.status == "conflicting"
    assert result.conflicts == (("refugee returnees", "IDP returnees"),)


def test_context_statuses_are_fixed():
    assert cc.CONTEXT_STATUSES == ("consistent", "weak", "conflicting", "unverified")
    assert "table_cell" in cc.BASES and "sentence" in cc.BASES


# ── Review fixes: label before a figure, periods, related groups, aliases ────


def _figure_spans(text: str) -> list[tuple[int, int]]:
    """Figure spans as verify.py gives them: bare years are dates, not figures."""
    return [(s, e) for s, e in _spans(text) if not re.fullmatch(r"(19|20)\d{2}", text[s:e])]


def _passage_figures(text: str, figure_index: int) -> cc.PassageSide:
    return cc.passage_side(cc.passage_text(text, _figure_spans(text)), figure_index)


def test_single_figure_is_never_segmented_so_a_leading_label_does_not_decide_it():
    text = "Compared with host communities, 8% of refugee returnees lack documentation."
    assert cc.segment_members(text, _figure_spans(text)) is None
    side = _passage_figures(text, 0)
    assert side.basis == "sentence"
    assert side.members == (_pop("host community", "refugee returnees"),)


def test_two_figures_read_both_ways_disagree_gives_the_union_for_the_figure():
    text = "In 2025, 40% of women and 30% of men reported."
    sets = cc.segment_members(text, _figure_spans(text))
    assert sets[0] == {("year", "2025"), ("sex_age", "women")}
    assert sets[1] == {("sex_age", "women"), ("sex_age", "men")}


def test_claim_figure_with_two_members_of_one_group_drops_that_group():
    text = "In 2025, 8% of women and 10% of men lack documents."
    sides = cc.claim_sides(text, _figure_spans(text))
    assert ("sex_age", "women") in sides[0].qualifiers
    assert all(group != "sex_age" for group, _ in sides[1].qualifiers)


def test_two_figures_each_with_their_own_year_keep_the_year_conflict():
    text = "In 2025, 30.4 million people need aid; in 2026, 5 million more."
    side = _passage_figures(text, 0)
    assert side.basis == "segment"
    assert side.period_split is True
    assert cc.compare(_side((("year", "2026"),)), side).status == "conflicting"


@pytest.mark.parametrize(
    "claim_member, passage_member",
    [
        ("refugees", "refugee returnees"),
        ("refugee returnees", "refugees"),
        ("IDPs", "IDP returnees"),
        ("IDP returnees", "IDPs"),
    ],
)
def test_generic_and_specific_group_are_related_so_the_context_is_weak(claim_member, passage_member):
    result = cc.compare(_side((("population", claim_member),)), _psg([_pop(passage_member)]))
    assert result.status == "weak"
    assert result.reason == "a related group is named near the figure"
    assert result.conflicts == ()


def test_refugees_and_idps_are_not_related_and_still_conflict():
    result = cc.compare(_side((("population", "refugees"),)), _psg([_pop("IDPs")]))
    assert result.status == "conflicting"


@pytest.mark.parametrize("basis", ["sentence", "segment", "table_row"])
def test_year_or_quarter_mismatch_outside_a_table_is_weak_not_conflict(basis):
    result = cc.compare(
        _side((("year", "2026"), ("quarter", "Q3"))),
        _psg([("year", frozenset({"2025"})), ("quarter", frozenset({"Q2"}))], basis=basis),
    )
    assert result.status == "weak"
    assert result.reason == "a different year or quarter is named near the figure"
    assert result.conflicts == ()


@pytest.mark.parametrize("basis", ["table_cell", "table_column", "table_aligned"])
def test_year_mismatch_in_a_table_still_conflicts(basis):
    result = cc.compare(_side((("year", "2025"),)), _psg([("year", frozenset({"2024"}))], basis=basis))
    assert result.status == "conflicting"


@pytest.mark.parametrize(
    "text, joined",
    [
        ("8% refugee returnees", True),
        ("8% Refugee-returnees", True),
        ("8% Refugees | Returnees", False),
        ("8% Refugees\nReturnees", True),
        ("8% refugee\nreturnees", True),
        ("8% Refugees \n Returnees", True),
        ("8% Refugees-\nReturnees", True),
        ("8% Refugees\n1,300\nReturnees", False),
        ("8% Refugees\n\nReturnees", False),
        ("8% Refugees\n\n\nReturnees", False),
        ("8% Refugees\n|\nReturnees", False),
    ],
)
def test_alias_tokens_join_only_across_spaces_a_hyphen_or_one_line_break(text, joined):
    qualifiers = _claim(text).qualifiers
    assert (("population", "refugee returnees") in qualifiers) is joined


@pytest.mark.parametrize(
    "text, expected",
    [
        ("%12 kızların", ("sex_age", "girls")),
        ("%40 kadınların", ("sex_age", "women")),
        ("%30 erkeklerin", ("sex_age", "men")),
        ("%10 mültecilerin", ("population", "refugees")),
    ],
)
def test_turkish_one_token_alias_takes_a_short_suffix(text, expected):
    assert expected in _claim(text).qualifiers


@pytest.mark.parametrize("text", ["8% Kızılay tents", "8% Kizilay tents", "8% Kızamık vaka"])
def test_turkish_one_token_alias_does_not_match_longer_words(text):
    assert [q for q in _claim(text).qualifiers if q[0] == "sex_age"] == []


# ── Wrapped group names and table-row headers ───────────────────────────────


def _context(claim: str, passage: str, value: str) -> cc.ContextResult:
    """The context result of the claim's first figure against the passage figure written as value."""
    spans = _spans(passage)
    index = next(i for i, (start, end) in enumerate(spans) if passage[start:end] == value)
    return cc.compare(_claim(claim), cc.passage_side(cc.passage_text(passage, spans), index))


@pytest.mark.parametrize(
    "claim, passage, value",
    [
        (
            "6% of host community members lack documentation",
            "Lack of documentation among refugees and IDPs was 8% and 10%; in the host\ncommunity it was 6%.",
            "6%",
        ),
        ("1.2 million IDPs", "Of these, 1.2 million are internally\ndisplaced and some refugees fled to Chad.", "1.2"),
        (
            "15,000 asylum seekers registered",
            "Registration covered refugees and 15,000 asylum\nseekers in the period.",
            "15,000",
        ),
        (
            "6% of host community members lack documentation",
            "Indicator Refugees IDPs Host\ncommunity\nLack of documentation 8% 10% 6%",
            "6%",
        ),
        (
            "6% of host community members lack documentation",
            "Indicator Refugee IDP Host\nreturnees returnees community\nLack of documentation 8% 10% 6%",
            "6%",
        ),
        (
            "12% of host community households are food insecure",
            "Population group Refugees IDPs Host\ncommunities\nFood insecure 30% 25% 12%",
            "12%",
        ),
        (
            "12% of asylum seekers lack shelter",
            "Group Refugees IDPs Asylum\nseekers\nNo shelter 30% 25% 12%",
            "12%",
        ),
        (
            "6% of host community members lack documentation",
            "Refugees (n=1,200) IDPs (n=900) Host\ncommunity (n=600)\nLack of documentation 8% 10% 6%",
            "6%",
        ),
    ],
)
def test_wrapped_group_names_and_headers_are_never_context_conflicts(claim, passage, value):
    result = _context(claim, passage, value)
    assert result.status != "conflicting"
    assert result.conflicts == ()


@pytest.mark.parametrize(
    "claim, passage, value",
    [
        (
            "10% of refugee returnees lack civil documentation",
            "Lack of civil documentation | Refugee returnees 8% | IDP returnees 10% | Host community 6%",
            "10%",
        ),
        (
            "10% of refugee returnees lack civil documentation",
            "Indicator   Refugee returnees   IDP returnees   Host community\nLack of civil documentation   8%   10%   6%",
            "10%",
        ),
        (
            "10% of refugee returnees lack civil documentation",
            "Lack of civil documentation: refugee returnees 8%, IDP returnees 10%, host community 6%.",
            "10%",
        ),
        (
            "10% of refugee returnees lack civil documentation",
            "Lack of civil documentation was reported by 8% of refugee returnees, 10% of IDP returnees "
            "and 6% of host community members.",
            "10%",
        ),
        (
            "10% of refugee returnees lack civil documentation",
            "Lack of civil documentation\nRefugee returnees IDP returnees Host community\n8% 10% 6%",
            "10%",
        ),
    ],
)
def test_motivating_unhcr_layouts_still_conflict(claim, passage, value):
    result = _context(claim, passage, value)
    assert result.status == "conflicting"
    assert result.conflicts == (("refugee returnees", "IDP returnees"),)


def test_table_row_fallback_with_a_missing_claim_member_is_weak_not_conflicting():
    side = _side((("population", "host community"),))
    row = cc.PassageSide(
        basis="table_row",
        members=(_pop("refugees", "IDPs"),),
        stems=frozenset(PASSAGE_TERMS),
        members_complete=False,
    )
    result = cc.compare(side, row)
    assert result.status == "weak"
    assert result.conflicts == ()


def test_complete_member_list_with_a_missing_claim_member_still_conflicts():
    side = _side((("population", "host community"),))
    result = cc.compare(side, _psg([_pop("refugees", "IDPs")]))
    assert result.status == "conflicting"


def test_claim_member_split_across_lines_is_weak_with_reason():
    side = _side((("population", "host community"),))
    passage = _psg([_pop("IDPs")], stems=PASSAGE_TERMS | {"host", "communiti"})
    result = cc.compare(side, passage)
    assert result.status == "weak"
    assert result.reason == "group name may be split across lines"
    assert result.conflicts == ()


@pytest.mark.parametrize("word", ["host", "population", "non"])
def test_generic_words_do_not_hide_a_real_conflict(word):
    side = _side((("population", "host community"),))
    passage = _psg([_pop("refugees")], stems=PASSAGE_TERMS | {word})
    assert cc.compare(side, passage).status == "conflicting"


def test_split_check_needs_a_distinctive_word_of_the_claim_member():
    side = _side((("population", "host community"),))
    result = cc.compare(side, _psg([_pop("IDPs")]))
    assert result.status == "conflicting"


def test_words_shared_with_another_member_do_not_make_a_split_name():
    side = _side((("population", "refugee returnees"),))
    passage = _psg([_pop("IDP returnees")], stems=PASSAGE_TERMS | {"returnee"})
    assert cc.compare(side, passage).status == "conflicting"


WRAPPED_SENTENCE = (
    "1.2 Freedom of Movement\n"
    "Most surveyed respondents reported being able to move freely within their areas of residence, including 97%\n"
    "of refugee returnees, 89% of IDP returnees and 91% of host community members. Findings remained stable\n"
    "among refugee and IDP returnees compared with Q2."
)


@pytest.mark.parametrize(("index", "member"), [(1, "refugee returnees"), (2, "IDP returnees"), (3, "host community")])
def test_sentence_wrapped_across_lines_segments_each_figure(index, member):
    # Figure 0 is the heading number "1.2", which has no group of its own.
    passage = cc.passage_text(WRAPPED_SENTENCE, _figure_spans(WRAPPED_SENTENCE))
    side = cc.passage_side(passage, index)
    assert dict(side.members)["population"] == {member}


def test_figure_of_another_group_in_a_wrapped_sentence_conflicts():
    side = _side((("population", "refugee returnees"),))
    passage = cc.passage_text(WRAPPED_SENTENCE, _figure_spans(WRAPPED_SENTENCE))
    assert cc.compare(side, cc.passage_side(passage, 2)).status == "conflicting"
