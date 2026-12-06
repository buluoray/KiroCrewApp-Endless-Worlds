# Narrator, content, and settings (`narrator.py`, `content.py`, `settings.py`)

The narrator is a packaged agent driven in an app-owned chat slot, one slot per
life. Three concerns meet here: how the agent is sealed and wired so it can reach
this app's tools and nothing else (`narrator.py` + `agents/narrator.json`); how
every line the narrator is spoken to is looked up by the *world's* language rather
than a user setting (`content.py`); and how the player's model and reasoning-effort
choice is stored and applied to the slot at dispatch (`settings.py`). None of the
three trusts the narrator: not with the player's memory, not with a language the
world did not declare, and not with an effort string that becomes a subprocess
argument.

## Layout

| Path | What it is |
|---|---|
| `agents/narrator.json` | the packaged agent: `name` `endless-narrator`, `model` `auto`, `tools` == `allowedTools` == the eight per-tool refs it uses under `@endless-worlds:endless-mcp/…` (its own tools only), and no `mcpServers` of its own |
| `backend/narrator.py` | slot lifecycle + the seal: `ensure_narrator_slot_ex()` (ownership and memory-mode guards), `_installation_generation()`, `narrator_slot_key(runId, n)`, `start_new_conversation()`, `retire_stale_conversations()` / `retire_all_conversations()`, `_apply_choice()`, and the constants `NARRATOR_AGENT`, `OWN_SERVER_REF`, `MEMORY_MODE` |
| `backend/content.py` | `Content(language)` — one language's text with English behind it: `resolve()`, `__call__()`, `_table()` |
| `content/{en,zh}.json` | the text tables themselves (prompt lines, shape descriptions, separators) |
| `backend/settings.py` | `read_settings()` / `write_settings()` over `<data>/settings.json`, and `REASONING_EFFORTS` |

## Load-bearing contracts

- **Restraint readings include declared memory events.** On a full runtime read,
  `_read_runtime` obtains the density and its localized note from `halo.event_density`
  and `compose_restraint`. The per-turn measurement uses the larger of the legacy
  event count and described structured memory-event count, avoiding double-counting
  overlapping declarations. A missing legacy declaration therefore does not tell
  the narrator that an eventful stretch was quiet. The note distinguishes recorded
  events from a claim about everything that happened. This remains an observation:
  the backend does not invent, remove, or rewrite story events. Delta-read delivery,
  the pull-only turn prompt, and final quoted player intent are unchanged.
  Pinned by `test_story_density.test_memory_only_events_do_not_report_a_quiet_life`,
  `test_memory_event_density_reaches_the_existing_busy_reading`,
  `test_parallel_event_declarations_use_a_lower_bound_not_a_sum`,
  `test_full_runtime_read_delivers_memory_density_without_rewriting_history`, and
  `test_readings_leave_story_and_declarations_untouched`.

- **Every runtime read names the life's voice and its rule.** The player picks the
  voice at birth (see [character-creation](character-creation.md)); `_read_runtime`
  returns `voice` (from `opening.voice_of`, so a life born before the pick reads
  the stable default) and `voiceRule`, the `voice.<voice>` line of the world's
  content table, on full AND delta reads. Live lives drifted between "you", "I"
  and "he" within three turns, and a delta read is exactly the read a long
  conversation makes, so the voice cannot ride only on full reads. The narrator
  cannot change it: `voice` is a reserved state key. Pinned by
  `test_story_memory.test_every_read_carries_the_voice_and_its_own_rule`.

- **A full read re-anchors with four whole months and a year of short rows.** The
  narrator re-reads the newest four months as it wrote them and the older eight
  as app-built `short: true` rows, so a full read stays under the harness's
  30,000-character tool-result limit instead of spilling to a file the narrator
  only sees a preview of. The whole read is counted, not only its months, and
  what it had to cut to fit is named in `recentTrimmed`, never cut silently; the
  state, the brief and the shape are never cut (order in [turn-loop](turn-loop.md)). The short rows
  are built from what was committed, in the life's own language; they add no
  words of the app's own except the `recentTrimmed.note`, which is English like
  the read's other notes. A re-read month's `choices` keep only what was offered
  (`label`, and `fateful`): a past button's id, art, `effect` and `tint` are the
  page's, and the player's pick is the month's `action` (`_PAST_CHOICE_FIELDS`;
  pinned by `test_context_dedupe.test_a_re_read_month_keeps_only_what_each_choice_offered`).
  The whole read goes out lean and compact, as [surface](surface.md) describes.
  Contract and tests in [turn-loop](turn-loop.md).

