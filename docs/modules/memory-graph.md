# Memory graph (world-memory fact layer)

The fact layer of a life: "what happened," authoritative, append-only, per-life.
A turn's structured `memory` delta rides in the *same* chronicle line as its
prose, so facts and story commit or fail together and there is no second log to
drift. `build_index(chronicle)` walks entries in order and derives the whole
graph — entities, events, threads, relations, echo timings — as a disposable,
reconstructable projection; the chronicle is the single source of truth.
Nothing is ever inferred from prose: a turn without a structured `memory` block
contributes zero facts. This module is the fact half of a deliberate split — the
meaning half (keepsakes, story cards, star lenses) is in
[meaning-layer.md](meaning-layer.md), which cites facts and never mutates them.

## Layout

| Path | What it is |
|---|---|
| `backend/memory_graph.py` | the fact graph itself — `build_index`, `event_id`, `sanitize_memory`, `project_relations`, `recall_candidates`, `echo_markers`, `event_neighbourhood`, and `star_payload` |
| `backend/memory_routes.py` | the HTTP surface that commits/serves the graph and gates disclosure per life (star payload, echo markers, legacy bridge) |
| `backend/tests/test_memory_graph.py` | the pinning tests for index rebuild, validation, relations, recall, echoes, and the tool surface (no partial write, `(runId,turn)` idempotency, per-life candidate isolation, bounded neighbourhood) |
| `backend/tests/test_full_chain.py` | the one birth-to-inheritance life test that exercises the whole memory-graph chain end to end |
| [`../design/memory-graph-design.md`](../design/memory-graph-design.md) | the design rationale (§1–§15) these contracts implement |

## Load-bearing contracts

- **The chronicle is the single source of truth; the index is rebuildable and
  byte-stable.** Everything `build_index` produces is derived by an ordered walk
  over order-preserving collections, so two rebuilds are identical and disabling
  every index still reconstructs the same graph. This is what lets the index be
  treated as a cache rather than data. Pinned by
  `test_rebuilding_the_index_is_byte_stable` and
  `test_relation_projection_is_stable_and_keeps_its_sources`.

- **Only structured declarations become facts — never prose.** `build_index`
  skips any entry whose `memory` is not a dict, so reminiscing in narration
  creates no node or edge. Continuity is a thing the world *declares*, not a
  thing a reader infers, which is what makes every fact traceable.

- **Canonical event ids are server-minted.** `event_id(turn, key)` mints
  `event-<turn>-<key>`; the narrator supplies only `key`, unique within its turn.
  The shape is a plain SLUG, not the `event:<turn>:<key>` it once was, because this
  is the one internal id the narrator is SHOWN (`memoryCandidates`, its own
  `echoes`) and a narrator writes in the shapes it is shown — the colon came back
  as `character:lin-shuang` in its entity ids and failed the id rule every time.
  Nothing the narrator can see now carries a separator it must not use
  (`test_the_canonical_id_shape_is_a_slug_the_narrator_can_safely_mirror`), and
  the same id written where a `key` belongs is unwrapped rather than nested
  (`test_a_canonical_id_written_where_a_key_belongs_is_unwrapped`).
  Because the id encodes the turn, a `key` collision within one turn is the only
  uniqueness the caller has to resolve — and it resolves it by suffixing rather than
  refusing (`test_a_reused_event_key_is_suffixed_so_both_events_survive`), so both
  events survive. Ids from another run cannot be forged.

