"""Every legal rewording of a rule must compile to the same tree.

Rule Language 1.7 says the *form* of a rule may vary but never the
*meaning*. So the desk can reword a rule mid-night and the engine must
reach the same decision. These tests reword the sample rules in every
way the spec allows -- outcome first, last or in the middle; one sentence
or two; "or more" or "at least"; "no more than" or "or less"; singular
or plural outgoing-payment lists -- and assert the compiled tree is
identical to the golden one.
"""

from __future__ import annotations

from app.rules.compiler import compile_rule
from app.rules.parser import parse_condition

from test_golden import GOLDEN_R1, GOLDEN_R3, R1_TEXT, R2_TEXT, R3_TEXT


# ---------------------------------------------------------- outcome position


def test_the_outcome_may_come_first():
    """The outcome may lead the rule."""
    text = (
        "Decline it as an account takeover, freeze the account, and don't check any "
        "further rules if the customer's SIM was swapped 60 minutes ago or less, and "
        "it's a transfer to a payee they have never paid before, and on top of both "
        "of those either the amount is 50000 Taka or more or the account has already "
        "sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or "
        "bill payments) in the 10 minutes before this one."
    )
    assert compile_rule("R-ATO-02", text, priority=10).to_dict() == GOLDEN_R1


def test_the_outcome_may_come_last():
    """The outcome may trail the rule, after a "then"."""
    text = (
        "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer "
        "to a payee they have never paid before, and on top of both of those either "
        "the amount is 50000 Taka or more or the account has already sent 1 or more "
        "outgoing payments (transfers, MFS cash-outs, card payments or bill payments) "
        "in the 10 minutes before this one, then decline it as an account takeover, "
        "freeze the account, and don't check any further rules."
    )
    assert compile_rule("R-ATO-02", text, priority=10).to_dict() == GOLDEN_R1


def test_the_outcome_may_sit_in_the_middle():
    """The outcome may sit between two halves of the condition."""
    text = (
        "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer "
        "to a payee they have never paid before, decline it as an account takeover, "
        "freeze the account, and don't check any further rules if on top of both of "
        "those either the amount is 50000 Taka or more or the account has already sent "
        "1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill "
        "payments) in the 10 minutes before this one."
    )
    rule = compile_rule("R-ATO-02", text, priority=10)
    assert rule.to_dict()["then"] == GOLDEN_R1["then"]
    assert rule.to_dict()["stop"] is True


# ------------------------------------------------------------ one or two lines


def test_the_rule_may_be_split_into_two_sentences():
    """A rule may be written as two sentences."""
    text = (
        "The customer's SIM was swapped 60 minutes ago or less, and it's a transfer to "
        "a payee they have never paid before. On top of both of those, either the "
        "amount is 50000 Taka or more or the account has already sent 1 or more "
        "outgoing payments (transfers, MFS cash-outs, card payments or bill payments) "
        "in the 10 minutes before this one. Decline it as an account takeover, freeze "
        "the account, and don't check any further rules."
    )
    assert compile_rule("R-ATO-02", text, priority=10).to_dict() == GOLDEN_R1


# -------------------------------------------------------------- list markers


def test_the_list_may_be_marked_with_a_count():
    """'three things:' is a list of three."""
    text = (
        "Decline it as an account takeover and freeze the account when three things "
        "come together: the customer's latest SIM swap was 60 minutes ago or less, "
        "it's a transfer to a payee this customer has never paid before, and either "
        "the amount is at least 50000 Taka or this account already made at least 1 "
        "outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in "
        "the 10 minutes before this one. Once that matches, don't check any further rules."
    )
    assert compile_rule("R-ATO-02", text, priority=10).to_dict() == GOLDEN_R1


def test_the_list_may_be_marked_with_all_of_these():
    """'all of these:' is a list."""
    text = (
        "If all of these are true: the customer's SIM was swapped 60 minutes ago or "
        "less, it's a transfer to a payee they have never paid before, and either the "
        "amount is 50000 Taka or more or the account has already sent 1 or more outgoing "
        "payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 "
        "minutes before this one, decline it as an account takeover, freeze the account, "
        "and don't check any further rules."
    )
    assert compile_rule("R-ATO-02", text, priority=10).to_dict() == GOLDEN_R1


def test_the_list_may_be_marked_with_any_one_of_these():
    """'any one of these:' says *any*, so the tree is an any-group.

    This is a different rule from the golden one -- the golden text says
    "and ... and on top of both of those", which is an all-group. The
    point of the test is that the marker is read as *any* and not as
    *all*, and that the nested group survives.
    """
    text = (
        "If any one of these are true: the customer's SIM was swapped 60 minutes ago or "
        "less, it's a transfer to a payee they have never paid before, and either the "
        "amount is 50000 Taka or more or the account has already sent 1 or more outgoing "
        "payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 "
        "minutes before this one, decline it as an account takeover, freeze the account, "
        "and don't check any further rules."
    )
    tree = compile_rule("R-ATO-02", text, priority=10).to_dict()["when"]
    assert set(tree) == {"any"}
    assert len(tree["any"]) == 3
    assert tree["any"][0] == {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}
    assert tree["any"][1] == {"fact": "counterparty.is_new", "op": "eq", "value": True}
    assert tree["any"][2] == {
        "any": [
            {"fact": "event.amount", "op": "gte", "value": 50000},
            {"fact": "f.out_count_10m", "op": "gte", "value": 1},
        ]
    }


