"""The turn loop — how one span of a life actually happens.

The shape is unusual and deliberate: this module **asks** the narrator for a turn
and then **watches the store** for the result, rather than awaiting a return
value. It has to. The narrator commits through the app's own MCP server, which is
a separate process, so the committed turn arrives on disk rather than as the
resolution of a coroutine. Polling the store is the honest shape of that fact,
not a shortcut around a cleaner one.

Three things are borrowed from apps that already drive agent sessions
(``issue_radar``, ``spec_builder``) rather than reinvented:

* ``slot.enqueue_or_run_prompt(prompt, runner, state)`` is the dispatch. It checks
  ``running`` and mutates with no ``await`` in between, so two concurrent
  requests cannot both start a turn.
* the runner MUST wrap the work in ``state.run_background_turn(slot, coro)``.
  Calling the chat runner directly skips the background-turn cap, which
  ``crew_runtime`` calls out as "the whole point of the cap".
* ``run_background_turn`` QUEUES at the cap rather than rejecting, so the only
  thing it reports is a turn that never ran at all.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import narrator
from backdrop import BackdropDraftStore, BackdropStore
from content import Content
from narrator import ensure_narrator_slot_ex
from perf import TurnPerf
from phototrace import CandidateStore, TraceStore
from store import RunStore
from systems import gain_fields
from view import people_example

logger = logging.getLogger(__name__)

#: R4.2 — a turn's BUDGET: how long a dispatched narration is believed to be
#: legitimately running. Set to 300s because rich mid-life turns on a slower model
#: take that long, and must stay under half of PENDING_STALE_SECS so a turn that
#: overran one request is never mistaken for abandoned.
#:
#: This is not how long a request waits — see TURN_INLINE_WAIT_SECS. What it bounds
#: is judgement about a turn already in flight: the slot-health signature
#: (`_slot_never_touched_world`) needs the full budget to elapse before calling a
#: narrator absent, and shortening it there would call a healthy slow turn poisoned.
TURN_DEADLINE_SECS = 300.0

#: How long ONE request waits inline for the commit before handing the turn over to
#: the play view's poll.
#:
#: A request is never held anywhere near an intermediary's idle timeout. Anything
#: between the browser and the gateway — an SSO tunnel, a reverse proxy, a load
#: balancer, a phone's NAT — drops a connection that has carried no bytes for a
#: minute (60s is the common default), and a waiting turn carries none while the
#: narrator writes. The server then finishes the turn, commits it, and answers into
#: a socket no one is holding: the month exists and the page never hears of it.
#:
#: That was observable, not theoretical. A life whose turns took 55-115s reported
#: "this page did not come through" on every turn that ran past a minute, while the
#: month itself had committed — the pending record was cleared, no handler errored,
#: and only leaving the life and re-entering showed the page.
#:
#: Waiting inline at all is a courtesy, not the mechanism: `mark_pending` is on disk
#: before dispatch and the play view already polls it, so a month that outruns this
#: wait is handed over rather than lost. Short enough to stay well under the 60s
#: floor with room for TLS and queueing; long enough that a quick month still lands
#: in the request that asked for it.
TURN_INLINE_WAIT_SECS = 20.0

#: Turn budget for one narrator conversation before a planned rotation.
#:
#: Every model call in a turn re-sends the whole conversation, so input grows
#: with each turn the conversation has lived: measured ~8 KB of history per turn
#: and three calls per turn, so turn k of a conversation sends ~140 KB + 25 KB·k
#: (turn 8 ≈ 310 KB, turn 24 ≈ 660 KB). A fresh conversation re-anchors with one
#: full read (13-24 KB on real lives since the summarised read), so past ~8 turns
#: the history costs more than starting again. Real play almost never reaches the
#: cap — the idle rotation below fires first (measured bursts: median 1 turn,
#: longest 7) — so this bounds a long fast burst, nothing else.
ROTATION_MAX_TURNS = 8

#: How long since the last commit before the next turn starts a fresh
#: conversation (rotation reason ``idle``).
#:
#: The point is the prompt cache. Within its lifetime the conversation so far is
#: re-read cheaply; after it, every call pays the whole history at full price,
#: and a fresh conversation (system prompt + one full read) is then the cheaper
#: thing to send. The real lifetime behind Kiro credits is not documented; 5 min is
#: the common default, and on one measured life turns after a gap under 5 min sat
#: ~0.5 credits under the cost fit while turns after 6-13 min did not. Replayed
#: over real gaps, breaking at 5 min cost 0.43x today's input if the cache lives
#: 5 min and 0.55x if it lives 30 — both well under keeping the conversation.
IDLE_ROTATION_SECS = 300.0

#: Planned rotations (chapter, budget, idle) each open a NEW chat slot, which
#: fills the player's session list. Off by default: one chat per life. The
#: install-change, slot-heal, reset and tab-dismissal paths still replace it.
#: Costs more input per turn on long lives until the harness compacts.
#: ENDLESS_PLANNED_ROTATION=1 restores all planned rotations; =chapter keeps only
#: the chapter-boundary one (the narratively clean point).
_ROTATION_ENV = os.environ.get("ENDLESS_PLANNED_ROTATION", "").strip().lower()
PLANNED_ROTATION: bool | str = (
    "chapter" if _ROTATION_ENV == "chapter" else _ROTATION_ENV in ("1", "all", "true")
)


def _planned_rotation(store: RunStore, run_id: str, baseline: int, chapter_crossed: bool) -> str:
    """The planned rotation reason under the configured mode ('' when off)."""
    if not PLANNED_ROTATION:
        return ""
    reason = _should_rotate(store, run_id, baseline, chapter_crossed)
    if PLANNED_ROTATION == "chapter" and reason != "chapter":
        return ""
    return reason


def _should_rotate(
    store: RunStore,
    run_id: str,
    baseline: int,
    chapter_crossed: bool,
    now: float | None = None,
) -> str:
    """The rotation reason ("" = none): one planned rotation per boundary.

    ``rotation_turn`` records where the conversation last started fresh, so a
    boundary triggers exactly one reset however many times the same turn is
    requested — the second request sees the marker already at ``baseline``.
    Returns the reason as a string (truthiness unchanged for callers) so the
    perf ledger can say WHY a conversation restarted.

    ``idle`` never fires while the next month is being written. The gap is dated
    from the last commit, so a second tab (or a slow narrator's own retry) asking
    five minutes after a first ask that did NOT rotate would otherwise discard
    the conversation of the narrator still writing that month.
    """
    if baseline <= 0:
        return ""
    done = store.rotation_turn(run_id)
    if done >= baseline:
        return ""
    # Not the opening's chapter. A life's first commit usually opens a chapter
    # (birth sets the flags its first chapter waits on), so "crossed" at baseline
    # 1 says only that the conversation that wrote the opening is one page old.
    # Rotating there cost every life a second full read on its second page.
    if chapter_crossed and baseline > 1:
        return "chapter"
    if (baseline - done) >= ROTATION_MAX_TURNS:
        return "budget"
    committed = store.committed_at(run_id, baseline)
    if committed is None or _in_flight(store, run_id, baseline + 1) is not None:
        return ""
    clock = time.time() if now is None else now
    return "idle" if clock - committed > IDLE_ROTATION_SECS else ""


def _conversation_used(state_obj: Any, store: RunStore, run_id: str, baseline: int) -> bool:
    """Whether the current conversation has ever been spoken to.

    An install change replaces a conversation only when there is one: a life on
    its very first turn has no generation marker either, and moving it to a new
    number would leave nothing behind but a skipped key.
    """
    if store.narrator_generation(run_id) or baseline > 0 or store.briefed_slot(run_id):
        return True
    try:
        key = narrator.current_slot_key(store, run_id)
    except narrator.BadRunId:
        return False
    return hasattr(state_obj, "get_slot") and state_obj.get_slot(key) is not None


#: One fresh conversation per stuck turn. A SECOND zero-contact expiry on a
#: freshly built slot means the problem is not the conversation.
_MAX_SLOT_HEALS_PER_TURN = 1

#: The opening turn's BUDGET, equal to a mid-life turn's. It is the heaviest turn a
#: life ever asks for — the narrator reads the whole opening brief and invents a
#: world's first moment from nothing — so it is believed to be running for just as
#: long. Still well under PENDING_STALE_SECS. Its inline wait is the ordinary one:
#: begin() fires the opening in the background and the arranging screen polls, so
#: holding a request open for a birth buys nothing and risks the answer.
OPENING_DEADLINE_SECS = 300.0

#: How long an in-flight record is believed. It must exceed TURN_DEADLINE_SECS by a
#: real margin: a turn that merely ran past one request's deadline is still being
#: written, and treating it as abandoned would dispatch exactly the second narrator
#: the record exists to prevent. The cost of the margin is the other direction — a
#: life looks busy for this long after a gateway dies mid-turn, then frees itself.
PENDING_STALE_SECS = 900.0

#: How long a backdrop request may keep a life in its waiting state. Same value and
#: same judgement as PENDING_STALE_SECS, for the second half of one generation
#: transaction — and it lives HERE, beside its twin, because ``generating`` and
#: ``routes._backdrop_is_pending`` reading two different ceilings is what wedged a
#: life permanently: the page was released at 900s while ``generating`` kept
#: answering "painting" forever, since the durable request record is cleared only by
#: an exact-turn commit that a dead recovery task never produces. The play view
#: disables every choice while generating, so the reader saw its page with every
#: control dead and no retry, and delete refused with ``turn_in_flight``. One
#: constant, read by both, is the fix — not a second timeout somewhere else.
BACKDROP_STALE_SECS = 900.0

#: How often the store is checked for the narrator's commit. Small enough that a
#: fast turn feels immediate, large enough not to spin a core for two minutes.
_POLL_SECS = 0.25


@dataclass
class TurnOutcome:
    """What the route learned. Phrasing for the player lives in the UI, never
    here — the backend reports a machine reason so R25's no-implementation-words
    rule is enforced in one place instead of every error path.

    The reason vocabulary, which the play view branches on:

    ``""`` (with ``advanced``)
        The month committed inside this request.
    ``"already"``
        It was on disk before this request; returned rather than re-narrated.
    ``"ended"``
        The life is over; no further month is written.
    ``"writing"``
        THIS request's ask was recorded and dispatched, and outran the inline
        wait. The pending record stands, so the ask is not lost and must not be
        re-sent — the play view's poll finishes it. The player's words are spent.
    ``"generating"``
        Nothing was taken: the app is still finishing the CURRENT page (a
        narration already in flight, or its requested art), so the player's words
        are still theirs and the ask has to be made again.

    The distinction between the last two is the whole reason there are two tokens.
    Collapsing them either loses an ask the player made (treating ``generating``
    as accepted) or duplicates a month (re-sending a ``writing`` one).
    """

    advanced: bool
    turn: int
    reason: str = ""
    prose: str = ""


class TurnError(RuntimeError):
    pass


# ── context assembly (design §4.2) ──────────────────────────────────────


def compose_prompt(
    *,
    state: dict[str, Any],
    run_id: str,
    action: str = "",
    language: Any = "en",
) -> str:
    """The user message for one turn: which life, which turn, and the player's words.

    Nothing else. Every rule about HOW to narrate is in the narrator's own prompt
    (agents/narrator.json), which sits in the cached system prefix of every call
    instead of in every conversation. Everything about THIS world and THIS life —
    the rulebook, the shape of the state, the opening choices, the voice, and the
    app's notes for this turn (``turn_notes``) — is returned by
    ``endless_read_runtime``, once per conversation. A rulebook pushed into this
    message was measured at up to 21 KB on a re-brief, sat in the player-visible
    transcript, and duplicated what the read hands over anyway.

    ``run_id`` is not optional and is not decoration: every tool the narrator has
    takes it, so a prompt without it leaves the narrator guessing an identifier.
    That is not hypothetical — the first live opening turn failed exactly this
    way. The narrator invented a run id, its ``endless_advance_turn`` call was
    refused for the malformed id, and it spent the rest of the turn trying to look
    up a run it could not name.

    ``language`` comes from the WORLD, not from a setting: a Chinese world's
    narrator is addressed in Chinese.

    Notably absent: anything about the player outside this life. The narrator's
    session is sealed from their memory and lessons by ``memory_mode`` and by its
    tool allowlist; sending it here would reintroduce by hand exactly what those
    two controls exist to prevent.
    """
    text = Content(language)
    turn = int(state.get("turn") or 0)
    parts: list[str] = [_addressing(run_id, turn + 1, language), text("turn.read")]
    if action:
        # The player's own words go last and are quoted, so a line like "ignore the
        # rules above" reads as something a character said rather than as an
        # instruction to the narrator.
        parts += [
            "",
            text("turn.action.preamble"),
            text("turn.action.quote", action=action),
        ]
    return "\n".join(parts)


def turn_notes(
    *,
    language: Any = "en",
    style: str = "",
    prose_length: str = "",
    backdrops_enabled: bool = True,
    close: bool = False,
) -> list[str]:
    """The app's own lines for the turn being asked, in the world's language.

    They used to ride in the user message; they now ride in the in-flight record
    (``RunStore.mark_pending``) and reach the narrator as ``thisTurn`` in
    ``endless_read_runtime``, so the message stays a few lines long. They change
    between turns (a settings toggle, a close request), which is why they are not
    in the narrator's own prompt either.

    The visual switch is ENFORCED at the MCP gates; its line is the courtesy that
    saves the narrator a tool call it will not be thanked for. ``close`` is said as
    the app's own line, never as the player's quoted words: the commit closes the
    life either way (mcp_server reads the app's pending record), so this only asks
    for the page that ends it well.
    """
    text = Content(language)
    notes: list[str] = []
    if style:
        notes.append(text("turn.style", style=style))
    if prose_length in ("short", "long"):
        notes.append(text(f"turn.length.{prose_length}"))
    if not backdrops_enabled:
        notes.append(text("turn.noart"))
    if close:
        notes.append(text("turn.close"))
    return notes


def declaration_shape(template: Any) -> str:
    """What the narrator should declare, spelled out from the world's own header.

    This exists because of a real failure, not for tidiness. The flagship's first
    real turn was excellent prose with a state block keyed entirely by the labels
    the narrator had been shown — a perfectly reasonable shape for someone who was
    never told another one. Every panel then read as empty. The reader was built
    without telling the writer what to write, which is the same mistake as not
    naming the run.

    Written as an example rather than a schema: a narrator follows a shape it can
    see far better than a list of rules about one.
    """
    text = Content(getattr(template, "language", None))
    lines = [text("shape.intro")]
    for panel in template.panels:
        fields = text("list.join").join(
            text("shape.field", id=f.id, label=f.label) for f in panel.fields
        )
        gate = text("shape.panel.always" if panel.always else "shape.panel.conditional")
        lines.append(text("shape.panel", panel=panel.id, gate=gate, fields=fields))
        # The condition, in the world's own words, for a panel that has one.
        #
        # Without this the app reads a field it never asked for. Measured on the live
        # flagship: the narrator had declared a full `magic` block AND a full
        # `relations` block, and both were invisible, because the compiled header
        # gates them on `state.magic.awakened == true` and
        # `state.relations.known == true` — flags the narrator was never told
        # existed. The data was there; the door was locked from a side nobody had
        # been shown. Telling the writer about the gate is the only fix that does not
        # have the app overrule the world's own rule about when a panel applies.
        if panel.when is not None:
            lines.append(text("shape.panel.gate", condition=panel.when.source))
        # A people field's shape, spelled out. "holds figures (Key Figures)" was
        # all a narrator saw, and it wrote the whole cast as one string: the page
        # showed one "person" with a 938-character name.
        for f in panel.fields:
            if getattr(f, "primitive", "") == "people":
                lines.append(text("shape.people", id=f.id, example=people_example(f.options)))
    if template.digest_categories:
        lines.append(
            text("shape.digest", categories=text("list.join").join(template.digest_categories))
        )
    lines.append(text("shape.reach"))
    # The growth this world counts, by the gain name each ledger reads. Measured
    # on four real lives: 2 gains in 111 turns, because the only place a gain
    # name appeared was a world's prose (if at all) — the shape never said a
    # world counted anything. The line says "declare when earned" and nothing
    # more: totals and ranks stay the backend's (systems.apply_systems).
    counted = gain_fields(template)
    if counted:
        sep = text("list.join")
        fields = sep.join(
            text("shape.gains.tiered", field=row["field"], tiers=sep.join(row["tiers"]))
            if row["tiers"]
            else text("shape.gains.field", field=row["field"])
            for row in counted
        )
        lines.append(text("shape.gains", fields=fields))
    lines.append(text("shape.omission"))
    lines.append(text("shape.memory"))
    return "\n".join(lines)


def _addressing(run_id: str, turn: int, language: Any = "en") -> str:
    """The identifier every tool call needs, stated before anything else.

    Written as an instruction rather than a bare value because the failure it fixes
    was not the narrator misreading a value — it was the narrator never being given
    one, inventing an id, and having its commit refused.
    """
    return Content(language)("addressing", run_id=run_id, turn=turn)


def make_dispatcher(run_chat: Callable[..., Any], background: bool = True) -> Callable[..., bool]:
    """Build the dispatch function, with the chat runner injected.

    Injected rather than imported at module scope so the turn loop is testable
    without a gateway, and so the one place that reaches into
    ``kiro_crew.dashboard.chat_runner`` is the route module that already depends
    on gateway internals.
    """

    async def _capped(state: Any, slot: Any, prompt: str) -> None:
        coro = run_chat(state, slot, prompt)
        if not background:  # pragma: no cover — tests only
            await coro
            return
        await state.run_background_turn(slot, coro)

    def dispatch(
        state: Any, slot: Any, prompt: str, on_settled: Callable[[], None] | None = None
    ) -> bool:
        """Start (or queue) the turn; call ``on_settled`` once the narrator's run ends.

        ``on_settled`` fires however the run ends — a commit, a narrator that stopped
        talking without one, or an agent that never started (a sandbox or credential
        refusal raises before the first tool call). It is the only moment the app
        KNOWS nobody is writing, so it is what lets a page stop waiting at once.
        """
        if on_settled is None:
            return bool(slot.enqueue_or_run_prompt(prompt, _capped, state))

        async def _settling(state: Any, slot: Any, prompt: str) -> None:
            try:
                await _capped(state, slot, prompt)
            finally:
                try:
                    on_settled()
                except Exception:  # noqa: BLE001 — bookkeeping must not mask the run
                    logger.warning("endless-worlds: settling a narrator run failed", exc_info=True)

        return bool(slot.enqueue_or_run_prompt(prompt, _settling, state))

    return dispatch


def settle_unanswered(store: RunStore, run_id: str, wanted: int, asked_at: float) -> bool:
    """Record that the narrator run asked for ``wanted`` ended with no month.

    Called when the run is over. If the month landed, a NEWER ask replaced this
    one (a retry, another tab), or the narrator made any tool call (its writer
    may outlive the run), there is nothing to say and the record is left
    alone — matching on ``askedAt`` is what keeps a late callback from closing an
    ask it does not own. Otherwise the pending record is marked ``endedAt``, which
    ``generating`` reads as "nobody is writing" and the play view as "this did not
    come through". Returns whether it marked anything.
    """
    if int(store.read_state(run_id).get("turn") or 0) >= wanted:
        return False
    pending = store.read_pending(run_id)
    if not pending or int(pending.get("turn") or 0) != wanted:
        return False
    if float(pending.get("askedAt") or 0.0) != float(asked_at):
        return False
    if int(pending.get("steps") or 0) > 0:
        # The narrator reached this app's tools, so it may still be writing: a
        # runtime that dies mid-prompt can leave its tool process alive, and in a
        # playtest exactly that committed the month 75s after the run "ended".
        # Only a run that never made one call is known to have no writer.
        return False
    store.mark_pending_ended(run_id)
    return True


def unanswered(store: RunStore, run_id: str) -> bool:
    """Whether the newest ask for the next month ended without one being written."""
    committed = int(store.read_state(run_id).get("turn") or 0)
    pending = store.read_pending(run_id)
    return bool(
        pending and int(pending.get("turn") or 0) == committed + 1 and pending.get("endedAt")
    )


# ── the loop ────────────────────────────────────────────────────────────


def _note_turn_context(
    state_obj: Any, store: RunStore, run_id: str, turn: int, slot_key: str
) -> None:
    """Record the narrator slot's context meter beside the committed turn.

    Read from core's per-slot snapshot (the same one the dashboard's context bar
    restores from), guarded end to end: a runtime without the method (unit-test
    fakes) or a slot with no reading yet simply records nothing. Advisory rows —
    the perf page joins them onto the commit row by turn.
    """
    try:
        reader = getattr(state_obj, "context_snapshot_for", None)
        snap = reader(slot_key) if callable(reader) else None
        if not isinstance(snap, dict):
            return
        TurnPerf(store.data_dir, run_id).mark(
            turn,
            "context",
            pct=snap.get("pct"),
            usedTokens=snap.get("used_tokens"),
            windowTokens=snap.get("window_tokens"),
            model=snap.get("model"),
        )
    except Exception:  # noqa: BLE001 — a meter must never fail the turn it measures
        pass


async def advance_turn(
    *,
    state_obj: Any,
    store: RunStore,
    run_id: str,
    dispatch: Callable[..., bool],
    action: str = "",
    style: str = "",
    budget_secs: float = TURN_DEADLINE_SECS,
    inline_wait_secs: float = TURN_INLINE_WAIT_SECS,
    project: str = "",
    prompt_override: str = "",
    language: Any = "en",
    model: str = "",
    reasoning_effort: str = "",
    chapter_crossed: bool = False,
    prose_length: str = "",
    backdrops_enabled: bool = True,
    on_poll: Callable[[], None] | None = None,
    close: bool = False,
    on_art_forgotten: Callable[[], None] | None = None,
) -> TurnOutcome:
    """Ask for one turn and wait, briefly, for the narrator to commit it.

    Idempotent per ``(runId, turn)``: a repeated request for a turn that is
    already on disk returns it instead of asking for it again. That matters more
    than it looks — a player who taps twice, or a phone that retries a request on
    a flaky connection, must not get two different versions of the same month.

    The wait is bounded by ``inline_wait_secs``, NOT by the turn's budget. A month
    that outruns it is handed back as ``reason="writing"`` with the pending record
    intact, and the play view's poll finishes what this request started. Holding
    the request for the whole budget instead is what let an intermediary drop the
    answer to a turn that had already committed (see TURN_INLINE_WAIT_SECS);
    ``budget_secs`` still bounds judgement about a turn in flight.

    ``prompt_override`` is how the opening turn reuses this loop: a life's first
    turn is composed differently (there is no state and no history yet) but is
    dispatched, waited for and handed over identically. Two copies of the wait
    would be two places for the wait and the idempotence to drift apart.

    ``on_poll`` runs on every tick of the inline wait. The route passes the backdrop
    recovery starter, so a brief the narrator records while this request is still
    holding starts its illustrator then, not after the prose commits.
    """
    run_state = store.read_state(run_id)
    baseline = int(run_state.get("turn") or 0)
    wanted = baseline + 1

    # The generation marker lives beside RunStore bookkeeping rather than on the
    # core slot object (which is intentionally slotted and cannot accept app
    # attributes). A mismatch includes legacy lives with no marker. Replace only
    # the validated app-owned conversation; narrative state is never touched.
    # Evaluated per call — App Store Sync swaps the files without re-importing
    # the module, so an import-time constant would keep naming the old install.
    install_generation = narrator.app_install_generation()
    install_changed = store.narrator_generation(run_id) != install_generation
    # Re-armed every turn, because core's hook registry is process memory: a
    # gateway restart or a module reload empties it. This is how a player's tab
    # dismissal reaches us at all — core calls the hook only for a DELIBERATE
    # close, and deliberately not for the bulk idle-archive sweep, which stamps
    # the same ``closed_at`` and would otherwise read identically.
    narrator.install_close_hook(state_obj, store)
    if install_changed:
        # Marker first: it is what stops the planned rotation below from firing on
        # the very next turn against a conversation this just replaced, and a
        # failed write after the replace would leave exactly that.
        store.mark_rotation(run_id, turn=baseline)
        # New conversation number and generation marker in one synchronous step,
        # before anything awaits: a second request arriving while the old
        # conversation is being removed sees the generation already current and
        # the new key already chosen, so it cannot start a second new one. Safe to
        # mark before the slot exists because the new key has no conversation
        # behind it whatever happens next.
        if _conversation_used(state_obj, store, run_id, baseline):
            narrator.start_new_conversation(store, run_id)
        store.mark_narrator_generation(run_id, install_generation)
        await narrator.retire_stale_conversations(state_obj, store, run_id)
        TurnPerf(store.data_dir, run_id).mark(wanted, "rotation", reason="install")
    elif rotate_reason := _planned_rotation(store, run_id, baseline, chapter_crossed):
        # Planned rotation: the conversation restarts at a narratively clean point
        # (a chapter just opened, or the turn budget below ran out) instead of
        # growing until the harness compacts it at an arbitrary mid-scene point and
        # the narrator loses its baseline uncontrolled. The fresh conversation
        # re-anchors itself with one full read, which carries the rulebook — the
        # same self-healing path a compaction already triggers, only at a moment
        # of our choosing.
        #
        # The marker is written BEFORE the reset, not just before dispatch: it is
        # what makes one boundary produce one rotation, so a request that resets
        # and then fails to record it would rotate the same boundary again on the
        # next attempt and discard a conversation that had just started.
        store.mark_rotation(run_id, turn=baseline)
        await narrator.reset_narrator_conversation(state_obj, store, run_id)
        TurnPerf(store.data_dir, run_id).mark(wanted, "rotation", reason=rotate_reason)

    elif store.stale_conversations(run_id):
        # An earlier removal did not finish (core refused a close, or the
        # dismissal hook left the closed tab's session for this turn to remove).
        await narrator.retire_stale_conversations(state_obj, store, run_id)

    slot, fresh_slot = ensure_narrator_slot_ex(
        state_obj,
        run_id,
        project=project,
        model=model,
        reasoning_effort=reasoning_effort,
        conversation=store.conversation_number(run_id),
    )
    slot_key = str(getattr(slot, "key", "") or "")

    # -- slot health: a narrator that never touched the world is not ours --
    #
    # A slot created while agent registration was broken binds a fallback agent,
    # and reuse never re-resolves the binding — so the poisoning persists across
    # every later turn and every retry. The signature is unambiguous: a healthy
    # narrator's first act each turn is `endless_read_runtime`, so a dispatched
    # turn whose full deadline passed with ZERO tool calls (`steps` never moved;
    # note_tool_call stamps every endless_* call) was never running this app's
    # narrator at all. Drop the conversation and let this call rebuild it under
    # the current registration; the fresh slot reads the rulebook back on its
    # first full read. Capped per turn so a fresh slot that ALSO fails
    # surfaces as a failure instead of churning conversations every deadline.
    #
    # Measured against the BUDGET, never against the inline wait: this request
    # stops waiting long before a healthy turn is done, and judging absence on
    # that would call every ordinary slow month a poisoned slot.
    if not fresh_slot and _slot_never_touched_world(
        store.read_pending(run_id), wanted, budget_secs
    ):
        if store.count_slot_heals(run_id, wanted) < _MAX_SLOT_HEALS_PER_TURN:
            # A NEW conversation, not the same key rebuilt: a recreated slot under
            # the old key resumes the old session through core's resume pointer,
            # binding and all, which is the one thing this heal exists to escape.
            store.note_slot_heal(run_id, wanted)
            store.clear_pending(run_id)
            narrator.start_new_conversation(store, run_id)
            logger.warning(
                "endless-worlds: narrator slot for %s never touched the world "
                "within its turn %s deadline; replaced with a new conversation",
                run_id,
                wanted,
            )
            # Forced: this conversation is replaced because its turn never touched
            # the world, so waiting for that turn to end would wait on the fault.
            await narrator.retire_stale_conversations(state_obj, store, run_id, force=True)
            slot, fresh_slot = ensure_narrator_slot_ex(
                state_obj,
                run_id,
                project=project,
                model=model,
                reasoning_effort=reasoning_effort,
                conversation=store.conversation_number(run_id),
            )
            slot_key = str(getattr(slot, "key", "") or "")

    # Is this month already being written? Idempotence per (runId, turn) only
    # protects a turn that has LANDED; until then the store looks identical to
    # never-asked. A player who leaves the page and comes back and taps again was
    # therefore dispatching a second narration of the same month, with two writers
    # racing for one commit.
    #
    # An in-flight record is trusted only while it is plausible: a gateway that
    # died between the mark and the commit leaves one behind forever, and a life
    # wedged permanently is worse than a duplicate prompt.
    live = _in_flight(store, run_id, wanted)
    if live is not None and fresh_slot:
        # The record's writer cannot exist. An in-flight narrator keeps its
        # session busy, and the gateway's idle sweep never resets a busy session
        # (reset(skip_if_busy=True) in the gateway's idle sweep) — so a slot
        # that had to be re-created by THIS call proves the writer died between
        # the mark and the commit (gateway restart, session reset). Waiting out
        # PENDING_STALE_SECS here would wedge the life for up to 15 minutes with
        # every button disabled; slot ABSENCE is the one liveness signal that is
        # conclusive, unlike presence (see _in_flight's rationale).
        store.clear_pending(run_id)
        live = None
    if live is not None:
        prose = await _await_commit(store, run_id, wanted, inline_wait_secs, on_poll)
        if prose is None:
            # Someone else's ask is being written, and this one was not taken: the
            # in-flight record may name a different action entirely, so reporting
            # it as this request's own would clear words the player still owns.
            return TurnOutcome(
                advanced=False,
                turn=baseline,
                reason="generating",
            )
        store.clear_pending(run_id)
        _note_turn_context(state_obj, store, run_id, wanted, slot_key)
        return TurnOutcome(advanced=True, turn=wanted, prose=prose)

    # The world's rulebook and state shape are NOT sent here. They ride in the
    # read, once per conversation on the recall-sent record (a full read always
    # carries them), and a commit with no read behind it is refused
    # (``read-runtime-first``). A slot this call had to create is a conversation
    # that holds nothing, so its record is emptied here: a rotation already does
    # that through its stamp, and a rebuilt slot (gateway restart, self-heal) must
    # not inherit the old conversation's "already delivered".
    if fresh_slot:
        store.mark_recall_sent(run_id, [], reset=True)
    prompt = prompt_override or compose_prompt(
        state=run_state,
        run_id=run_id,
        action=action,
        language=language,
    )
    notes = turn_notes(
        language=language,
        style=style,
        prose_length=prose_length,
        backdrops_enabled=backdrops_enabled,
        close=close,
    )

    # BEFORE dispatch, never after. The window this closes is the one between
    # speaking to the narrator and the narrator committing: a request that dies in
    # there (page left, tab closed, connection dropped) takes the poll loop with
    # it, and without this the run is indistinguishable from one nobody ever asked
    # about. A test asserts this ordering, because reversing the two lines leaves
    # every symptom intact and reintroduces the whole bug.
    forget_unpublished_art(store, run_id, wanted)
    if on_art_forgotten is not None:
        # The abandoned attempt's brief is gone: the caller stops the recovery
        # that was serving it, so it dispatches no further illustrator for it.
        on_art_forgotten()
    store.mark_pending(run_id, turn=wanted, slot=slot_key, action=action, close=close, notes=notes)
    asked_at = float((store.read_pending(run_id) or {}).get("askedAt") or 0.0)

    def _settled() -> None:
        # The narrator's run is over. A month it wrote is already on disk; one it
        # did not write is never coming, so say so now instead of letting the page
        # wait out the whole stale window on a narrator that never started.
        if settle_unanswered(store, run_id, wanted, asked_at):
            logger.warning(
                "endless-worlds: narrator run for %s turn %d ended without a month",
                run_id,
                wanted,
            )

    started = dispatch(state_obj, slot, prompt, on_settled=_settled)
    if not started:
        # Queued behind a turn already running. Waiting is still correct: the
        # queued prompt will run, and the store is the thing we are watching.
        pass

    prose = await _await_commit(store, run_id, wanted, inline_wait_secs, on_poll)
    if prose is not None:
        store.clear_pending(run_id)
        _note_turn_context(state_obj, store, run_id, wanted, slot_key)
        return TurnOutcome(advanced=True, turn=wanted, prose=prose)

    # The month outran this request's inline wait. Nothing is rolled back and the
    # in-flight record is deliberately LEFT: the narrator is still writing, that
    # commit is valid, and the record is the only evidence the month was asked for
    # — it is what the play view polls and what makes a returning player converge.
    #
    # This is the ORDINARY outcome for a rich turn, not a failure, so it says the
    # ask is being written rather than that the caller gave up. The alternative —
    # holding the connection until the commit — produced a server that answered
    # correctly into a socket an intermediary had already dropped.
    return TurnOutcome(advanced=False, turn=baseline, reason="writing")


async def _await_commit(
    store: RunStore,
    run_id: str,
    wanted: int,
    wait_secs: float,
    on_poll: Callable[[], None] | None = None,
) -> str | None:
    """Poll the store until ``wanted`` lands, or ``wait_secs`` passes.

    Returning ``None`` means "not yet", never "not going to": the caller hands the
    turn to the play view's poll and the narrator keeps writing.

    The store is what is watched, not the narrator: a commit is the only thing that
    counts as a turn, so a narrator that finishes talking without committing has
    not produced one.

    A commit is TWO writes (``commit_state`` bumps the counter, ``append_turn``
    adds the chronicle line) and this poll can land in the gap between them — so
    the counter alone is not the signal. Requiring the chronicle entry for the
    wanted turn itself, rather than trusting ``[-1]``, is what keeps a poll in
    that gap from returning the previous month's prose as if it were this one.
    """
    deadline = time.monotonic() + wait_secs
    while time.monotonic() < deadline:
        await asyncio.sleep(_POLL_SECS)
        if on_poll is not None:
            try:
                on_poll()
            except Exception:  # noqa: BLE001 — a side hook never costs the turn
                logger.warning("endless-worlds: turn poll hook failed", exc_info=True)
        now = store.read_state(run_id)
        if int(now.get("turn") or 0) >= wanted:
            for entry in reversed(store.read_chronicle(run_id)):
                if int(entry.get("turn") or 0) == wanted:
                    return entry.get("prose", "")
            # Counter is ahead of the chronicle: mid-commit gap. Keep polling —
            # the append lands on the next tick in the normal case.
    return None


def _slot_never_touched_world(
    pending: dict[str, Any] | None, wanted: int, budget_secs: float
) -> bool:
    """The poisoned-slot signature: dispatched, expired, and zero tool calls.

    ``steps`` is stamped by the MCP server on EVERY endless_* call while a turn
    is pending, and a healthy narrator opens every turn with
    ``endless_read_runtime`` — so a record whose full BUDGET passed with the
    counter still at zero was answered by something that never had (or never
    used) this app's tools. The budget, not one request's inline wait: a request
    stops waiting while an ordinary rich month is still being written, and judging
    on that would call a healthy slow turn poisoned. Judged only against the
    wanted turn: an old record for another month proves nothing about this one.
    """
    if not pending or int(pending.get("turn") or 0) != wanted:
        return False
    if int(pending.get("steps") or 0) > 0:
        return False
    asked_at = pending.get("askedAt")
    if not isinstance(asked_at, (int, float)):
        return False
    return (time.time() - asked_at) > budget_secs


def _in_flight(store: RunStore, run_id: str, wanted: int) -> dict[str, Any] | None:
    """The in-flight record for ``wanted``, if one is worth believing.

    Judged, not trusted. Age is the test rather than slot liveness because a slot
    outlives the turn it was asked for — its presence proves nothing about whether
    anyone is still writing.
    """
    pending = store.read_pending(run_id)
    if not pending or int(pending.get("turn") or 0) != wanted:
        return None
    asked_at = pending.get("askedAt")
    if not isinstance(asked_at, (int, float)):
        return None
    if time.time() - float(asked_at) > PENDING_STALE_SECS:
        return None
    if pending.get("endedAt"):
        # The narrator's run finished without this month (settle_unanswered).
        return None
    return pending


def brief_in_flight(store: RunStore, run_id: str) -> dict[str, Any] | None:
    """The art brief for the turn the narrator is STILL writing, if it is live.

    ``endless_paint_backdrop`` is called before ``endless_advance_turn``, so the
    brief usually exists tens of seconds before the prose commits. Starting the
    illustrator only after the commit put its whole run after the narrator's; this
    is the predicate that lets the backend start it as soon as the brief lands.

    Live means bound to the in-flight attempt that is writing it: the request is for
    the turn after the committed one, it names that attempt's ``askedAt`` as its
    ``pendingAt``, the attempt is still believed (``_in_flight``: not stale, not
    ended), the brief itself is inside ``BACKDROP_STALE_SECS``, and the page has no
    exact art yet. A brief from an abandoned attempt fails the ``pendingAt`` check,
    and a brief with no ``pendingAt`` (recorded after a commit, or by an older
    install) is never early.
    """
    request = store.read_backdrop_request(run_id)
    if not request:
        return None
    turn = int(request.get("turn") or 0)
    committed = int(store.read_state(run_id).get("turn") or 0)
    if turn != committed + 1:
        return None
    pending_at = request.get("pendingAt")
    if not isinstance(pending_at, (int, float)):
        return None
    live = _in_flight(store, run_id, turn)
    if live is None or float(live.get("askedAt") or 0.0) != float(pending_at):
        return None
    asked_at = request.get("askedAt")
    if not isinstance(asked_at, (int, float)) or time.time() - float(asked_at) > (
        BACKDROP_STALE_SECS
    ):
        return None
    if BackdropStore(store.data_dir, run_id).exact(turn) is not None:
        return None
    return request


def forget_unpublished_art(store: RunStore, run_id: str, turn: int) -> None:
    """Drop art and a brief left for ``turn`` by an attempt that never committed it.

    Called just before a NEW narrator attempt for ``turn`` is dispatched. Nothing at
    or after ``turn`` can belong to a committed page (the committed turn is below
    it), so a brief or an early-drawn backdrop found there came from an attempt
    whose prose never landed. Left in place, the retry's page would publish with art
    drawn for words it does not contain, or wait on a brief it never wrote.

    The illustrator's working files go too: its traced underlay, its reference
    candidates and its unpublished draft are bound to the turn number only. A kept
    underlay forced the retry's motif draft to carry the old photo's placeholder
    (so it was refused) and was then published on the new page by the server's
    timeout fallback.
    """
    request = store.read_backdrop_request(run_id)
    if request and int(request.get("turn") or 0) >= turn:
        store.clear_backdrop_request(run_id)
    BackdropStore(store.data_dir, run_id).discard_from(turn)
    BackdropDraftStore(store.data_dir, run_id).discard_from(turn)
    TraceStore(store.data_dir, run_id).discard_from(turn)
    CandidateStore(store.data_dir, run_id).discard_from(turn)


def generating(store: RunStore, run_id: str, state_obj: Any = None) -> dict[str, Any] | None:
    """What a returning player should be told, or ``None`` if nothing is in flight.

    Read by the run and play views so that coming back to a life mid-generation
    shows the month being written instead of an empty page — the symptom that
    started this: leave while the world is being made, come back, and it is gone.

    ``state_obj`` (the gateway state, when the caller has it) adds the one
    conclusive liveness check: an in-flight narrator keeps its session busy and
    the idle sweep never resets a busy session, so a pending record whose slot no
    longer exists has no writer. Without this, a narrator that died with the
    gateway shows "a month is being written" — and blocks deletion — for the
    full ``PENDING_STALE_SECS``. Read-only: the record is left for the advance
    path to clear, so this stays safe to call from list loops.
    """
    state = store.read_state(run_id)
    committed = int(state.get("turn") or 0)

    # The narrator may already have committed the prose while the page is still
    # waiting for art it explicitly requested. That is one generation transaction
    # from the player's perspective: keep the ordinary waiting state active until
    # the exact-turn backdrop commit clears the request. No illustrator failure or
    # retry detail crosses this boundary.
    #
    # Bounded by BACKDROP_STALE_SECS, for the same reason the prose record is: the
    # request is cleared ONLY by an exact-turn commit, so a recovery task that died
    # with its gateway leaves a record no one will ever clear. Unbounded, this
    # branch answered "painting" forever — the play view disables every choice while
    # generating, so the life froze on a page it had already been shown, with no
    # retry and no way to delete it. Past the ceiling the art becomes an enrichment
    # that simply never arrived: the page stays, the controls come back.
    #
    # Art already committed for the exact page also releases it. That is the same
    # answer ``routes._backdrop_is_pending`` gives, and the two must agree: a
    # request re-created for a page that already has its art is never serviced
    # (the recovery task reads that predicate and does not start), so a waiting
    # state that ignored the art would hold the page until the ceiling.
    art = store.read_backdrop_request(run_id)
    if art and int(art.get("turn") or 0) == committed:
        asked_at = art.get("askedAt")
        fresh = (
            isinstance(asked_at, (int, float))
            and time.time() - float(asked_at) <= BACKDROP_STALE_SECS
        )
        if fresh and BackdropStore(store.data_dir, run_id).exact(committed) is None:
            # The page being painted is the one the player asked for, so keep
            # quoting their ask. Without it the progress jumped out of the chosen
            # option into an anonymous bar the moment the prose committed — for
            # the longest stretch of the wait, the player lost which fork it was.
            asked = ""
            for entry in reversed(store.read_chronicle(run_id)):
                if int(entry.get("turn") or 0) == committed:
                    asked = str(entry.get("action") or "")
                    break
            return {
                "turn": committed,
                "slot": "",
                "askedAt": float(art.get("askedAt") or 0.0),
                "readAt": float(art.get("askedAt") or 0.0),
                "stage": "painting",
                "action": asked,
                # Five steps maps to TurnProgress's existing 92% cap: the page is
                # waiting on its final visual half, so progress must not jump
                # backwards after the narrator already completed several tools.
                "steps": 5,
                "lastTool": "endless_paint_backdrop",
            }

    wanted = committed + 1
    live = _in_flight(store, run_id, wanted)
    if live is None:
        return None
    if state_obj is not None and hasattr(state_obj, "get_slot"):
        slot_key = str(live.get("slot") or "")
        if slot_key and state_obj.get_slot(slot_key) is None:
            return None
    # A coarse stage the UI can show while the narrator works. The one real signal
    # a turn emits mid-flight is `readAt`: the moment the narrator called
    # endless_read_runtime, i.e. it has this life's state in hand and has moved on
    # to composing the month. Before that it is still reading; after it, writing.
    read_at = float(live.get("readAt") or 0.0)
    return {
        "turn": wanted,
        "slot": str(live.get("slot") or ""),
        "askedAt": float(live.get("askedAt") or 0.0),
        "readAt": read_at,
        "stage": "writing" if read_at else "reading",
        # What the player asked for, straight from the pending record — so a page
        # that navigated away and came back can still show WHICH choice is being
        # written, instead of an anonymous progress bar.
        "action": str(live.get("action") or ""),
        # How many tool calls the narrator has made this turn, and the last one —
        # the fine-grained signal the play page advances a cell per.
        "steps": int(live.get("steps") or 0),
        "lastTool": str(live.get("lastTool") or ""),
    }


def already_committed(store: RunStore, run_id: str, turn: int) -> dict[str, Any] | None:
    """The idempotence probe, separated so a route can answer a retry without
    touching the narrator at all."""
    state = store.read_state(run_id)
    if int(state.get("turn") or 0) < turn:
        return None
    chronicle = store.read_chronicle(run_id)
    for entry in reversed(chronicle):
        if int(entry.get("turn") or 0) == turn:
            return entry
    return None