- **Repair first, drop last — the block is fixed, not refused, and the turn is never
  blocked.** `sanitize_memory(memory, index, *, turn)` returns a CLEAN block with the
  narrator's slips REPAIRED, plus a `dropped` list — one entry per thing genuinely
  removed, each with an exact `field` path (e.g. `memory.events[0].participants[0]`),
  an `expected`, and a narrator-facing `detail`. The slips a narrator actually makes
  are spelling, not meaning, so each is repaired in place:
  - a **malformed id or reference** — a colon namespace (`character:lin-shuang`), an
    unslugified space (`darkflame court`) — is repaired by `repair_id` /
    `_repair_ref`, which prefer the reading the graph already knows so a reference
    lands on the entity it meant instead of minting a near-duplicate beside it
    (`test_a_namespaced_entity_id_is_repaired_not_dropped`,
    `test_a_repaired_reference_lands_on_the_entity_it_meant`). The colon shape is not
    the narrator's invention: `read_runtime` shows it canonical event ids, and it
    mirrors them. Only an id with nothing usable left is dropped
    (`test_an_id_with_nothing_usable_left_is_still_dropped`). The same instinct in a
    shape the id rule cannot see — `character-lin-shuang`, a legal slug — is unwrapped
    ONLY when what remains is an id the graph already knows, since `place-of-bones` is
    an id in its own right
    (`test_a_kind_prefixed_id_is_only_unwrapped_when_it_lands_on_a_known_entity`);
  - a **closed vocabulary** (kind, disclosure, importance, thread effect, relation
    change) accepts a synonym and maps it to the canonical member via `_repair_word`
    (longest-hint-first substring match), falling back to that vocabulary's
    documented `DEFAULT_*`; every consumer therefore still sees only the closed set
    (`test_a_narrators_word_for_a_disclosure_is_read_not_refused`,
    `test_a_narrators_word_for_a_relation_change_is_read_not_refused`,
    `test_an_unknown_kind_is_kept_as_object_not_dropped`,
    `test_an_unknown_kind_on_a_known_entity_adopts_the_established_kind`). A kind
    still never changes without an explicit merge — the re-mention is recorded at the
    established kind (`test_an_entity_kind_conflict_keeps_the_established_kind`);
  - a **missing title or summary** is taken from whichever of the two was written
    (`_lead` cuts a title-length lead at a clause boundary), and a missing key is
    derived from the title, since a key only has to be unique inside its own turn
    (`test_a_titleless_event_takes_its_title_from_its_summary`,
    `test_a_summaryless_event_takes_its_summary_from_its_title`,
    `test_an_event_named_only_by_its_summary_still_gets_a_key`). An event is dropped
    only when it has neither title nor summary
    (`test_an_event_with_neither_title_nor_summary_is_dropped`);
  - a **colliding event key** (used twice this turn, or already recorded for this
    turn) is suffixed `-2`, `-3`, … so both events survive and history is still
    append-only (`test_a_reused_event_key_is_suffixed_so_both_events_survive`,
    `test_a_key_already_recorded_for_this_turn_is_suffixed_not_dropped`);
  - an **old event named by its bare key** resolves to its canonical id in `echoes`,
    `corrects` and `reasonEvent` (`test_a_bare_event_key_in_an_echo_resolves_to_its_canonical_id`);
  - a **relation whose `reasonEvent` names nothing** keeps the relation and loses only
    the reason, which was always optional
    (`test_a_dangling_reason_costs_the_reason_not_the_relation`).

  What is still DROPPED is exactly what repairing would have to INVENT: a reference to
  an entity never declared (participant, `place`, relation endpoint), an `echoes` /
  `corrects` naming an event that does not exist, a relation with no type, and anything
  whose id repairs to nothing. Nothing is auto-created and nothing is back-filled from
  prose (`test_unknown_participant_is_dropped_but_the_event_survives`,
  `test_same_name_different_id_is_never_merged`,
  `test_a_non_place_place_is_dropped_but_the_event_survives`). Repairs are LOGGED
  (`logger.info`), never warned: the narrator cannot act on them and the shapes it is
  shown are what provoked most of them. The caller (`mcp_server._advance_turn`) commits
  the repaired block and surfaces only the genuine drops as non-blocking
  `panel: "memory"` warnings; a block whose parts all fail records no memory.
