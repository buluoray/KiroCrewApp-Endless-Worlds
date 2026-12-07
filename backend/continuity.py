"""Continuity review: what the app can check about a month without a model.

Everything here is a deterministic reading of what was committed: the chronicle,
the state, the declared memory. None of it writes story, and none of it decides
what is true. It exists for two jobs:

* ``review_turn`` finds slips a narrator keeps making across a long life (a voice
  that drifted, a stock phrase come back, an object handed over twice, an age
  that stopped moving) so the narrator can fix them ONCE before the month is
  committed. The caller holds a month back at most once per turn.
* the ``*_view`` helpers hand the narrator the standing facts of a life on every
  read, because a conversation that restarted holds none of them.

Language: the checks that read English words (voice pronouns, give verbs) run only
for English lives. The structural ones (repetition, age) run for any language.
"""

from __future__ import annotations

import re
from typing import Any

#: Master switch for the review (tests that commit the same stock prose turn after
#: turn would otherwise be held back by the repetition check, which is right to).
REVIEW_ENABLED = True

#: How many earlier months the repetition check compares against.
REPEAT_WINDOW = 5
#: Shared four-word phrases (with real words in them) that make a month a repeat.
REPEAT_SHINGLES = 3
#: A pronoun count must pass this before a voice slip is reported.
VOICE_MIN = 8
#: Turns an ``age`` may sit still, by clock unit, before it is called stale.
AGE_STALE_AFTER = {"month": 14, "week": 60, "day": 400, "season": 5, "year": 3}

_WORD = re.compile(r"[\w'’-]+", re.UNICODE)
_QUOTED = re.compile(r'"[^"]*"|“[^”]*”|「[^」]*」')
_GIVE = r"(?:gives?|gave|given|hands?|handed|offers?|offered|presses|pressed|passes|passed|presents?|holds out|held out)"


def _words(text: str) -> list[str]:
    return [w.lower().strip("'’-") for w in _WORD.findall(text)]


def _shingles(text: str) -> set[tuple[str, ...]]:
    words = _words(_QUOTED.sub(" ", text))
    out = set()
    for i in range(len(words) - 3):
        gram = tuple(words[i : i + 4])
        if sum(1 for w in gram if len(w) >= 4) >= 2:
            out.add(gram)
    return out


# ── the checks ──────────────────────────────────────────────────────────────


def voice_slip(prose: str, voice: str) -> str:
    """A sentence naming the drift, or ''. Quoted speech is not narration."""
    words = _words(_QUOTED.sub(" ", prose))
    you = sum(1 for w in words if w in ("you", "your", "yours", "yourself"))
    me = sum(1 for w in words if w in ("i", "my", "me", "mine", "myself", "i'm", "i've", "i'd"))
    they = sum(1 for w in words if w in ("he", "she", "they", "his", "her", "their", "him", "them"))
    if voice == "second" and me >= VOICE_MIN and me > you:
        return (
            'The life is told in the second person ("you"), but this month narrates as "I" '
            f"({me} times)."
        )
    if voice == "first" and you >= VOICE_MIN and you > me:
        return (
            'The life is told in the first person ("I"), but this month narrates as "you" '
            f"({you} times)."
        )
    if voice == "third" and (you + me) >= VOICE_MIN and (you + me) > they:
        return 'The life is told in the third person, but this month narrates as "you" or "I".'
    return ""


def repeated_phrases(prose: str, earlier: list[dict[str, Any]]) -> list[str]:
    """Phrases (and an opening) this month shares with the last few months."""
    recent = [str(e.get("prose") or "") for e in earlier[-REPEAT_WINDOW:]]
    if not recent or not prose.strip():
        return []
    seen: set[tuple[str, ...]] = set()
    for text in recent:
        seen |= _shingles(text)
    shared = sorted(g for g in _shingles(prose) if g in seen)
    found: list[str] = []
    # Overlapping shingles of one phrase collapse to the longest run.
    for gram in shared:
        text = " ".join(gram)
        if not any(text in other for other in found):
            found = [f for f in found if f not in text]
            found.append(text)
    notes: list[str] = []
    if len(shared) >= REPEAT_SHINGLES and found:
        phrases = "; ".join(f'"{f}"' for f in found[:3])
        notes.append(f"phrases already used in the last few months: {phrases}")
    opening = " ".join(_words(prose)[:5])
    if opening and any(opening == " ".join(_words(t)[:5]) for t in recent):
        notes.append(f'it opens with the same five words as a recent month ("{opening}")')
    return notes


