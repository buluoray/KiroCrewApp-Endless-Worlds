"""Carried things, folded names, standing facts and the continuity review.

A gift stays in the player's hands in the record, an unnamed figure who is later
named is one person, and a month with a slip the app can name is held back once.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_BACKEND))

import continuity  # noqa: E402
import memory_graph as mg  # noqa: E402


def _entry(turn: int, memory: dict, **extra) -> dict:
    return {"turn": turn, "action": "", "memory": memory, **extra}


def _ent(eid: str, name: str, kind: str = "character") -> dict:
    return {"id": eid, "kind": kind, "name": name}


def _life() -> list[dict]:
    return [
        _entry(
            21,
            {
                "entities": [_ent("berrin-holt-boy", "Berrin Holt's boy")],
                "events": [
                    {
                        "key": "sling-stone",
                        "title": "The sling stone",
                        "summary": "The boy gives Knale a sling stone.",
                        "participants": ["player", "berrin-holt-boy"],
                    }
                ],
                "holdings": [{"item": "Sling stone", "change": "gained", "who": "berrin-holt-boy"}],
            },
        ),
        _entry(
            26,
            {
                "entities": [_ent("wat-holt", "Wat Holt")],
                "merges": [{"from": "berrin-holt-boy", "into": "wat-holt"}],
            },
        ),
    ]


# ── carried things ──────────────────────────────────────────────────────────


def test_a_gift_is_held_and_names_the_giver_under_the_name_he_finally_got():
    index = mg.build_index(_life())
    assert mg.holdings_view(index) == [{"item": "Sling stone", "since": 21, "from": "Wat Holt"}]


def test_a_thing_given_away_is_listed_as_gone_not_held():
    chronicle = _life() + [
        _entry(40, {"holdings": [{"item": "sling stone", "change": "gave", "who": "wat-holt"}]})
    ]
    view = mg.holdings_view(mg.build_index(chronicle))
    assert view == [{"item": "Sling stone", "no longer held": "gave", "turn": 40, "to": "Wat Holt"}]


def test_a_thing_regained_is_held_again():
    chronicle = _life() + [
        _entry(40, {"holdings": [{"item": "sling stone", "change": "lost"}]}),
        _entry(41, {"holdings": [{"item": "Sling Stone", "change": "gained"}]}),
    ]
    view = mg.holdings_view(mg.build_index(chronicle))
    assert [r["item"] for r in view] == ["Sling Stone"]
    assert view[0]["since"] == 41


def test_sanitize_repairs_the_change_word_and_keeps_a_non_entity_giver_as_words():
    index = mg.build_index(_life())
    clean, dropped = mg.sanitize_memory(
        {
            "holdings": [
                {"item": "a  grey   pebble", "change": "was given", "who": "the old ferryman"},
                {"item": "", "change": "gained"},
            ]
        },
        index,
        turn=50,
    )
    assert clean["holdings"] == [
        {"item": "a grey pebble", "change": "gained", "who": "the old ferryman"}
    ]
    assert [d["field"] for d in dropped] == ["memory.holdings[1].item"]


# ── folded names ────────────────────────────────────────────────────────────


def test_a_merged_figure_is_one_entity_and_keeps_the_old_name_as_an_alias():
    index = mg.build_index(_life())
    assert "berrin-holt-boy" not in index["entities"]
    wat = index["entities"]["wat-holt"]
    assert "berrin-holt-boy" in wat["aliases"]
    assert "Berrin Holt's boy" in wat["aliases"]
    assert wat["firstTurn"] == 21
    assert index["events"]["event-21-sling-stone"]["participants"] == ["player", "wat-holt"]


def test_a_later_declaration_under_the_old_id_lands_on_the_merged_entity():
    chronicle = _life() + [_entry(30, {"entities": [_ent("berrin-holt-boy", "the boy")]})]
    index = mg.build_index(chronicle)
    assert "berrin-holt-boy" not in index["entities"]
    assert index["entities"]["wat-holt"]["name"] == "Wat Holt"


def test_sanitize_accepts_the_old_id_after_a_merge():
    index = mg.build_index(_life())
    clean, dropped = mg.sanitize_memory(
        {
            "events": [
                {"key": "k", "title": "t", "summary": "s", "participants": ["berrin-holt-boy"]}
            ]
        },
        index,
        turn=50,
    )
    assert not dropped
    rebuilt = mg.build_index([*_life(), _entry(50, clean)])
    assert rebuilt["events"]["event-50-k"]["participants"] == ["wat-holt"]


def test_sanitize_refuses_merges_that_would_invent_or_lose_an_identity():
    index = mg.build_index(
        [_entry(1, {"entities": [_ent("a", "A"), _ent("b", "B"), _ent("inn", "Inn", "place")]})]
    )
    clean, dropped = mg.sanitize_memory(
        {
            "merges": [
                {"from": "a", "into": "ghost"},
                {"from": "player", "into": "b"},
                {"from": "a", "into": "a"},
                {"from": "a", "into": "inn"},
            ]
        },
        index,
        turn=2,
    )
    assert "merges" not in clean
    assert len(dropped) == 4
    clean, dropped = mg.sanitize_memory({"merges": [{"from": "a", "into": "b"}]}, index, turn=2)
    assert clean["merges"] == [{"from": "a", "into": "b"}] and not dropped


def test_rebuilds_with_holdings_and_merges_are_byte_stable():
    assert mg.build_index(_life()) == mg.build_index(_life())


# ── standing facts, threads, aim ────────────────────────────────────────────


def test_a_commitment_stays_open_until_it_is_closed():
    chronicle = [
        _entry(
            3, {"commitments": [{"key": "debt", "text": "Owes Harl half a sack", "kind": "debt"}]}
        ),
        _entry(9, {"commitments": [{"key": "oath", "text": "Swore silence to Ilsevel"}]}),
    ]
    view = mg.commitments_view(mg.build_index(chronicle))
    assert [r["text"] for r in view] == ["Swore silence to Ilsevel", "Owes Harl half a sack"]
    chronicle.append(_entry(12, {"commitments": [{"key": "debt", "status": "closed"}]}))
    view = mg.commitments_view(mg.build_index(chronicle))
    assert [r["text"] for r in view] == ["Swore silence to Ilsevel", "Owes Harl half a sack"]
    assert view[1]["closed"] == 12 and "closed" not in view[0]


def test_sanitize_reads_a_commitment_and_the_aim():
    index = mg.build_index([])
    clean, dropped = mg.sanitize_memory(
        {
            "commitments": [
                {"text": "Promised Aerith the old song", "status": "kept"},
                {"kind": "debt"},
            ],
            "aim": "  Learn what\nthe hum wants  ",
        },
        index,
        turn=4,
    )
    assert clean["commitments"][0]["status"] == "closed"
    assert clean["commitments"][0]["key"] == "promised-aerith-the-old-song"
    assert clean["aim"] == "Learn what the hum wants"
    assert [d["field"] for d in dropped] == ["memory.commitments[1].text"]


def test_the_latest_aim_wins():
    index = mg.build_index(
        [_entry(2, {"aim": "Survive the winter"}), _entry(9, {"aim": "Reach Harrowmere"})]
    )
    assert index["aim"] == {"text": "Reach Harrowmere", "turn": 9}


def test_open_threads_name_what_they_are_about_and_list_the_quietest_first():
    def ev(key, title, tid, effect):
        return {
            "key": key,
            "title": title,
            "summary": title,
            "threads": [{"id": tid, "effect": effect}],
        }

    chronicle = [
        _entry(1, {"events": [ev("a", "The factor's letter", "debt", "opened")]}),
        _entry(2, {"events": [ev("b", "A wolf at the fence", "wolf", "opened")]}),
        _entry(5, {"events": [ev("c", "The wolf returns", "wolf", "advanced")]}),
        _entry(6, {"events": [ev("d", "Tithe paid", "tithe", "opened")]}),
        _entry(7, {"events": [ev("e", "Tithe settled", "tithe", "resolved")]}),
    ]
    rows = mg.threads_view(mg.build_index(chronicle))
    assert [(r["thread"], r["about"], r["lastTouched"]) for r in rows] == [
        ("debt", "The factor's letter", 1),
        ("wolf", "The wolf returns", 5),
    ]


def test_the_players_own_words_recall_an_event_by_its_title_and_a_held_thing():
    chronicle = _life() + [
        _entry(
            30,
            {"events": [{"key": "k", "title": "Quiet day", "summary": "A day by the hearth."}]},
        )
    ]
    index = mg.build_index(chronicle)
    rows = mg.recall_candidates(index, turn=40, action="I show Wat the sling stone")
    assert "event-21-sling-stone" in [r["id"] for r in rows]
    top = next(r for r in rows if r["id"] == "event-21-sling-stone")
    assert "action-mention" in top["reasons"]


# ── the continuity review ───────────────────────────────────────────────────

pytestmark = pytest.mark.continuity_review


def _review(prose, **kw):
    base = {
        "prose": prose,
        "state": {},
        "voice": "second",
        "language": "en",
        "unit": "month",
        "turn": 40,
        "earlier": [],
        "holdings": [],
    }
    return continuity.review_turn(**{**base, **kw})


def test_a_clean_month_has_nothing_to_report():
    assert _review("You wake before the others and watch the light creep across the floor.") == []


def test_a_voice_that_drifted_is_named_and_quoted_speech_is_not_counted():
    drifted = " ".join(["I walk to the door and I look at my hands."] * 5)
    assert "second person" in " ".join(_review(drifted))
    quoted = 'You listen. "I know, I know, I told you I would, and I did," says Wat.'
    assert _review(quoted) == []
    assert "first person" in " ".join(
        _review(" ".join(["You look at your hands."] * 5), voice="first")
    )


def test_a_phrase_and_an_opening_from_a_recent_month_are_flagged():
    earlier = [
        {
            "turn": 38,
            "prose": "The cold settles in your belly like a swallowed stone. Nothing moves.",
        }
    ]
    notes = _review(
        "The cold settles in your belly like a swallowed stone, and nothing moves in the barn.",
        earlier=earlier,
    )
    assert any(n.startswith("Repetition") for n in notes)


def test_a_gift_of_a_thing_already_carried_is_flagged():
    view = [{"item": "Sling stone", "since": 21, "from": "Wat Holt"}]
    notes = _review("Wat holds out a sling stone and presses it into your palm.", holdings=view)
    assert any("already carry" in n for n in notes)
    assert _review("You turn the sling stone over in your pocket.", holdings=view) == []


def test_a_thing_that_left_your_hands_is_not_in_them_again():
    view = [{"item": "Sling stone", "no longer held": "gave", "turn": 40, "to": "Wat Holt"}]
    assert any("left your hands" in n for n in _review("You rub your sling stone.", holdings=view))


def _aged(turn, age):
    return {"turn": turn, "panels": [{"fields": [{"id": "age", "value": age}]}]}


def test_an_age_that_never_moves_is_called_out_with_how_long_it_has_been():
    earlier = [_aged(t, "One year") for t in range(18, 39)]
    notes = _review("You wake.", state={"status": {"age": "One year"}}, earlier=earlier, turn=39)
    assert any("`age` still reads" in n and "1 year 9 months" in n for n in notes)
    assert _review("You wake.", state={"status": {"age": "Three"}}, earlier=earlier, turn=39) == []


def test_the_read_says_how_long_the_life_has_lived():
    assert continuity.elapsed_view(39, "month") == {
        "pages": 39,
        "sinceTheFirstPage": "3 years 2 months",
        "unit": "month",
    }
    assert continuity.elapsed_view(1, "month") == {}


def test_pacing_names_a_page_that_always_opens_the_same_way():
    rows = [
        {"turn": t, "prose": "You wake. The day goes on and the hearth burns low."}
        for t in range(1, 7)
    ]
    notes = continuity.pacing_notes(rows)
    assert any("open with" in n for n in notes) and any("close on" in n for n in notes)


# ── end to end through the tool surface ─────────────────────────────────────


def _tool(srv, name, **args):
    import json

    return json.loads(srv.call_tool(name, args))


def test_a_month_is_held_back_once_then_stored_and_the_read_carries_the_standing_facts(
    tmp_path, monkeypatch
):
    import mcp_server as srv
    from tests.test_memory_graph import WORLD  # noqa: PLC0415

    data = tmp_path / "data"
    (data / "worlds").mkdir(parents=True)
    (data / "worlds" / "w.md").write_text(WORLD, encoding="utf-8")
    monkeypatch.setattr(srv, "_DATA", data)
    run = srv._store().create_run({"turn": 0, "worldId": "w", "language": "en"}, {"runId": "r1"})
    choices = [{"id": "a", "label": "I wait"}]
    stale = "I walk to the door and I look at my hands. " * 6

    def commit(turn, prose, **extra):
        _tool(srv, "endless_read_runtime", runId=run)
        return _tool(
            srv,
            "endless_advance_turn",
            runId=run,
            turn=turn,
            prose=prose,
            state={"alive": True, "age": "One", "turn": turn, "language": "en"},
            choices=choices,
            **extra,
        )

    held = commit(1, stale)
    assert held["committed"] is False and held["reason"] == "revise-once"
    assert "second person" in held["detail"]
    again = commit(1, stale)
    assert again["committed"] is True, again
    assert any(w["expected"] == "continuity" for w in again.get("warnings", []))

    memory = {
        "entities": [_ent("wat", "Wat")],
        "holdings": [{"item": "sling stone", "change": "gained", "who": "wat"}],
        "commitments": [{"key": "oath", "text": "Swore to keep the song hidden"}],
        "aim": "Learn what the hum wants",
    }
    assert commit(2, "You rest by the fire.", memory=memory)["committed"] is True
    read = _tool(srv, "endless_read_runtime", runId=run)
    assert read["holding"] == [{"item": "sling stone", "since": 2, "from": "Wat"}]
    assert read["standing"][0]["text"] == "Swore to keep the song hidden"
    assert read["chapterAim"] == "Learn what the hum wants"
    assert read["elapsed"]["sinceTheFirstPage"] == "1 month"


# ── a long life keeps moving ────────────────────────────────────────────────


def _crowd(turns: int) -> list[dict]:
    """Every month the same family, every event 'notable': the shape that froze recall."""
    rows = [_entry(1, {"entities": [_ent("ma", "Ma"), _ent("da", "Da")]})]
    for t in range(2, turns + 1):
        rows.append(
            _entry(
                t,
                {
                    "events": [
                        {
                            "key": f"m{t}",
                            "title": f"Month {t}",
                            "summary": "s",
                            "participants": ["player", "ma", "da"],
                        }
                    ]
                },
            )
        )
    return rows


def test_tied_recall_candidates_rotate_instead_of_repeating_the_oldest():
    index = mg.build_index(_crowd(60))
    seen = [tuple(r["id"] for r in mg.recall_candidates(index, turn=t)) for t in (61, 62, 63)]
    assert len(set(seen)) == 3
    assert seen[0] == tuple(r["id"] for r in mg.recall_candidates(index, turn=61))


def test_a_first_meeting_is_a_star_even_when_nothing_else_marks_it():
    rows = _crowd(5) + [
        _entry(
            6,
            {
                "entities": [_ent("vale", "Master Vale")],
                "events": [
                    {
                        "key": "met-vale",
                        "title": "A clerk at the gate",
                        "summary": "s",
                        "participants": ["player", "vale"],
                        "disclosure": "known",
                    }
                ],
            },
        )
    ]
    for row in rows:
        for ev in (row.get("memory") or {}).get("events") or []:
            ev.setdefault("disclosure", "known")
    ids = {n["id"] for n in mg.star_payload(mg.build_index(rows), [])["nodes"]}
    assert "event-6-met-vale" in ids
    assert "event-2-m2" in ids  # the month Ma and Da first appear in an event
    assert "event-3-m3" not in ids


def _snap(turn: int, age: str, skills: str) -> dict:
    return {
        "turn": turn,
        "panels": [
            {
                "fields": [
                    {"id": "age", "value": age},
                    {"id": "skills", "kind": "inventory", "items": [{"name": skills}]},
                ]
            }
        ],
    }


def test_a_count_frozen_while_the_years_pass_is_named():
    earlier = [
        _snap(t, "Four years" if t < 40 else "Seven years", "six words (Mama, Da)")
        for t in range(20, 60)
    ]
    state = {"status": {"age": "Seven years", "skills": ["six words (Mama, Da)"]}}
    notes = continuity.frozen_counts(state, earlier, "month")
    assert notes and '"six words"' in notes[0] and "Four years" in notes[0]
    grown = {"status": {"age": "Seven years", "skills": ["speaks in whole sentences"]}}
    assert continuity.frozen_counts(grown, earlier, "month") == []
    same_age = [_snap(t, "Seven years", "six words") for t in range(20, 60)]
    assert continuity.frozen_counts(state, same_age, "month") == []