- **A thread is its own namespace, not an entity — naming it opens it.** Threads
  are tracked in `index["threads"]` (opened/resolved/lastTouched), built from events
  and independent of `entities`. So opening a thread needs no prior `kind:thread`
  entity: an event's `threads` entry with effect `opened` DECLARES it
  (`test_opening_a_thread_needs_no_prior_entity`), and `advanced`/`resolved` on a
  thread never opened is kept and opens it on that first touch — `build_index` sets
  `opened` on the first record whatever its effect, so the thread reads as open
  afterwards rather than being invisible to every open-threads reading
  (`test_advancing_a_never_opened_thread_opens_it_on_that_first_mention`,
  `test_resolving_a_previously_opened_thread_is_kept`). At the tool surface a bad
  reference is salvaged and the event still recorded
  (`test_a_bad_reference_is_salvaged_and_the_turn_keeps_the_event`), and a `memory`
  sent as a JSON string is recovered or else dropped
  (`test_memory_sent_as_a_json_string_is_recovered`,
  `test_memory_sent_as_a_non_json_string_is_dropped_not_fatal`).

- **Append-only and `(runId, turn)` idempotent — a retry never duplicates.**
  History is never rewritten: a key already recorded for this turn does not
  overwrite that event, it steps aside to a free suffix
  (`test_a_key_already_recorded_for_this_turn_is_suffixed_not_dropped`). Turn-level
  idempotence is upstream — at the tool surface a retried turn returns `committed:false` and the
  rebuilt index still holds exactly one event and one relation. Pinned by
  `test_a_retried_turn_never_duplicates_nodes_or_edges`.

- **Relations are a stable projection that never erases history.**
  `project_relations(index)` folds the ordered change list per `(from, type, to)`:
  `set` establishes, `increase`/`decrease` move a level, `cleared` ends but keeps
  every prior change with its `reasonEvent`. The UI must both show the current
  reading and explain the turns behind it, so the reading opens into its causes.
  Pinned by `test_relation_projection_is_stable_and_keeps_its_sources` and
  `test_cleared_ends_a_relation_but_never_erases_its_history`.

- **Echo recall is deterministic and cooldown-guarded; the system proposes, the
  narrator decides.** `recall_candidates(index, *, turn, action, limit=...)`
  scores old events entirely deterministically (shared entities, name mention in
  the action text, open threads, dormant importance) and caps the result; a
  just-echoed event rests before it can recall again (via `echoedAt`).
  Candidates go to the narrator, so `hidden` events are eligible here —
  continuity is exactly what `hidden` is for; the player-facing filter lives in
  `echo_markers`. Cap and cooldown pinned by
  `test_candidates_never_exceed_the_cap` and
  `test_cooldown_a_just_echoed_event_rests`; recall behavior by
  `test_an_open_thread_is_recalled_and_a_resolved_one_scores_lower`,
  `test_the_player_action_mentioning_a_name_recalls_the_event`,
  `test_too_recent_events_are_not_memories_yet`.

- **An echo references a prior event id, and a marker requires BOTH ends known.**
  An echo edge exists only when a new event names an older canonical id in
  `echoes`; prose alone fabricates nothing
  (`test_prose_alone_never_fabricates_a_marker`). `echo_markers(chronicle)`
  emits a player-facing marker only when *both* the source and the answering
  event are `known` — an echo of something merely `foreshadowed`/`hidden` would
  make the UI explain what the world has not revealed. Disclosure filtering
  pinned by `test_a_declared_echo_becomes_a_traceable_marker`,
  `test_a_source_the_player_has_not_lived_never_surfaces`, and
  `test_a_hidden_current_event_never_surfaces_either`.