def _held_names(view: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    out = []
    for row in view:
        item = str(row.get("item") or "").strip()
        name = re.sub(r"^(?:a|an|the|some)\s+", "", item, flags=re.IGNORECASE)
        if len(name) >= 3:
            out.append((name.lower(), row))
    return out


def holding_slips(prose: str, view: list[dict[str, Any]]) -> list[str]:
    """An object handed over twice, or used after it left the player's hands."""
    narration = _QUOTED.sub(" ", prose).lower()
    notes: list[str] = []
    for name, row in _held_names(view):
        esc = re.escape(name)
        if "no longer held" in row:
            if re.search(rf"\byour\s+(?:\w+\s+){{0,2}}{esc}\b", narration):
                notes.append(
                    f'"{row["item"]}" left your hands at page {row.get("turn")} '
                    f"({row['no longer held']}), yet it is in your hands here"
                )
        elif re.search(rf"\b{_GIVE}\b[^.\n]{{0,60}}\b{esc}\b", narration) or re.search(
            rf"\b{esc}\b[^.\n]{{0,60}}\b(?:into|in|onto)\s+your\s+(?:palm|hand|hands|fist|lap)\b",
            narration,
        ):
            who = f" from {row['from']}" if row.get("from") else ""
            notes.append(
                f'you already carry "{row["item"]}"{who} (since page {row.get("since")}); '
                "a gift of it here would be a second one"
            )
    return notes[:3]


def _age_of_entry(entry: dict[str, Any]) -> str:
    for panel in entry.get("panels") or []:
        for field in panel.get("fields") or []:
            if isinstance(field, dict) and field.get("id") == "age":
                return str(field.get("value") or "").strip()
    return ""


def state_age(state: dict[str, Any]) -> str:
    """The declared ``age`` of a state (top level or one panel down), or ''."""
    value = state.get("age")
    if isinstance(value, (str, int, float)) and str(value).strip():
        return str(value).strip()
    for sub in state.values():
        if isinstance(sub, dict) and isinstance(sub.get("age"), (str, int, float)):
            return str(sub["age"]).strip()
    return ""


def span(turns: int, unit: str) -> str:
    """How long ``turns`` pages of this clock unit is, in words ('3 years 2 months')."""
    if turns <= 0:
        return ""
    if unit == "month":
        years, months = divmod(turns, 12)
        parts = [f"{years} year{'s' if years != 1 else ''}"] if years else []
        if months:
            parts.append(f"{months} month{'s' if months != 1 else ''}")
        return " ".join(parts)
    return f"{turns} {unit}{'s' if turns != 1 else ''}"


def stale_age(state: dict[str, Any], earlier: list[dict[str, Any]], turn: int, unit: str) -> str:
    """A sentence if ``age`` has sat still far longer than the clock allows."""
    limit = AGE_STALE_AFTER.get(unit)
    age = state_age(state)
    if not limit or not age:
        return ""
    since = turn
    for entry in reversed(earlier):
        if _age_of_entry(entry) != age:
            break
        since = int(entry.get("turn") or since)
    unchanged = turn - since
    if unchanged < limit:
        return ""
    return (
        f'`age` still reads "{age}" but {span(unchanged, unit)} have passed since it last '
        f"changed (one page is one {unit}). Update it, and anything else time should have moved."
    )


_NUMBER = (
    r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"a few|a handful of|\d+)"
)
_COUNT = re.compile(rf"\b{_NUMBER}\s+(?:new\s+)?[a-z]+s\b", re.IGNORECASE)


def _leaf_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _leaf_strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _leaf_strings(v)]
    return []