def test_either_may_replace_on_top_of_both_of_those():
    """'either ... or ...' binds tighter than the surrounding 'and'."""
    text = (
        "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer "
        "to a payee they have never paid before, and either the amount is 50000 Taka or "
        "more or the account has already sent 1 or more outgoing payments (transfers, "
        "MFS cash-outs, card payments or bill payments) in the 10 minutes before this "
        "one, decline it as an account takeover, freeze the account, and don't check "
        "any further rules."
    )
    assert compile_rule("R-ATO-02", text, priority=10).to_dict() == GOLDEN_R1


# --------------------------------------------------------------- comparisons


def test_at_least_is_the_same_as_or_more():
    """'at least X' and 'X or more' are the same comparison."""
    text = R1_TEXT.replace("50000 Taka or more", "at least 50000 Taka")
    text = text.replace("1 or more outgoing payments", "at least 1 outgoing payments")
    assert compile_rule("R-ATO-02", text, priority=10).to_dict() == GOLDEN_R1


def test_no_more_than_is_the_same_as_or_less():
    """'no more than X' and 'X or less' are the same comparison."""
    text = R1_TEXT.replace("60 minutes ago or less", "no more than 60 minutes ago")
    assert compile_rule("R-ATO-02", text, priority=10).to_dict() == GOLDEN_R1


def test_more_than_is_strictly_greater():
    """'more than X' is gt, not gte."""
    text = R3_TEXT.replace("2 or more times", "more than 1 times")
    rule = compile_rule("R-ATO-03", text, priority=20)
    leaf = rule.to_dict()["when"]["all"][0]
    assert leaf == {"fact": "f.failed_logins_45m", "op": "gt", "value": 1}


# ------------------------------------------------------- outgoing-payment list


def test_the_outgoing_payment_list_may_be_singular_or_plural():
    """The list of what counts as an outgoing payment may be reworded."""
    singular = (
        "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer "
        "to a payee they have never paid before, and on top of both of those either the "
        "amount is 50000 Taka or more or the account has already sent 1 or more outgoing "
        "payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 "
        "minutes before this one, decline it as an account takeover, freeze the account, "
        "and don't check any further rules."
    )
    assert compile_rule("R-ATO-02", singular, priority=10).to_dict() == GOLDEN_R1


# ------------------------------------------------------------------ outcomes


def test_the_stop_phrase_may_be_worded_differently():
    """'do not check any further rules' is the same as the contraction."""
    text = R1_TEXT.replace(
        "don't check any further rules", "do not check any further rules"
    )
    rule = compile_rule("R-ATO-02", text, priority=10)
    assert rule.to_dict() == GOLDEN_R1


def test_the_keep_going_phrase_may_be_worded_differently():
    """'keep checking further rules' is the same as 'keep checking the rest'."""
    text = R3_TEXT.replace("keep checking the rest", "keep checking further rules")
    rule = compile_rule("R-ATO-03", text, priority=20)
    assert rule.to_dict() == GOLDEN_R3


def test_the_reason_may_drop_the_article():
    """'as account takeover' is the same as 'as an account takeover'."""
    text = R3_TEXT.replace("as an account takeover", "as account takeover")
    rule = compile_rule("R-ATO-03", text, priority=20)
    assert rule.to_dict() == GOLDEN_R3


def test_the_freeze_phrase_may_be_worded_differently():
    """'freeze their account' is the same as 'freeze the account'."""
    text = R1_TEXT.replace("freeze the account", "freeze their account")
    rule = compile_rule("R-ATO-02", text, priority=10)
    assert rule.to_dict() == GOLDEN_R1


# --------------------------------------------------------------- the keywords


def test_every_wording_reads_the_same_keywords():
    """The response's facts object is limited to what the rules read, so no
    rewording may read a different set of keywords."""
    wordings = [
        R1_TEXT,
        R2_TEXT,
        R1_TEXT.replace("50000 Taka or more", "at least 50000 Taka"),
        R1_TEXT.replace("60 minutes ago or less", "no more than 60 minutes ago"),
        R1_TEXT.replace(
            "don't check any further rules", "do not check any further rules"
        ),
        R1_TEXT.replace("as an account takeover", "as account takeover"),
    ]
    keywords = {frozenset(compile_rule("R-ATO-02", t).keywords) for t in wordings}
    assert len(keywords) == 1, keywords
    assert keywords.pop() == {
        "f.mins_since_sim_swap",
        "counterparty.is_new",
        "event.amount",
        "f.out_count_10m",
    }


def test_the_parse_is_stable_under_repetition():
    """Parsing the same text twice gives the same tree."""
    first = parse_condition(R1_TEXT)
    second = parse_condition(R1_TEXT)
    assert first.tree == second.tree