- **Life isolation via non-resolving cross-life ids.** An echo target must be a
  canonical id of an event *in this life*, which makes referencing another run
  structurally impossible (another run's ids do not resolve): pinned by
  `test_a_dangling_echo_is_dropped_but_the_event_survives`. Recall is per-run at the
  tool surface too — a second run sharing the store returns no `memoryCandidates`
  (`test_read_runtime_returns_candidates_from_this_life_only`). Follow-up reads
  are bounded: `event_neighbourhood(index, ids)` resolves only the named events
  and their directly involved entities, never the whole graph, and silently omits
  unknown ids (`test_read_runtime_serves_a_bounded_neighbourhood_by_id`).

- **A fateful pick is a decision event the app mints; the narrator never writes
  it.** When a committed turn's action is exactly a label on the page just before
  it, `mcp_server._picked_choice` records `picked: {id, label, fateful}` on the
  chronicle line — an app-observed fact, not prose. For a fateful pick
  `build_index` (via `_decision_event`) derives `event-<turn>-decision`
  (`DECISION_KEY`): `major`, `known`, no participants, `origin: "choice"`. It goes
  through the ordinary recall path: once dormant it is a `recall_candidates` row
  (carrying `origin`, held on a delta read like any candidate), an `echoes` of it
  is an echo marker, and the star payload shows it. Saved lives showed why: on an
  84-turn life only 10 of 32 fateful picks were ever answered again. A narrator
  event keyed `decision` is suffixed by `sanitize_memory`, so both survive.
  Decision events are excluded from `life_centre`'s denominator and name no
  participant, so they never move the centre. Free text and an older page's
  labels record no pick. Pinned by
  `test_story_memory.test_a_fateful_pick_is_recorded_and_becomes_a_decision_event`,
  `test_free_text_records_no_pick_and_a_plain_pick_no_event`,
  `test_only_the_page_just_before_counts`,
  `test_a_dormant_decision_comes_back_through_recall`,
  `test_a_narrator_key_named_decision_steps_aside`,
  `test_a_retried_pick_mints_one_event_and_rebuilds_byte_stable`, and
  `test_decision_events_do_not_move_the_life_centre`.

- **People cards: how each person stands with the protagonist, derived, never
  written.** `people_cards(index, *, turn, action)` returns at most `MAX_PEOPLE`
  cards (`id`, `name`, `summary?`, `lastSeen`, `lastEvent`, `stance`) for the
  characters the player's action names, then those in the last two turns'
  events, plus one `offstage` card for a character unseen for
  `DORMANT_AFTER_TURNS` who still stands in an active relation with the centre.
  `stance` is the `project_relations` reading between that person and `player` or
  the life centre, both directions. `_read_runtime` sends them as `people`; each
  card's recall-sent mark includes a digest of its body, so an unchanged card is
  named as `held` on a delta read and a card whose standing moved is sent again in
  full. Pinned by
  `test_story_memory.test_a_named_person_carries_their_standing_and_when_they_were_last_seen`,
  `test_one_offstage_person_is_someone_still_tied_to_the_protagonist`,
  `test_the_cards_are_capped_with_the_offstage_slot_kept`, and
  `test_an_unchanged_card_is_held_and_a_changed_one_is_sent_again`.

## Disclosure is enforced server-side

`star_payload(index, keepsakes=None)` admits only `known` events, so a
hidden/foreshadowed event is *absent from the payload* and no client filter can
leak it — the whole-blob leak check in
`test_hidden_events_never_enter_the_star_payload` scans nodes, edges, and
relations. The payload is a sparse, layout-agnostic projection shared by every UI
lens; its selection and lens-free stability are documented with the meaning
layer, since the lenses are player-meaning surfaces. See
[meaning-layer.md](meaning-layer.md).

## One life, one centre

`PLAYER` (`"player"`) is the entity every life has without declaring it. Nothing
told the narrator that — `shape.memory` asks it to declare "a person a turn
introduces", and the person a *named* life introduces first is the one living it
— so a narrator declares the protagonist as a character of its own and addresses
everything to that id. Measured on a live life: `chen-yu` (陈屿) carried 26 of 26
event participations and all 5 relations while `player` carried none. Two ids for
one person, which the people lens rendered as two selectable centres — and the one
it defaulted to was the empty one, reading "no relationship recorded yet" about
the very person whose relationships they were.

Both halves are closed:

- **The contract names it.** `shape.memory` (in `content/*.json`) states that the
  protagonist already exists as `player`, that their events and relations go to
  that id, and that naming them means declaring `player` itself rather than
  minting a second id.
- **The centre is resolved, not assumed.** `life_centre(index)` returns
  `{"id", "name"}` and rides in `star_payload` as `centre`, so a life already
  written the other way reads correctly and the client guesses nothing. `player`
  wins whenever the graph references it at all — a declared identity is never
  second-guessed. Only when `player` is entirely unreferenced does a substitute
  apply, and only for the character present in strictly more than
  `CENTRE_EVENT_SHARE` of the life's events: a share at most one character can
  hold and a supporting character cannot. Below it, `player` stands, because a
  life with no evident centre must not be handed an invented one. An empty `name`
  is the client's cue to use its own word for "me".

Pinned by `test_the_declared_protagonist_becomes_the_centre_when_player_is_unused`,
`test_a_referenced_player_is_never_second_guessed`,
`test_no_character_with_a_majority_leaves_the_centre_where_it_was`,
`test_a_non_character_in_every_event_is_never_the_centre`, and
`test_the_centre_rides_in_the_star_payload_so_the_client_guesses_nothing`.

## Turn-zero thread state

`build_index` records a thread's first touch as `opened`, including turn zero.
An unresolved thread has `resolved: null`; zero is a real resolution turn, not
an absence marker. `recall_candidates`, `star_payload`, and `legacy.candidates`
check for `None` rather than truthiness. This keeps an inherited open thread
open and an inherited resolved thread closed, without rewriting its first turn
when the heir mentions it. The index is rebuilt, so no saved-file migration is
needed. Pinned by
`test_game_state_integrity.test_an_inherited_thread_keeps_its_open_state_at_turn_zero`
and `test_an_inherited_resolved_thread_stays_resolved`.

- **What the player carries is declared, folded forward and handed back on every
  read.** `memory.holdings` entries (`item`, `change` = `gained`/`lost`/`gave`/`used`,
  `who`, `note`) fold in chronicle order into `index["holdings"]`; `holdings_view()`
  lists what is held (newest first) and the few things that recently left, with who
  and how. The read carries it as `holding` on full AND delta reads, because a gift
  from twenty turns ago is exactly what a conversation that restarted has lost
  (a boy gave the player a stone; three turns later the same boy asked where it came
  from). A free-text giver stays as the words written; one that resolves to an entity
  is stored as its id and read under the entity's current name. Pinned by
  `test_continuity_memory.test_a_gift_is_held_and_names_the_giver_under_the_name_he_finally_got`
  and the three tests after it.

- **Two ids for one figure fold into one without touching the chronicle.**
  `memory.merges` (`from`, `into`) are applied by `build_index` before the same turn's
  events: the old entity is removed, its id and names become aliases of the kept one,
  earlier events and relations are read under the kept id, and a later declaration
  under the old id lands on the kept entity. `sanitize_memory` drops a merge that
  names an unknown id, the player, the same entity twice, or two kinds, and resolves
  a reference to a folded id instead of dropping it. Pinned by
  `test_a_merged_figure_is_one_entity_and_keeps_the_old_name_as_an_alias`,
  `test_a_later_declaration_under_the_old_id_lands_on_the_merged_entity` and
  `test_sanitize_refuses_merges_that_would_invent_or_lose_an_identity`.

- **Standing facts, open threads and the chapter aim ride on every read.**
  `memory.commitments` (`key`, `text`, `kind`, `who`, `status` open/closed) are open
  until a later declaration closes them; `commitments_view()` returns the open ones
  and the three most recently closed as `standing`. `threads_view()` returns unresolved
  threads, longest untouched first, each with the title of the last event that touched
  it (`openThreads`). `memory.aim` is one line; the newest wins (`chapterAim`). Pinned
  by `test_a_commitment_stays_open_until_it_is_closed`,
  `test_open_threads_name_what_they_are_about_and_list_the_quietest_first` and
  `test_the_latest_aim_wins`.

- **Recall hears the player's own words.** An old event scores as an
  `action-mention` when the action names one of its entities, contains the event's
  title, or names a thing the player holds that the event's title or summary also
  names. Pinned by
  `test_the_players_own_words_recall_an_event_by_its_title_and_a_held_thing`.