def _panel_text(entry: dict[str, Any]) -> str:
    """Every word a month's panel snapshot shows (``value`` fields and ``items`` lists)."""
    return " ".join(
        s
        for panel in entry.get("panels") or []
        for f in panel.get("fields") or []
        if isinstance(f, dict)
        for s in _leaf_strings([f.get("value"), f.get("items")])
    )


def frozen_counts(state: dict[str, Any], earlier: list[dict[str, Any]], unit: str) -> list[str]:
    """Counted abilities ('six words', 'two spells') the state has carried unchanged
    while the age moved on, as short sentences.

    A count the narrator wrote once reads to it as a fact, and the state is "the
    whole truth", so a child who learned six words keeps six words for years.
    Reported only when the age has changed since the count first appeared.
    """
    limit = AGE_STALE_AFTER.get(unit)
    if not limit or not earlier:
        return []
    now = state_age(state)
    phrases = {m.group(0).lower() for leaf in _leaf_strings(state) for m in _COUNT.finditer(leaf)}
    found: list[str] = []
    for phrase in sorted(phrases):
        since = None
        for entry in reversed(earlier):
            if phrase not in _panel_text(entry).lower():
                break
            since = entry
        if since is None:
            continue
        pages = int(earlier[-1].get("turn") or 0) - int(since.get("turn") or 0) + 1
        then = _age_of_entry(since)
        if pages >= limit and then and now and then != now:
            found.append(
                f'"{phrase}" has stood unchanged for {span(pages, unit)}, since the age read '
                f'"{then}"; it is now "{now}". Grow it with the years, or say why it has not.'
            )
    return found[:3]


def review_turn(
    *,
    prose: str,
    state: dict[str, Any],
    voice: str,
    language: str,
    unit: str,
    turn: int,
    earlier: list[dict[str, Any]],
    holdings: list[dict[str, Any]],
) -> list[str]:
    """Everything worth a second look in this month, as short sentences."""
    notes: list[str] = []
    if not REVIEW_ENABLED:
        return notes
    try:
        if language == "en":
            slip = voice_slip(prose, voice)
            if slip:
                notes.append(slip)
            notes.extend(holding_slips(prose, holdings))
        notes.extend("Repetition: " + n for n in repeated_phrases(prose, earlier))
        age = stale_age(state, earlier, turn, unit)
        if age:
            notes.append(age)
        notes.extend(frozen_counts(state, earlier, unit))
    except Exception:  # noqa: BLE001 — a reviewer must never be the reason a month is lost
        return []
    return notes


# ── what a read carries ─────────────────────────────────────────────────────


def elapsed_view(turn: int, unit: str) -> dict[str, Any]:
    """How much time the life has lived, by the clock, for the narrator's own sums."""
    lived = max(0, int(turn) - 1)
    if not lived or unit not in ("month", "year", "week", "day", "season"):
        return {}
    return {"pages": int(turn), "sinceTheFirstPage": span(lived, unit), "unit": unit}


def pacing_notes(chronicle: list[dict[str, Any]]) -> list[str]:
    """Habits across the last few months: the same way in, the same way out."""
    recent = [e for e in chronicle if int(e.get("turn") or 0) >= 1][-6:]
    notes: list[str] = []
    if len(recent) < 5:
        return notes
    first = [" ".join(_words(str(e.get("prose") or ""))[:2]) for e in recent]
    top = max(set(first), key=first.count)
    if top and first.count(top) >= 4:
        notes.append(
            f'{first.count(top)} of the last {len(recent)} months open with "{top}"; '
            "vary the way in."
        )
    ends = []
    for e in recent:
        sentences = re.split(r"(?<=[.!?。！？])\s+", str(e.get("prose") or "").strip())
        ends.append(" ".join(_words(sentences[-1])[:2]) if sentences else "")
    top_end = max(set(ends), key=ends.count)
    if top_end and ends.count(top_end) >= 3:
        notes.append(
            f"{ends.count(top_end)} of the last {len(recent)} months close on a sentence "
            f'starting "{top_end}"; end a page differently.'
        )
    return notes