- **One slot per conversation, many conversations per life.** Planned rotations
  (chapter, budget, idle) are off by default and enabled with
  `ENDLESS_PLANNED_ROTATION` ([turn-loop](turn-loop.md)); when on, a life's
  conversation is replaced after a pause past `IDLE_ROTATION_SECS` (5 min), every
  `ROTATION_MAX_TURNS` (8) turns, on a chapter boundary (not the one the opening
  itself opens), on an install change, on
  the reset control and on a dismissed tab. Each replacement moves the life to a
  new conversation number and so a new slot key (`endless-run-<runId>-c<n>`; the
  bare `endless-run-<runId>` is conversation 0), because core finds an old
  conversation again by its key: resume pointer, transcript, history replay. The
  old conversation is removed through the App Kit's public API with this app's own
  token (`DELETE /api/chat/slots/{slot}`, then `DELETE /api/sessions/{key}`; the
  gateway does the ownership check), plus one private step with no public route:
  forgetting a still-mapped resume pointer and unlinking kiro-cli's session files
  in both layouts, the classic `sessions/cli/<sid>.json(l)` and KAS's
  `sessions/<hash>/<sid>/`, for that one id only (`_forget_provider_session`,
  `_unlink_kas_session`). A conversation whose turn is still finishing is retired
  after that turn ends, never under it (`_retire_when_idle`). The fresh
  conversation's prompt is the same few lines as any turn's; its first read is
  full, carries the `brief` and `shape`, and carries `commitWith` (`read.patch`,
  naming the read's fingerprint), so it commits a `statePatch` rather than
  re-declaring the state. `read.patch` exists in every content table in the
  life's own language. Contract and tests in [turn-loop](turn-loop.md).

- **A `people` field's shape is spelled out.** `declaration_shape` adds one
  `shape.people` line per `people` field, with the exact list it takes from
  `view.people_example` (`name`, `note`, then the world's declared columns). The
  shape used to say only "holds figures (Key Figures)", and a narrator wrote the
  whole cast as one string. `shape.people` exists in every content table. Pinned
  by `test_people_shape.test_the_shape_says_a_people_field_is_a_list_and_shows_it`;
  the commit side is in [data-model](data-model.md).

- **A host refusal of a stringified call is retried as the same call.** The
  narrator reaches this app's tools through the host's deferred `tool_call`,
  which refuses `arguments` sent as a JSON string ("arguments: expected object,
  received string") before the call reaches this app, and does not coerce it.
  That is the host's; the app's part is the narrator prompt's closing paragraph
  (resend the identical call with `arguments` as an object, never probe with a
  made-up run id or a cut-down payload) and the `retry` line on every schema
  refusal ([surface](surface.md)). Measured on a pod: 12 of 125 commits were
  refused this way, 5 of the 17 over 13 KB of arguments, and one page spent 6.37
  credits on 5 refusals and 7 probes under the run id "x".

- **The agent can reach this app's own tools and nothing else.** `narrator.json`
  declares no filesystem, shell, network, or other MCP server — only its own tools.
  This is the R26 control: the narrator must not read or write the player's memory,
  and while `memory_mode="temporary"` blocks memory context injection and the
  consolidator, a direct memory *tool* call is a third path only the `tools`
  allowlist closes (the temporary-mode prompt prefix telling the model not to call
  memory tools is advice a model can ignore). Pinned by
  `test_the_narrator_can_reach_nothing_but_this_apps_own_tools`.

- **Tools are scoped per tool, not per server, so each agent carries only its own
  tool schemas.** The refs are `@endless-worlds:endless-mcp/<tool>`, not the bare
  server: the narrator lists its runtime/turn/scene tools,
  `endless_paint_backdrop`, `endless_clear_backdrop`, and the exceptional
  `endless_commit_fallback_backdrop`; the illustrator lists only
  `endless_commit_backdrop`, and the worldsmith lists only
  `endless_read_draft`/`endless_submit_world_draft`/`endless_export_world`.
  The fallback capability does not turn direct drawing into a normal narrator path:
  its prompt forbids ordinary use, and its MCP handler refuses every call unless two
  illustrator attempts opened a persisted gate for that exact run and turn. This
  keeps SVG out of normal narrator turns while allowing invisible recovery instead
  of exposing an agent failure to the player. Advertising the whole server put every
  tool's description in every agent's every-turn context, so the narrator paid for
  the worldsmith's and illustrator's tools it never calls. The SERVER half of the
  ref must still be the namespaced key
  `endless-worlds:endless-mcp` (`OWN_SERVER_REF`), never the bare `@endless-mcp`:
  registration writes every app server under `f"{app_name}:{server_name}"` and merges
  those entries, unrenamed, into the materialized agent's `mcpServers`; kiro-cli
  resolves `@x` against those keys, so the bare form matches nothing and is dropped
  silently at mount time — no error, no log, just an agent with no tools.
  `allowedTools` mirrors `tools` so no granted call prompts an unattended slot into a
  rejection. Pinned by
  `test_the_tool_ref_uses_the_namespaced_key_registration_actually_writes` and
  `test_the_narrator_can_reach_nothing_but_this_apps_own_tools`; the agent declares no
  `mcpServers` of its own, since a hand-written entry would shadow the
  framework-injected one (`test_the_agent_declares_no_mcp_servers_of_its_own`).

- **`allowedTools` equals `tools` because the slot is unattended.** An app-owned
  narrator slot has no human at the approval prompt, so a server that is granted
  but not auto-approved would have every call resolve to *rejected*. The app never
  grants itself trust at runtime — no `_trust`, no `_trusted_patterns`; approval-free
  play comes only from the packaged agent's declared allowlist, which the
  governance ceiling can still veto. Pinned by
  `test_auto_approve_is_declared_because_an_unattended_prompt_means_rejected` and
  `test_this_app_never_grants_itself_tool_approval`; the packaged server must also
  be launchable as an external app
  (`test_the_apps_own_server_is_launchable_as_an_external_app`) and carry no
  unresolved placeholder token, which would make the agent silently fail to
  register (`test_no_unresolvable_placeholder_token_in_the_agent_file`).

- **A slot is used only if it is owned by this app and sealed from memory.**
  `ensure_narrator_slot_ex()` creates the slot scoped to this app and refuses one
  another app owns rather than adopting it; `MEMORY_MODE` is `temporary` and
  nothing else, and a slot whose mode is anything else — including `incognito`,
  which still *reads* memory — is refused, never narrated into and never fallen
  back from. Pinned by `test_an_unsealed_slot_is_refused_rather_than_narrated_into`,
  `test_there_is_no_fallback_to_an_unsealed_slot`, and
  `test_only_temporary_blocks_memory_reads`; a malformed run id never becomes a slot
  key or a filename (`test_a_malformed_run_id_never_becomes_a_slot_key`).

- **An updated or reinstalled app starts the next turn in a new narrator slot,
  without deleting the life.** `_installation_generation()` hashes the installed
  app's runtime files and their filesystem identity. `RunStore` records which
  generation owns each life's conversation; a missing legacy marker or a mismatch
  makes `advance_turn()` move a used conversation to a new number, remove the old
  one, and create the new key's slot before composing the prompt. Content
  detects an update even when timestamps are preserved, while inode/ctime identity
  detects a same-content reinstall. An unchanged install keeps its slot. The
  replacement is fresh, so its first read is full and carries the world's
  rulebook again, and the turn loop treats any old pending writer as gone. Generation is separate bookkeeping, not world
  state: state, rollback, chronicle, worlds, and shelf rows are untouched. Pinned by
  `test_install_generation_changes_on_update_and_same_content_reinstall`,
  `test_retiring_an_old_conversation_never_touches_a_foreign_slot`, and
  `test_app_update_replaces_the_slot_but_keeps_the_saved_life`.

- **The model is `auto`; the concrete choice is applied per slot at dispatch.**
  `narrator.json` carries `model: auto` and no reasoning field — the player's
  choice is a per-slot setting, not baked into the agent. `_apply_choice()` sets
  the model and reasoning effort on the slot, treating empty string as "leave the
  agent's own default" so an unset preference never forces a concrete id, and it is
  re-applied to an *existing* slot too, so a change made on the home page takes
  effect on the very next turn of a life already in progress. The narrator's prompt
  leaks no implementation vocabulary to the player — words like "panels" or
  "schemas" appear only inside the sentence prohibiting them
  (`test_the_narrators_prompt_leaks_no_implementation_vocabulary_to_the_player`).

- **The world selects the language, not the caller.** `Content(language)` takes its
  language from the world pack's `language` value: a world whose header says
  `language: zh` is a Chinese world with a Chinese rulebook, and narrating it in
  English would mismatch its own source material. `resolve()` maps an unknown
  language to the `en` fallback — the table guaranteed complete — rather than
  refusing the world. Pinned by
  `test_the_opening_prompt_takes_its_language_from_the_world_not_the_caller` and
  `test_an_unknown_language_falls_back_instead_of_failing`.

- **`key` is positional-only, and a missing key returns the key.** `Content.__call__`
  takes `key` positionally so a placeholder literally named `key`
  (`text("turn.state.group", key=...)`) cannot collide with the parameter — the
  placeholder names come from the tables and cannot be constrained. A missing key
  returns the key string itself, and an unknown `{placeholder}` is left as-is,
  because a visibly broken prompt is safer than a silent gap that reads as a
  complete prompt which simply never asked for anything. Pinned by
  `test_a_missing_key_returns_the_key`.

- **No prompt module carries user-facing language in a string literal — punctuation
  included.** An AST scan of the prompt-building modules rejects CJK in string
  literals, and the scanned set covers punctuation (fullwidth forms such as the
  ideographic comma, full stop, and corner-bracket quotes), not
  only ideographs, because a hardcoded ideographic comma once joined an English world's field
  list with a Chinese comma no ideograph-only scan would catch. Separators are
  themselves content. Pinned by
  `test_no_prompt_module_carries_language_in_a_string_literal`,
  `test_the_scan_would_catch_a_bare_separator`, and
  `test_the_separators_are_content_too`. The tables carry identical keys and
  matching placeholder slots, every key the prompt modules ask for exists, and all
  three prompt builders actually consult the table — pinned by
  `test_both_tables_carry_the_same_keys`,
  `test_a_placeholder_missing_from_one_table_is_a_failure`,
  `test_every_key_the_prompt_modules_ask_for_exists`, and
  `test_the_three_prompt_builders_all_read_the_table`.

- **Route call-site keyword arguments are checked against the callee's signature.**
  No test executes a route handler, so a keyword argument added at a call site — a
  `language=` passed to a `compose_opening_prompt()` that has no such parameter —
  would pass every unit test and ship as a live `TypeError`. An AST guard inspects
  the call sites in `routes.py` against the real callee signatures instead. Pinned
  by `test_every_keyword_at_a_route_call_site_exists_in_the_callee`.

- **An unknown reasoning effort is coerced before it can become a subprocess
  argument.** `write_settings()` validates `reasoningEffort` against
  `REASONING_EFFORTS` and stores an unknown value as `""` (the default) rather than
  passing it onward, because it becomes an argument to the model subprocess
  downstream; `model` is an explicit pick from the advertised list and stored
  verbatim. A damaged or non-object settings file reads as the default rather than
  raising — a preference is never worth failing a page over — and the write is
  atomic (tmp + rename). Pinned by `test_an_unknown_effort_is_coerced_to_default`,
  `test_a_damaged_file_reads_as_default`, `test_round_trip`, and
  `test_defaults_when_nothing_saved`.
