#!/usr/bin/env python3
"""无限世界's own MCP server — the narrator's entire tool surface.

Spawned by kiro-cli as a stdio server, declared in ``app.json``'s ``mcpServers``.
**stdout is the JSON-RPC channel**: anything printed there corrupts the stream
kiro-cli is parsing, so every diagnostic goes to stderr.

Two boundaries are structural here rather than checked at runtime:

* **Only ``endless_advance_turn`` can write run state.** The scene and read tools
  are not given a writer at all — they receive a read-only view or a ledger that
  can reach nothing but ``scenes.json``. A capability the code does not hold
  cannot be misused by a narrator that has been talked into trying, and the turn
  loop's idempotence and rewind both assume state changes only at a turn
  boundary.
* **Nothing here can prompt the player.** These tools return data to the
  narrator; the only thing the player ever sees is what the app's own UI renders
  from committed state.

Self-locating on purpose: the data directory is derived from this file's own
path, not from an environment variable. ``env`` in a manifest ``mcpServers``
entry is passed through verbatim (only ``PATH`` is normalised), so an env-based
data dir would be one more absolute path to keep in sync.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import time
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

#: ``<install>/backend/mcp_server.py`` → ``<install>``
_APP_ROOT = _HERE.parent
_DATA = _APP_ROOT / "data"

SERVER_NAME = "endless-mcp"
SERVER_VERSION = "1"

#: Must equal app.json's ``name`` — AppStorage keys its audit trail by it.
APP_NAME = "endless-worlds"


def _die(message: str) -> None:
    """Fail loudly on stderr. An unimportable dependency must not become a
    half-working server: kiro-cli drops an unresolvable tool silently, so a
    server that limps along with a hand-rolled protocol would be the one
    failure mode with no signal anywhere."""
    print(f"[{SERVER_NAME}] {message}", file=sys.stderr)
    sys.exit(1)


def _warn(message: str) -> None:
    """Report a degradation the operator has to fix, without failing the tool.

    stderr, not stdout: stdout is the protocol channel kiro-cli is parsing.
    """
    print(f"[{SERVER_NAME}] {message}", file=sys.stderr)


try:  # the gateway's own stdio loop — see the module docstring in mcp_shared
    from kiro_crew.mcp_shared import run_mcp_stdio_loop
except Exception as exc:  # noqa: BLE001
    run_mcp_stdio_loop = None  # type: ignore[assignment]
    _IMPORT_ERROR = f"cannot import kiro_crew.mcp_shared: {exc}"
else:
    _IMPORT_ERROR = ""

try:
    from kiro_crew.apps.app_storage import AppStorage
except Exception as exc:  # noqa: BLE001
    AppStorage = None  # type: ignore[assignment]
    if not _IMPORT_ERROR:
        _IMPORT_ERROR = f"cannot import kiro_crew.apps.app_storage: {exc}"

import continuity  # noqa: E402
import limits  # noqa: E402
import memory_graph  # noqa: E402
from backdrop import (  # noqa: E402
    BackdropDraftStore,
    BackdropError,
    BackdropStore,
    compile_backdrop,
    strip_motion,
)
from backdrop_timing import BackdropTimeline  # noqa: E402
from chapters import (  # noqa: E402
    ChapterError,
    brief,
    contents,
    opened_since,
    read_chapter,
)
from compile import CLEANING_CONTRACT, COMPILER_BRIEF, accept_compiled_header, preview  # noqa: E402
from content import Content  # noqa: E402
from drafts import DraftError, DraftStore  # noqa: E402
from halo import (  # noqa: E402
    attribution,
    compose_restraint,
    event_density,
    gate_digest,
    growth_quiet,
)
from opening import voice_of  # noqa: E402
from perf import TurnPerf  # noqa: E402
from phototrace import (  # noqa: E402
    TRACE_CANDIDATE_COUNT,
    CandidateStore,
    MissCache,
    TracerUnavailable,
    TraceStore,
    build_underlay_fragment_bounded,
    compose_with_underlay,
    fetch_photo,
    procedural_base_fragment,
    search_candidates,
)
from scenes import (  # noqa: E402
    SceneLedger,
    SceneLedgerError,
    slugify_scene_id,
)
from settings import SPARSE_GAP_TURNS, preferred_style, read_settings  # noqa: E402
from store import (  # noqa: E402
    CorruptRunState,
    RunStore,
    StoreError,
    brief_lane,
    rewrite_brief_style,
)
from svgpatch import MAX_OPS as _PATCH_MAX_OPS  # noqa: E402
from svgpatch import OPS as _PATCH_OPS  # noqa: E402
from svgpatch import annotate, apply_ops, outline, patch_bytes, strip_eids  # noqa: E402
from systems import apply_systems, gain_fields  # noqa: E402
from turn import _in_flight as turn_in_flight  # noqa: E402
from turn import declaration_shape  # noqa: E402
from view import (  # noqa: E402
    PERSON_NAME_MAX,
    always_panels_empty,
    people_example,
    resolve_ending,
    shape_panels,
    split_people,
)
from widget import scene_warnings  # noqa: E402
from world import WorldError, read_world, serialize_world, summarize  # noqa: E402

# ── errors ───────────────────────────────────────────────────────────────


class ToolInputError(ValueError):
    """A call whose shape is wrong. Carries the FIELD so the narrator can fix
    the one thing that was wrong instead of guessing at the whole call."""

    def __init__(self, field: str, expected: str) -> None:
        super().__init__(f"{field}: {expected}")
        self.field = field
        self.expected = expected


# ── the declared surface ────────────────────────────────────────────────

#: The id of the life every call addresses. Published as the pattern the store
#: ACTUALLY enforces (``store._RUN_ID_RE``), because a narrator reads this schema as
#: the shape it must produce: the previous value was the sentinel string "run-id",
#: which as a regex reads "must contain run-id" — and a narrator duly sent
#: "run-id-<32 hex>", which the store then refused as malformed. A schema that
#: describes a shape the store rejects is an instruction to fail.
_RUN_ID = {
    "type": "string",
    "pattern": "^[0-9a-f]{32}$",
    "maxLength": 32,
    # Repeated in every tool's schema, so it is held to one line: the pattern
    # above already states the shape, this only says where the value comes from.
    "description": "The run id exactly as your message gives it, copied verbatim.",
}

_TOOLS: list[dict[str, Any]] = [
    {
        "name": "endless_advance_turn",
        # Tool descriptions sit in the prefix of EVERY model call, so each says only
        # what the narrator needs to call the tool right; how to write a turn lives
        # in the narrator's own prompt. `test_narrator_tool_specs_fit_their_budget`
        # pins the total.
        "description": (
            "Commit one turn: the prose, the state that follows, and the choices. "
            "THE ONLY call that changes a life; re-sending a committed (runId, turn) "
            "changes nothing. A living turn MUST include `choices`; only a terminal "
            "turn (`ending: true`, or state that fires a world ending) omits them. "
            "Send `statePatch` + `basedOn` while you hold this turn's fingerprint, "
            "else the full `state`. The optional `memory` block is how this world "
            "REMEMBERS: the people/places/things this turn introduced, the events, "
            "and relation changes. When a new event answers an old one, name the old "
            "event's id in `echoes` — only that makes the memory of it real. Open a "
            'NEW thread under an event\'s `threads` with effect "opened"; '
            "`advanced`/`resolved` need one opened before. Memory is repaired, not "
            "refused: only a reference to something never declared is dropped and "
            "warned. Facts are never extracted from your prose."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["runId", "turn", "prose"],
            "additionalProperties": False,
            "properties": {
                "runId": _RUN_ID,
                "turn": {"type": "integer", "minimum": 1},
                "prose": {"type": "string", "maxLength": 20000},
                "state": {
                    "type": "object",
                    "description": (
                        "The whole state, keyed by the field ids the read's `shape` "
                        "gives. A field left out reads to the player as a fact that "
                        "vanished. `digest` and `relations` merge forward: send only "
                        "what changed (null retires an entry)."
                    ),
                },
                "statePatch": {
                    "type": "object",
                    "description": (
                        "Only what changed, merged onto the state `basedOn` names: a "
                        "leaf you send replaces that leaf, a null retires it, the rest "
                        "stays as you read it. A stale `basedOn` is refused: re-read, "
                        "then resend."
                    ),
                },
                "basedOn": {
                    "type": "string",
                    "maxLength": 64,
                    "description": "The `fingerprint` from this turn's endless_read_runtime.",
                },
                # Terminal marker. A living turn MUST include `choices`; only a
                # terminal turn may omit them, and it says so with `ending: true`
                # (or by declaring state that fires a declared world ending).
                "ending": {"type": "boolean"},
                "memory": {
                    "type": "object",
                    # Unknown top-level memory keys are tolerated: sanitize_memory
                    # rebuilds a clean block from entities/events/relations only, so
                    # anything else is silently dropped rather than refusing the turn.
                    "additionalProperties": True,
                    "properties": {
                        "entities": {
                            "type": "array",
                            "maxItems": 12,
                            "items": {
                                "type": "object",
                                # No `required`: memory is enrichment and must never
                                # block a turn at the schema layer. sanitize_memory is
                                # the content gate — it drops a malformed sub-item and
                                # commits the rest. The schema still bounds types and
                                # rejects unknown fields for a clean message.
                                "additionalProperties": False,
                                "properties": {
                                    "id": {"type": "string", "maxLength": 64},
                                    # Relaxed from an enum to a bounded string:
                                    # sanitize_memory reads the kind against KINDS
                                    # and COERCES an unknown one (to the entity's
                                    # established kind, else the generic "object"),
                                    # so a mangled value never refuses the turn nor
                                    # costs the entity. The
                                    # `additionalProperties: False` here is KEPT on
                                    # purpose — it is the security guard that stops a
                                    # narrator declaring the app-only `inheritsFrom`
                                    # provenance (see legacy.py), which sanitize does
                                    # not strip.
                                    "kind": {"type": "string", "maxLength": 64},
                                    "name": {"type": "string", "maxLength": 120},
                                    "aliases": {
                                        "type": "array",
                                        "maxItems": 6,
                                        "items": {"type": "string", "maxLength": 120},
                                    },
                                    "summary": {"type": "string", "maxLength": 300},
                                },
                            },
                        },
                        "events": {
                            "type": "array",
                            "maxItems": 6,
                            "items": {
                                "type": "object",
                                # No `required` — see the entities note above. Unknown
                                # fields are tolerated (not refused): sanitize_memory
                                # is the sole gate, and there is no security-critical
                                # reserved field on an event the way `inheritsFrom` is
                                # on an entity.
                                "additionalProperties": True,
                                "properties": {
                                    "key": {"type": "string", "maxLength": 64},
                                    "title": {"type": "string", "maxLength": 120},
                                    "summary": {"type": "string", "maxLength": 300},
                                    "importance": {"type": "string", "maxLength": 64},
                                    "participants": {
                                        "type": "array",
                                        "maxItems": 8,
                                        "items": {"type": "string", "maxLength": 64},
                                    },
                                    "place": {"type": "string", "maxLength": 64},
                                    "threads": {
                                        "type": "array",
                                        "maxItems": 4,
                                        "items": {
                                            "type": "object",
                                            "additionalProperties": True,
                                            "properties": {
                                                "id": {"type": "string", "maxLength": 64},
                                                "effect": {
                                                    "type": "string",
                                                    "maxLength": 64,
                                                },
                                            },
                                        },
                                    },
                                    "echoes": {
                                        "type": "array",
                                        "maxItems": 4,
                                        "items": {"type": "string", "maxLength": 96},
                                    },
                                    "corrects": {"type": "string", "maxLength": 96},
                                    "disclosure": {"type": "string", "maxLength": 64},
                                },
                            },
                        },
                        # Their use is taught by `shape.memory` on the full read, not
                        # here: this spec rides in every turn's context.
                        "holdings": {
                            "type": "array",
                            "maxItems": 8,
                            "items": {
                                "type": "object",
                                "additionalProperties": True,
                                "properties": {
                                    "item": {"type": "string"},
                                    "change": {"type": "string"},
                                    "who": {"type": "string"},
                                    "note": {"type": "string"},
                                },
                            },
                        },
                        "merges": {
                            "type": "array",
                            "maxItems": 4,
                            "items": {
                                "type": "object",
                                "additionalProperties": True,
                                "properties": {
                                    "from": {"type": "string"},
                                    "into": {"type": "string"},
                                },
                            },
                        },
                        "relations": {
                            "type": "array",
                            "maxItems": 12,
                            "items": {
                                "type": "object",
                                # No `required` — see the entities note above.
                                "additionalProperties": True,
                                "properties": {
                                    "from": {"type": "string", "maxLength": 64},
                                    "type": {"type": "string", "maxLength": 64},
                                    "to": {"type": "string", "maxLength": 64},
                                    "change": {"type": "string", "maxLength": 64},
                                    "value": {"type": "string", "maxLength": 64},
                                    "reasonEvent": {"type": "string", "maxLength": 96},
                                },
                            },
                        },
                    },
                },
                # Enrichment (the anti-halo notable-events log): relaxed to a
                # bare array so a mangled entry never refuses the turn. Coerced to
                # at most 12 strings of 200 chars each at commit.
                #
                # The three salvaged arrays below carry their shape as a
                # `description` rather than an enforced `items` schema, and that is
                # the point: `items` would make a shape MISTAKE refuse the whole
                # turn, which is exactly what the salvage exists to prevent (a bare
                # string choice and a `text` caption are both understood). A
                # description tells the narrator the shape without arming a refusal.
                "events": {
                    "type": "array",
                    "description": (
                        "Up to 12 short lines, one per notable thing this turn: what "
                        "a later turn needs to know happened."
                    ),
                },
                # Enrichment (per-turn gains the systems engine reads): relaxed to
                # a bare array; `_clean_gains` drops any entry with no string
                # `field`, strips unknown keys, and caps the list at 12, warning on
                # each drop instead of refusing the turn.
                "gains": {
                    "type": "array",
                    "description": (
                        "Up to 12 {`field` (required: the state field that grew), "
                        "`amount`, `source` (where it came from)}."
                    ),
                },
                # Player-facing, but SALVAGED rather than schema-refused:
                # `_clean_choices` is the gate. It drops entries with no usable
                # `label`, synthesizes a missing id, strips unknown keys, caps the
                # list at 8, and drops invalid/over-size `art`. The
                # choices-required gate still fires on the CLEANED result, so a
                # living turn left with no usable choice is still refused.
                "choices": {
                    "type": "array",
                    "description": (
                        "Up to 8 buttons: {`label` (REQUIRED, the text the player "
                        "reads; a bare string or `text` is read as it), `id`?, "
                        "`fateful`?, `art`? (small SVG), `effect`? (shimmer|aura|"
                        "embers|ripple), `tint`? (#rrggbb)}. A living turn left with "
                        "no usable label is refused."
                    ),
                },
            },
        },
    },
    {
        "name": "endless_read_runtime",
        "description": (
            "Call this FIRST every turn: the world's rulebook (`brief`), the `shape` "
            "of the state to declare, the state, and the recent months. Read-only. "
            "Pass last turn's `fingerprint` as `since` to get only what changed, the "
            "rest named in `unchanged`. On a `since` read the months you wrote are "
            "not re-sent, whole blocks this conversation already holds unchanged are "
            "named in `held`, and a `lore` or `memoryCandidates` entry already given "
            "comes back `held: true` without its body: it still bears on this month, "
            "so use the copy you were given. Lose your baseline and everything "
            "arrives whole. Empty fields are left out: a missing list is empty, a "
            "missing text blank, a missing flag false."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["runId"],
            "additionalProperties": False,
            "properties": {
                "runId": _RUN_ID,
                "recentTurns": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 50,
                    "description": (
                        "Months to re-read on a full read (none on a `since` read). "
                        "The newest four come whole, older ones as `short` rows with "
                        "their `eventIds`; a read cut to fit says so in "
                        "`recentTrimmed`."
                    ),
                },
                "includeProse": {"type": "boolean"},
                "chapters": {
                    "type": "array",
                    "maxItems": 8,
                    "items": {"type": "string", "maxLength": 64},
                    "description": (
                        "Chapter ids from `chapters` to read now; one not open yet is "
                        "refused with its condition."
                    ),
                },
                "since": {
                    "type": "string",
                    "maxLength": 64,
                    "description": (
                        "A `fingerprint` from an earlier call. Only what the app "
                        "changed comes back in `changed`; panels you changed yourself "
                        "are named in `yours`. Leave it out once you no longer hold "
                        "the state it named."
                    ),
                },
                "memoryEvents": {
                    "type": "array",
                    "maxItems": 6,
                    "items": {"type": "string", "maxLength": 96},
                    "description": (
                        "Event ids (from `memoryCandidates` or a month's memory) to "
                        "read in full, with the entities they involve."
                    ),
                },
            },
        },
    },
    {
        "name": "endless_mount_scene",
        "description": (
            "Put a purpose-built scene in front of the player: a map, a relationship "
            "web, a tree, a ledger, a choice laid out as more than a list. `spec` is "
            "{title?, elements:[...]}; element kinds: heading, text, note, stat, bar, "
            "keyvalue, list, table, choice, divider, grid, links, tree. Map: `grid` "
            "{columns, cells:[{label, note?, mark?}]}, where `mark` is one short badge "
            "symbol that tells cells apart, or `true` to tint the cell. Web: `links` "
            "{nodes:[{id, label}], edges:[{from, to, label?}]}. Hierarchy: `tree` "
            "{nodes:[{id, label, parent?, note?}]}. Give the STRUCTURE, NEVER "
            "coordinates or markup; the app draws it. Optional `region` (status, "
            "world, pack, tasks, or your own word) groups it under a phone tab named "
            "by `label`."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["runId", "sceneId", "spec"],
            "additionalProperties": False,
            "properties": {
                "runId": _RUN_ID,
                "sceneId": {"type": "string", "maxLength": 64},
                "spec": {"type": "object"},
                "asks": {"type": "boolean"},
                "region": {"type": "string", "maxLength": 24},
                "label": {"type": "string", "maxLength": 24},
            },
        },
    },
    {
        "name": "endless_update_scene",
        "description": "Change what a mounted scene shows, without remounting it.",
        "inputSchema": {
            "type": "object",
            "required": ["runId", "sceneId", "spec"],
            "additionalProperties": False,
            "properties": {
                "runId": _RUN_ID,
                "sceneId": {"type": "string", "maxLength": 64},
                "spec": {"type": "object"},
            },
        },
    },
    {
        "name": "endless_await_scene",
        "description": (
            "Read what the player did in a scene that asks something. Returns "
            "immediately: answered true with their answer, or answered false if "
            "they have not acted yet. Never blocks a turn waiting on a person."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["runId", "sceneId"],
            "additionalProperties": False,
            "properties": {
                "runId": _RUN_ID,
                "sceneId": {"type": "string", "maxLength": 64},
            },
        },
    },
    {
        "name": "endless_dismiss_scene",
        "description": "Take a scene away when it has served its purpose.",
        "inputSchema": {
            "type": "object",
            "required": ["runId", "sceneId"],
            "additionalProperties": False,
            "properties": {
                "runId": _RUN_ID,
                "sceneId": {"type": "string", "maxLength": 64},
            },
        },
    },
    {
        "name": "endless_paint_backdrop",
        # How to write the brief (LANE, THESIS, REFERENCE, STYLE, PALETTE) lives in
        # the narrator's prompt; repeating it here cost every model call.
        "description": (
            "Ask for background art behind this page; you do NOT draw it. A separate "
            "illustrator paints it from your short `brief` (art direction in words, "
            "never SVG) while you move on: call this BEFORE endless_advance_turn and "
            "never wait for it. A new backdrop replaces the old; omit the call while "
            "the current one still fits."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["runId", "brief"],
            "additionalProperties": False,
            "properties": {
                "runId": _RUN_ID,
                "brief": {"type": "string", "maxLength": 2000},
            },
        },
    },
    {
        "name": "endless_trace_reference",
        "description": (
            "SCENE lane only: search attribution-free (CC0/public-domain) reference "
            "images and trace the top few into palette-disciplined desktop+mobile "
            "underlay candidates, stored server-side. `source` picks the lane: "
            "'photo' (default) searches Openverse — a CC aggregator spanning "
            "Wikimedia Commons, Flickr and museums, far larger than Commons alone — "
            "then Commons; 'art' searches the Met (public-domain artworks) then the "
            "Smithsonian. `query` is the page's SUBJECT and nothing else: two or "
            "three of the commonest English nouns for the thing a photographer "
            "could have stood in front of — 'thatched cottage', 'stone bridge', "
            "'walled town'. NOT the era, region, weather, time of day or mood. Both "
            "archives match every word, so each extra word removes results: "
            "measured live, 'thatched roofs' returns a full set of candidates while "
            "the same subject inside an 18-word brief returns NONE. Put the era and "
            "the atmosphere in the brief's own context, which is never searched; "
            "optional desktop/mobile "
            "focal X/Y move each crop from 0 (left/top) to 1 (right/bottom). Returns "
            "a `candidates` list, each with its own preview PNG paths (fragments "
            "never enter your context) — READ every candidate's previews, then call "
            "endless_select_reference with the best `index`. When a multi-word query "
            "finds nothing the tool does NOT settle immediately: it returns "
            "`underlay: none` and asks you to call it ONCE more with a single "
            "most-relevant noun (the free-license slice is narrow, so a compound "
            "subject misses while its head noun hits). Only after that retry, a "
            "single-word miss, or a transient error does it return a procedural "
            "tonal base (`underlay: base`) that is already active, with nothing to "
            "select. Pass the `briefId` from your task; a call for a brief that was "
            "replaced, a page that was abandoned or a life that was deleted is refused."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["runId", "turn"],
            "additionalProperties": False,
            "properties": {
                "runId": _RUN_ID,
                "turn": {"type": "integer", "minimum": 0},
                "briefId": {"type": "string", "maxLength": 64},
                "query": {"type": "string", "maxLength": 200},
                "source": {"type": "string", "enum": ["photo", "art"]},
                "opacity": {"type": "number", "minimum": 0.2, "maximum": 0.8},
                "desktopFocalX": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                "desktopFocalY": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                "mobileFocalX": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                "mobileFocalY": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                "ramp": {
                    "type": "array",
                    "minItems": 3,
                    "maxItems": 8,
                    "items": {"type": "string", "pattern": "^#?[0-9a-fA-F]{6}$"},
                },
            },
        },
    },
    {
        "name": "endless_select_reference",
        "description": (
            "SCENE lane only: after reading the candidate previews from "
            "endless_trace_reference, choose the one whose real structure and light "
            "best fit the brief by passing its `index`. The chosen reference becomes "
            "the page's active underlay; the others are discarded. When NONE of them "
            "shows this page's place (a different setting, era, time of day, or kind "
            "of space), pass `index: -1`: every candidate is declined, a tonal base "
            "becomes the ground, and you hand-draw the scene. Only call this "
            "when endless_trace_reference returned `candidates` — a procedural "
            "`base` result is already active and needs no selection. After "
            'selecting, place exactly one `<g id="etr-underlay"/>` in each SVG.'
        ),
        "inputSchema": {
            "type": "object",
            "required": ["runId", "turn", "index"],
            "additionalProperties": False,
            "properties": {
                "runId": _RUN_ID,
                "turn": {"type": "integer", "minimum": 0},
                "briefId": {"type": "string", "maxLength": 64},
                "index": {"type": "integer", "minimum": -1},
            },
        },
    },
    {
        "name": "endless_submit_backdrop_draft",
        "description": (
            "Submit the ILLUSTRATOR's unpublished first draft for visual review. "
            "The server validates all supplied SVGs, renders small safe PNG thumbnails, "
            "and returns their local paths plus an opaque `draftId`. This does NOT "
            "publish art or clear the waiting page. Read every returned PNG together "
            "with the built-in `read` tool in Image mode before making at most one "
            "revision and calling endless_commit_backdrop. The answer's `outline` "
            "names each element of each SVG by a stable id (`d…` desktop, `m…` "
            "mobile, `b…` buttons); a revision patches those ids with "
            "endless_revise_backdrop_draft instead of re-sending the SVGs. Pass the "
            "`briefId` from your task exactly; a draft for a brief that was replaced "
            "is refused."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["runId", "turn", "markup", "mobile"],
            "additionalProperties": False,
            "properties": {
                "runId": _RUN_ID,
                "turn": {"type": "integer", "minimum": 0},
                "briefId": {"type": "string", "maxLength": 64},
                "markup": {"type": "string", "maxLength": 24000},
                "mobile": {"type": "string", "maxLength": 24000},
                "buttons": {"type": "string", "maxLength": 8000},
            },
        },
    },
    {
        "name": "endless_revise_backdrop_draft",
        "description": (
            "Revise a submitted backdrop draft by ELEMENT PATCHES instead of re-typing "
            "its SVGs. Pass the `draftId` you reviewed and `ops`, applied in order to "
            "the ids from that draft's `outline`: `replace` (id, markup: exactly one "
            "element, which keeps the id), `insert_after` / `insert_before` (id, "
            "markup: one or more elements), `remove` (id), `set_attrs` (id, attrs: "
            "{name: value}, a null value removes the attribute). Ids start with `d` "
            "(desktop), `m` (mobile) or `b` (buttons), so one call can patch both "
            "frames. All or nothing: an unknown id or markup the SVG safety rules "
            "refuse changes nothing. The server re-renders the previews and returns a "
            "NEW draftId and outline; the draft you patched stays committable."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["runId", "turn", "draftId", "ops"],
            "additionalProperties": False,
            "properties": {
                "runId": _RUN_ID,
                "turn": {"type": "integer", "minimum": 0},
                "briefId": {"type": "string", "maxLength": 64},
                "draftId": {"type": "string", "minLength": 24, "maxLength": 24},
                "ops": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": _PATCH_MAX_OPS,
                    "items": {
                        "type": "object",
                        "required": ["op", "id"],
                        "additionalProperties": False,
                        "properties": {
                            "op": {"type": "string", "enum": list(_PATCH_OPS)},
                            "id": {"type": "string", "maxLength": 8},
                            "markup": {"type": "string", "maxLength": 24000},
                            "attrs": {
                                "type": "object",
                                "description": "set_attrs only: attribute name -> "
                                "string value, or null to remove it",
                            },
                        },
                    },
                },
            },
        },
    },
    {
        "name": "endless_commit_backdrop",
        "description": (
            "Publish the ILLUSTRATOR's final backdrop after visual draft review. "
            "Pass ONLY `runId`, `turn` and the `draftId` of the draft you reviewed "
            "last: the server publishes that draft's own desktop, mobile and "
            "buttons SVGs, so never re-send the markup (re-typing it is a minute of "
            "waiting for bytes the server already holds). To change anything, "
            "submit it as a new draft and review it first. Publication is atomic "
            "and refused unless the draft id and page match; draft thumbnails are "
            "never public."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["runId", "turn", "draftId"],
            "additionalProperties": False,
            "properties": {
                "runId": _RUN_ID,
                "turn": {"type": "integer", "minimum": 0},
                "draftId": {"type": "string", "minLength": 24, "maxLength": 24},
                "markup": {"type": "string", "maxLength": 24000},
                "mobile": {"type": "string", "maxLength": 24000},
                "buttons": {"type": "string", "maxLength": 8000},
            },
        },
    },
    {
        "name": "endless_commit_fallback_backdrop",
        "description": (
            "Recovery only, when an internal page-art recovery message says the "
            "illustrators failed: commit one safe backdrop (desktop `markup`, "
            "optional portrait `mobile` and choice motif `buttons`) for that exact "
            "runId and turn. Refused unless that page's recovery gate is open."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["runId", "turn", "markup"],
            "additionalProperties": False,
            "properties": {
                "runId": _RUN_ID,
                "turn": {"type": "integer", "minimum": 0},
                "markup": {"type": "string", "maxLength": 24000},
                "mobile": {"type": "string", "maxLength": 24000},
                "buttons": {"type": "string", "maxLength": 8000},
            },
        },
    },
    {
        "name": "endless_clear_backdrop",
        "description": (
            "Remove the background art, returning the story to the plain page. "
            "Idempotent — clearing when there is none is fine."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["runId"],
            "additionalProperties": False,
            "properties": {"runId": _RUN_ID},
        },
    },
    {
        "name": "endless_export_world",
        "description": (
            "Export a world as one portable file — its rulebook, its compiled "
            "structure, and any scenes built for it — so it can be replayed or "
            "handed to someone else. This writes out the WHOLE world; it does not "
            "generate a capability pack (that is compilation, done at import)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["worldId"],
            "additionalProperties": False,
            "properties": {
                "worldId": {"type": "string", "maxLength": 64},
            },
        },
    },
    {
        "name": "endless_read_draft",
        "description": (
            "Read the raw text a player pasted to turn into a new world. Returns it "
            "verbatim as `rawText`. You then clean and compile it and call "
            "endless_submit_world_draft. Read-only."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["draftId"],
            "additionalProperties": False,
            "properties": {"draftId": {"type": "string", "maxLength": 72}},
        },
    },
    {
        "name": "endless_submit_world_draft",
        "description": (
            "Store your compiled world for the player to review. Pass the draftId, "
            "the CLEANED rulebook `prose` (kept verbatim for play — strip anything "
            "that is not playable in this framework), and the compiled `header` (an "
            "object shaped per your brief). Every id in the header — the world id and "
            "every nested id (styles, opening, panels, fields, endings, chapters, "
            "lore) — must be a lowercase-hyphen slug like `birth-city`, never "
            "`birthCity`; that is the most common first-try error. Optionally pass "
            "`dropped`: short notes on what you removed as unplayable, shown to the "
            "player in the review. The header is validated exactly like a hand-written "
            "world; on failure the draft records the problem so it can be fixed — by "
            "you on a retry, or by the player talking to you in chat."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["draftId", "prose", "header"],
            "additionalProperties": False,
            "properties": {
                "draftId": {"type": "string", "maxLength": 72},
                "prose": {"type": "string", "maxLength": 600000},
                "header": {"type": "object"},
                "dropped": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
]

#: Enforced schema is the PUBLISHED schema, read from the same list ``tools/list``
#: advertises — so a narrator cannot be refused for violating a rule it was never
#: shown. (The shape of this idea is borrowed from the mochi app's server.)
_INPUT_SCHEMAS: dict[str, Any] = {t["name"]: t["inputSchema"] for t in _TOOLS}

#: The single writer. Kept as data so a test can assert the set never grows
#: without someone noticing.
STATE_WRITERS = frozenset({"endless_advance_turn"})


# ── validation ───────────────────────────────────────────────────────────


@lru_cache(maxsize=64)
def _pattern(rule: str) -> re.Pattern[str]:
    """Compile a published ``pattern`` once. Cached because the schemas are fixed
    and every call re-walks them."""
    return re.compile(rule)


#: A stored run id is a bare uuid4 hex (store._RUN_ID_RE). The addressing hands it
#: over bare, but a narrator decorates it anyway — observed live as "run-<id>",
#: "run_<id>" and "run-id-<id>" (the slot-key shape) — and the store then rejects it
#: as malformed, which fails the mandatory first read and wedges the turn.
_BARE_RUN_ID = re.compile(r"^[0-9a-f]{32}$")

#: One bare id embedded in a decorated string. The negative lookarounds keep it from
#: matching a 32-hex window inside a longer hex run, so a genuinely different value
#: is left to fail loudly rather than being silently truncated into some other run.
_EMBEDDED_RUN_ID = re.compile(r"(?<![0-9a-f])([0-9a-f]{32})(?![0-9a-f])")


def _normalize_run_id_arg(args: dict[str, Any]) -> None:
    """Recover the bare run id from a decorated ``runId``, in place.

    A stored id is ``uuid4().hex`` — 32 lowercase hex and nothing else — so any
    surrounding text (a ``run-``/``run_``/``run-id-`` prefix, quotes, whitespace, a
    case mangle) is decoration the narrator added, and the one embedded bare id is
    the id it meant. Repairing the whole class here rather than a fixed prefix list
    is what stops the next spelling of the same mistake from wedging a life: the
    narrator cannot debug "malformed run id" from its side, because the addressing
    already told it the id it is holding is correct.

    Anything with no single embedded id is left untouched, so a real mistake still
    reaches the store and is reported as one.
    """
    rid = args.get("runId")
    if not isinstance(rid, str):
        return
    trimmed = rid.strip().lower()
    if _BARE_RUN_ID.match(trimmed):
        if trimmed != rid:
            args["runId"] = trimmed
        return
    found = _EMBEDDED_RUN_ID.findall(trimmed)
    # Exactly one candidate, or nothing: two ids in one string is ambiguous, and
    # guessing which life to write would be worse than refusing the call.
    if len(found) == 1:
        args["runId"] = found[0]


def _validate(name: str, args: Any, *, path: str = "") -> None:
    """Validate a call against its declared schema, naming the first bad field.

    Deliberately validates the WHOLE call before any handler runs, so a
    malformed call applies nothing partial — a half-applied turn is worse than a
    refused one, because the player would see a life that half-moved.
    """
    schema = _INPUT_SCHEMAS.get(name)
    if schema is None:
        raise ToolInputError("tool", f"a known tool, got {name!r}")
    _check(schema, args, path or "arguments")


def _check(schema: dict[str, Any], value: Any, path: str) -> None:
    """Check one node, and STRIP a null-valued optional field on the way past.

    A narrator with nothing for an optional field writes ``"place": null`` as
    readily as it omits the key, and the two are the same statement — so treating
    the first as a type error refused whole turns (prose, choices and state
    included) over a field that was saying "nothing here". Absent is what it
    means, so absent is what it becomes, in place, before any type check. A
    REQUIRED field is untouched: ``prose: null`` is a real failure and must still
    refuse the call rather than commit a blank page.
    """
    kind = schema.get("type")

    if kind == "object":
        if not isinstance(value, dict):
            raise ToolInputError(path, f"an object, got {type(value).__name__}")
        required = schema.get("required", [])
        for field in required:
            if field not in value:
                raise ToolInputError(f"{path}.{field}", "required, and absent")
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in props:
                    raise ToolInputError(f"{path}.{key}", "not a field of this call")
        for key, sub in props.items():
            if key not in value:
                continue
            if value[key] is None and key not in required:
                del value[key]  # a null optional field is an absent one
                continue
            _check(sub, value[key], f"{path}.{key}")
        return

    if kind == "array":
        if not isinstance(value, list):
            raise ToolInputError(path, f"an array, got {type(value).__name__}")
        cap = schema.get("maxItems")
        if cap is not None and len(value) > cap:
            raise ToolInputError(path, f"at most {cap} entries, got {len(value)}")
        item = schema.get("items")
        if item:
            # A null ENTRY is not a statement about a field, it is a hole in a list
            # the narrator built — drop it rather than refuse the turn over it.
            value[:] = [entry for entry in value if entry is not None]
            for i, entry in enumerate(value):
                _check(item, entry, f"{path}[{i}]")
        # After the null holes are gone, so the count judged is the count that
        # would be applied rather than the one that arrived.
        floor = schema.get("minItems")
        if floor is not None and len(value) < floor:
            raise ToolInputError(path, f"at least {floor} entries, got {len(value)}")
        return

    if kind == "string":
        if not isinstance(value, str):
            raise ToolInputError(path, f"a string, got {type(value).__name__}")
        cap = schema.get("maxLength")
        if cap is not None and len(value) > cap:
            raise ToolInputError(path, f"at most {cap} characters, got {len(value)}")
        floor = schema.get("minLength")
        if floor is not None and len(value) < floor:
            raise ToolInputError(path, f"at least {floor} characters, got {len(value)}")
        allowed = schema.get("enum")
        if allowed is not None and value not in allowed:
            raise ToolInputError(path, f"one of {', '.join(allowed)}, got {value!r}")
        rule = schema.get("pattern")
        if rule is not None and not _pattern(rule).search(value):
            raise ToolInputError(path, f"a string matching {rule}")
        return

    if kind == "integer":
        # bool is an int in Python, and accepting True as a turn number would
        # commit turn 1 for a narrator that meant something else entirely.
        if isinstance(value, bool) or not isinstance(value, int):
            raise ToolInputError(path, f"an integer, got {type(value).__name__}")
        low, high = schema.get("minimum"), schema.get("maximum")
        if low is not None and value < low:
            raise ToolInputError(path, f"at least {low}, got {value}")
        if high is not None and value > high:
            raise ToolInputError(path, f"at most {high}, got {value}")
        return

    if kind == "number":
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
        ):
            raise ToolInputError(path, f"a finite number, got {type(value).__name__}")
        low, high = schema.get("minimum"), schema.get("maximum")
        if low is not None and value < low:
            raise ToolInputError(path, f"at least {low}, got {value}")
        if high is not None and value > high:
            raise ToolInputError(path, f"at most {high}, got {value}")
        return

    if kind == "boolean":
        if not isinstance(value, bool):
            raise ToolInputError(path, f"true or false, got {type(value).__name__}")
        return


# ── capability handles ──────────────────────────────────────────────────


def _store() -> RunStore:
    if AppStorage is None:  # pragma: no cover — guarded at entry
        raise StoreError("AppStorage unavailable")
    return RunStore(AppStorage(APP_NAME, _DATA), _DATA)


def _drafts() -> DraftStore:
    """World-draft store, self-located from this process's own data dir — the same
    files the backend route process created."""
    return DraftStore(_DATA)


def _scene_ledger(run_id: str) -> SceneLedger:
    """A handle that can reach ``scenes.json`` and nothing else.

    This is why a scene call cannot write panels, chronicle, or facts: not
    because it declines to, but because it is never handed anything that could.
    """
    return SceneLedger(_DATA, run_id)


def _backdrop_store(run_id: str) -> BackdropStore:
    """A handle that can reach ``backdrop.json`` and nothing else — the same
    one-file confinement the scene ledger has, so a backdrop call can never write
    panels, chronicle, or facts."""
    return BackdropStore(_DATA, run_id)


def _backdrop_draft_store(run_id: str) -> BackdropDraftStore:
    """A handle for unpublished raster previews; runtime routes never read it."""
    return BackdropDraftStore(_DATA, run_id)


def _backdrop_turn(run_id: str) -> int:
    """The page a backdrop being set/cleared belongs to — the turn the narrator is
    writing. That is the in-flight (pending) turn when one is being written, else the
    latest committed turn. Binding by this turn is what lets re-reading a page
    restore the scene it had. Best-effort: falls back to 0 if the store is
    unavailable, so setting a backdrop never fails over turn bookkeeping."""
    try:
        store = _store()
        committed = int((store.read_state(run_id) or {}).get("turn") or 0)
        pending = store.read_pending(run_id) or {}
        pend_turn = int(pending.get("turn") or 0)
        return pend_turn if pend_turn > committed else committed
    except Exception:  # noqa: BLE001
        return 0


def _writing_attempt(run_id: str, turn: int) -> float | None:
    """The ``askedAt`` of the narrator attempt writing ``turn``, if it is uncommitted.

    A brief recorded while its turn is still being written is bound to that attempt
    (``RunStore.request_backdrop``'s ``pending_at``), which is what lets the backend
    start the illustrator before the prose commits. ``None`` for a page already
    committed (a recovery re-brief) or when the store cannot say.
    """
    try:
        store = _store()
        committed = int((store.read_state(run_id) or {}).get("turn") or 0)
        pending = store.read_pending(run_id) or {}
        if int(turn) <= committed or int(pending.get("turn") or 0) != int(turn):
            return None
        asked_at = pending.get("askedAt")
        return float(asked_at) if isinstance(asked_at, (int, float)) else None
    except Exception:  # noqa: BLE001
        return None


def _turn_uncommitted(run_id: str, turn: int) -> bool:
    """Whether ``turn``'s prose has not committed yet (best-effort: ``False`` on error)."""
    try:
        return int((_store().read_state(run_id) or {}).get("turn") or 0) < int(turn)
    except Exception:  # noqa: BLE001
        return False


#: The only keys a stored choice carries. Anything else the narrator sends is
#: model noise and is stripped rather than stored.
_CHOICE_KEYS = ("id", "label", "fateful", "art", "effect", "tint")

#: The runtime effect vocabulary for choice buttons. The narrator DECLARES a
#: name; the app's own CSS/canvas renders it — model bytes never carry code
#: into the dashboard document (the play page is NOT an iframe). Unknown names
#: are dropped fail-soft, so an over-imaginative narrator degrades to the
#: static styling instead of losing the turn.
_CHOICE_EFFECTS = ("shimmer", "aura", "embers", "ripple")
_TINT_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

#: Key names a narrator plausibly uses for a choice's visible text. `label` is
#: canonical; the rest are salvaged onto it. A model that invents a key here is
#: describing the same thing — a button caption — and dropping the entry over
#: the spelling turns into a "choices-required" refusal that names a field the
#: narrator DID send, which it cannot debug from its side (observed live: six
#: identical retries, each cleaned to an empty list).
_CHOICE_LABEL_ALIASES = ("label", "text", "title", "caption", "name")

#: The only keys a stored gain carries (the anti-halo `source` is optional).
_GAIN_KEYS = ("field", "amount", "source")


def _clean_choices(choices: list[Any]) -> list[Any]:
    """The gate for the player's choices — the schema only bounds the array, so
    this is what makes each entry usable.

    An entry with no usable ``label`` is dropped (a button with no text is nothing
    to click); a missing/blank ``id`` is synthesized (``c<index>``) so the click
    always resolves; unknown keys are stripped; the list is capped at 8. Any
    narrator-designed ``art`` (a small SVG shown behind the button) is validated
    exactly as a backdrop and DROPPED if invalid or over-size, rather than refusing
    the turn — a fateful choice losing its art still narrates a real month. The
    choices-required gate runs on THIS result, so dropping every entry on a living
    turn still (correctly) forces a resend.
    """
    cfg = read_settings(_DATA)
    choice_art = bool(cfg["choiceArt"])
    choice_effects = bool(cfg["choiceEffects"])
    out: list[Any] = []
    for i, c in enumerate(choices):
        if isinstance(c, str) and c.strip():
            # A single choice is sometimes double-encoded — the array arrives as an
            # array, but one ELEMENT is a JSON string of the object. Parse that back
            # first, because the bare-caption salvage below would otherwise put the
            # raw `{"id": ..., "label": ...}` text on the button, which the player
            # reads as a bug and cannot act on. Same recovery `state`/`memory` and
            # the whole `choices` array already get, at the element level.
            decoded = _lenient_json_object(c)
            # A bare string IS a caption: a narrator that sends ["逃跑", "反击"] has
            # answered the question the schema asks, just not in the dict shape.
            c = decoded if decoded is not None else {"label": c}
        if not isinstance(c, dict):
            continue
        label = next(
            (c[k] for k in _CHOICE_LABEL_ALIASES if isinstance(c.get(k), str) and c[k].strip()),
            None,
        )
        if label is None:
            continue
        clean = {k: v for k, v in c.items() if k in _CHOICE_KEYS}
        clean["label"] = label[:200]
        cid = clean.get("id")
        clean["id"] = cid[:64] if isinstance(cid, str) and cid.strip() else f"c{i}"
        # The player's decoration switches, enforced at the one gate every choice
        # passes: with choice art or effects off the narrator may still send them,
        # and they are stripped here rather than argued about — the choice itself
        # always survives its decoration.
        if not choice_art:
            clean.pop("art", None)
        if not choice_effects:
            clean.pop("effect", None)
            clean.pop("tint", None)
        art = clean.get("art")
        if isinstance(art, str) and art.strip() and len(art) <= 6000:
            try:
                clean["art"] = compile_backdrop(art)
                # Choice art is stored per turn and has no single read boundary
                # like the backdrop store's _view, so reduced motion is applied
                # here at commit: new pages are still from now on. (Backdrops —
                # the dominant moving surface — de-animate retroactively.)
                if cfg["reducedMotion"]:
                    clean["art"] = strip_motion(clean["art"])
            except BackdropError:
                clean.pop("art", None)
        else:
            clean.pop("art", None)
        if clean.get("effect") not in _CHOICE_EFFECTS:
            clean.pop("effect", None)
        tint = clean.get("tint")
        if isinstance(tint, str) and _TINT_RE.match(tint.strip()):
            clean["tint"] = tint.strip()
        else:
            clean.pop("tint", None)
        out.append(clean)
        if len(out) >= 8:
            break
    return out


#: A weighty choice (``fateful``, or carrying its own ``art``, which the play page
#: draws with the same heavier look) may appear on at most one page in this many.
#: Measured on live lives before this gate: 71 of 111 pages offered one, with a
#: run of 20 pages in a row, and 49 of 103 picks were "fateful" — a look that is on
#: every other page marks nothing. One in three keeps a turning point regular
#: without making it wallpaper.
FATEFUL_GAP = 3

#: The keys that make a choice look weighty. Demoting a choice strips all of them,
#: so a demoted choice reads as an ordinary one rather than half-decorated.
_WEIGHTY_KEYS = ("fateful", "art", "effect", "tint")


def _is_weighty(choice: Any) -> bool:
    return isinstance(choice, dict) and (choice.get("fateful") is True or bool(choice.get("art")))


def _space_fateful(
    choices: list[Any], earlier: list[dict[str, Any]]
) -> tuple[list[Any], list[dict[str, Any]]]:
    """Keep turning points rare: at most one weighty choice per page, and none
    when one of the previous ``FATEFUL_GAP - 1`` pages already offered one.

    ``earlier`` is the committed chronicle before this turn. The choice itself
    always survives; only its weight is removed, and the narrator is told so in a
    warning, never refused — a month that over-dramatised still narrated a month.
    """
    recent = earlier[-(FATEFUL_GAP - 1) :] if FATEFUL_GAP > 1 else []
    cooling = any(
        _is_weighty(c)
        for e in recent
        for ch in (e.get("choices"),)
        for c in (ch if isinstance(ch, list) else [])
    )
    out: list[Any] = []
    kept = False
    demoted: list[str] = []
    for c in choices:
        if _is_weighty(c) and (cooling or kept):
            c = {k: v for k, v in c.items() if k not in _WEIGHTY_KEYS}
            demoted.append(str(c.get("id") or ""))
        elif _is_weighty(c):
            kept = True
        out.append(c)
    warnings: list[dict[str, Any]] = []
    if demoted:
        why = (
            f"a turning point was already offered in the last {FATEFUL_GAP - 1} pages"
            if cooling
            else "only one choice per page may be fateful"
        )
        warnings.append(
            {
                "field": "choices",
                "expected": f"at most one fateful choice, at most once every {FATEFUL_GAP} pages",
                "detail": (
                    f"Shown as ordinary choices: {', '.join(demoted)} — {why}. Save "
                    "`fateful`, `art` and `effect` for the moment that truly turns this life."
                ),
            }
        )
    return out, warnings


def _clean_gains(gains: list[Any]) -> tuple[list[Any], list[dict[str, Any]]]:
    """Salvage the anti-halo ``gains`` list the way choices are salvaged. An entry
    with no string ``field`` anchors nothing, so it is dropped; unknown keys are
    stripped; the list is capped at 12. Each drop is returned as a warning so the
    narrator learns of it, and the turn commits regardless. Mirrors _clean_choices.
    """
    out: list[Any] = []
    drops: list[dict[str, Any]] = []
    for i, g in enumerate(gains):
        path = f"gains[{i}]"
        if not isinstance(g, dict):
            drops.append(
                {
                    "panel": "gains",
                    "field": path,
                    "expected": "an object with a `field`",
                    "detail": f"Dropped the gain at {path}: it is not an object.",
                }
            )
            continue
        field = g.get("field")
        if not (isinstance(field, str) and field.strip()):
            drops.append(
                {
                    "panel": "gains",
                    "field": f"{path}.field",
                    "expected": "a non-empty field name",
                    "detail": f"Dropped the gain at {path}: it names no field.",
                }
            )
            continue
        out.append({k: v for k, v in g.items() if k in _GAIN_KEYS})
        if len(out) >= 12:
            break
    return out, drops


def _sanitize_read_runtime_args(args: dict[str, Any]) -> None:
    """Normalize the optional, model-manglable args of the MANDATORY first read so
    a bad one never refuses it — the narrator must be able to look before it
    narrates. ``recentTurns`` is clamped to [0, 50] (dropped if not an int);
    ``since`` is dropped if not a string and truncated to 64; ``memoryEvents`` and
    ``chapters`` are coerced to bounded string lists; ``includeProse`` is coerced to
    a bool. ``runId`` is left for _validate — the read cannot resolve without it.
    Mirrors the advance_turn recovery block.
    """
    if "recentTurns" in args:
        rt = args.get("recentTurns")
        if isinstance(rt, bool) or not isinstance(rt, int):
            args.pop("recentTurns", None)
        else:
            args["recentTurns"] = max(0, min(50, rt))
    if "since" in args:
        since = args.get("since")
        if not isinstance(since, str):
            args.pop("since", None)
        elif len(since) > 64:
            args["since"] = since[:64]
    if "memoryEvents" in args:
        v = args.get("memoryEvents")
        args["memoryEvents"] = [str(e)[:96] for e in list(v)][:6] if isinstance(v, list) else []
    if "chapters" in args:
        v = args.get("chapters")
        args["chapters"] = [str(c)[:64] for c in list(v)][:8] if isinstance(v, list) else []
    if "includeProse" in args:
        args["includeProse"] = bool(args.get("includeProse"))


# ── handlers ─────────────────────────────────────────────────────────────


#: Keys the APP owns. The narrator never declares them — they are bookkeeping, not
#: story — so a commit carries them forward instead of letting a full-state
#: declaration drop them. Losing ``worldId`` this way made a life unreadable the
#: moment its first turn landed: the play view could no longer find its world.
RESERVED_STATE_KEYS = (
    "worldId",
    "style",
    "language",
    "opening",
    "status",
    "role",
    "granted",
    "milestones",
    # The player's pick at birth of the person the life is told in.
    "voice",
)

#: State keys that MERGE forward at the sub-key level instead of replacing wholesale.
#: `digest` (world news by category) and `relations` (per-figure standing) are
#: cumulative dicts the narrator would otherwise re-declare in full every turn — most
#: of it unchanged boilerplate. Merging lets it declare only the categories/figures
#: that moved this span; an omitted sub-entry PERSISTS, and a sub-value of null or ""
#: RETIRES that entry (the clear sentinel). Omitting the whole key carries the prior
#: forward unchanged. Everything NOT listed here still replaces wholesale — a plain
#: fact the narrator stops declaring is a fact that stopped being true.
MERGE_STATE_KEYS = ("digest", "relations")


def _merge_forward(prior: Any, incoming: dict[str, Any]) -> dict[str, Any]:
    """A partial declaration merged onto the prior value at the sub-key level.

    A key present in ``incoming`` replaces that one entry; a key whose value is
    ``None`` or ``""`` retires it; every other entry in ``prior`` is kept. Used for
    ``MERGE_STATE_KEYS`` so the narrator can send only what changed this turn.
    """
    merged = dict(prior) if isinstance(prior, dict) else {}
    for key, value in incoming.items():
        if value is None or value == "":
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def _merge_patch(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """``statePatch`` semantics: ``_merge_forward`` applied recursively.

    A dict patched onto a dict merges key by key; ``None`` retires a key at any
    depth; any other value (scalar, list, or a dict landing on a non-dict)
    replaces the leaf whole. Unmentioned keys survive untouched — which is the
    whole point: the narrator sends what moved and vouches for the rest with
    ``basedOn``. The empty-string retirement sentinel is deliberately NOT
    honoured here: it exists in ``_merge_forward`` for the prose-valued digest
    entries, but a general state leaf can legitimately hold ``""``.
    """
    merged = dict(base)
    for key, value in patch.items():
        if value is None:
            merged.pop(key, None)
        elif isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_patch(merged[key], value)
        else:
            merged[key] = value
    return merged


def _apply_milestones(run_id: str, state: dict[str, Any], prev: dict[str, Any]) -> None:
    """Record any milestones newly reached this turn into a reserved state key.

    Achievements are permanent and app-owned: the achieved set is rebuilt from the
    PRIOR committed state (not the narrator's declaration, which must not be able to
    grant or revoke one), then any milestone whose `when` is now true is added and
    never removed. Evaluated with the same interpreter as endings. Best-effort — a
    world with no milestones, or a bad condition, simply records nothing."""
    world_id = state.get("worldId")
    if not isinstance(world_id, str) or not world_id:
        return
    worlds = _DATA / "worlds"
    language = state.get("language")
    path = worlds / f"{world_id}.md"
    if isinstance(language, str) and language:
        variant = worlds / f"{world_id}.{language}.md"
        if variant.is_file():
            path = variant
    if not path.is_file():
        return
    milestones = read_world(path.read_text(encoding="utf-8")).template.milestones
    if not milestones:
        return
    achieved = [m for m in (prev.get("milestones") or []) if isinstance(m, str)]
    have = set(achieved)
    for m in milestones:
        if m.id in have:
            continue
        try:
            if m.when.evaluate(state):
                achieved.append(m.id)
                have.add(m.id)
        except Exception:  # noqa: BLE001
            pass
    state["milestones"] = achieved


def _apply_systems(
    run_id: str, state: dict[str, Any], prev: dict[str, Any], gains: list[Any]
) -> None:
    """Apply the world's declared systems at commit, writing derived state the
    narrator may read but not own. Reads base values from the PRIOR committed state
    so a value is the app's regardless of what the narrator declared. Best-effort — a
    world with no systems does nothing, and a bad system never blocks the turn."""
    world_id = state.get("worldId")
    if not isinstance(world_id, str) or not world_id:
        return
    worlds = _DATA / "worlds"
    language = state.get("language")
    path = worlds / f"{world_id}.md"
    if isinstance(language, str) and language:
        variant = worlds / f"{world_id}.{language}.md"
        if variant.is_file():
            path = variant
    if not path.is_file():
        return
    template = read_world(path.read_text(encoding="utf-8")).template
    if template.systems:
        apply_systems(template, state, prev, gains)


def _resolve_handoff(template: Any) -> dict[str, Any]:
    """What the world hands the narrator at the opening (`handToAgent`): the named
    lore / systems / roles, resolved to payloads. `<kind>.*` takes all of a kind. A
    ref that resolves to nothing simply contributes nothing — never an error."""
    refs = getattr(template, "hand_to_agent", None) or []
    if not refs:
        return {}
    stars: set[str] = set()
    want: dict[str, set[str]] = {"lore": set(), "systems": set(), "roles": set()}
    for r in refs:
        kind, _, ident = str(r).partition(".")
        if ident == "*":
            stars.add(kind)
        elif kind in want:
            want[kind].add(ident)

    def picked(kind: str, ident: str) -> bool:
        return kind in stars or ident in want[kind]

    out: dict[str, Any] = {}
    lore = [
        {"id": e.id, "name": e.name or e.id, "summary": e.summary, "text": e.text}
        for e in template.lore
        if picked("lore", e.id)
    ]
    systems = [
        {"id": s.id, "kind": s.kind, "into": s.into}
        for s in template.systems
        if picked("systems", s.id)
    ]
    roles = [
        {"id": r.id, "name": r.name or r.id, "summary": r.summary, "grants": r.grants}
        for r in template.roles
        if picked("roles", r.id)
    ]
    if lore:
        out["lore"] = lore
    if systems:
        out["systems"] = systems
    if roles:
        out["roles"] = roles
    return out


def _picked_choice(action: str, earlier: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The previous page's choice the player's action IS, or ``None``.

    The play page sends a pressed button's label verbatim as the action, so an
    exact match (after trimming) is the pick; anything else is the player's own
    words and records no pick. Measured on saved lives: 80 of 83 actions were a
    label. Only the page just before this turn is consulted — an older page's
    buttons were never on screen for this action.
    """
    said = action.strip()
    if not said or not earlier:
        return None
    for choice in earlier[-1].get("choices") or []:
        if not isinstance(choice, dict):
            continue
        label = str(choice.get("label") or "").strip()
        if label and label == said:
            return {
                "id": str(choice.get("id") or ""),
                "label": label,
                "fateful": choice.get("fateful") is True,
            }
    return None


def _people_holders(panel: Any, field: Any, state: dict[str, Any]) -> list[tuple[dict, str]]:
    """Every ``(dict, key)`` in ``state`` that holds this people field's value.

    The same spellings the play view accepts (``view._panel_data``/``_lookup``):
    nested under the panel or flat, by id or by label.
    """
    out: list[tuple[dict, str]] = []
    nested = state.get(panel.id)
    for holder in (nested if isinstance(nested, dict) else None, state):
        if holder is None:
            continue
        for key in (field.id, field.label):
            if key and key in holder:
                out.append((holder, key))
                break
    return out


def _normalize_people(template: Any, state: dict[str, Any], current: dict[str, Any]) -> str:
    """Turn a roster written as one string into a list of people, in place.

    Returns ``""`` when the state is fine (or was fixed), else the refusal's
    detail. A string that splits into named people is repaired, which costs the
    narrator nothing; one that names nobody is refused with the exact shape,
    because committing it puts a paragraph on the player's page as one "person".
    A string the life already held from before this rule (carried forward, not
    declared this turn) is never a reason to refuse: the view still splits it.
    """
    for panel in template.panels:
        for field in panel.fields:
            if field.primitive != "people":
                continue
            for holder, key in _people_holders(panel, field, state):
                raw = holder.get(key)
                if not isinstance(raw, str):
                    continue
                if not raw.strip():
                    holder[key] = []
                    continue
                people = split_people(raw)
                if people and all(len(p["name"]) <= PERSON_NAME_MAX for p in people):
                    holder[key] = people
                    continue
                prior = [h.get(k) for h, k in _people_holders(panel, field, current)]
                if raw in prior:
                    continue
                return (
                    f"`{panel.id}.{field.id}` is a list of people, one object per "
                    f"person, never one string: {people_example(field.options)}. "
                    "Give each person a short `name` and put who they are to this "
                    "life in `note`. Resend the WHOLE call with that list."
                )
    return ""


def _advance_turn(args: dict[str, Any]) -> dict[str, Any]:
    run_id = args["runId"]
    turn = args["turn"]
    store = _store()

    current = store.read_state(run_id)
    committed = int(current.get("turn") or 0)
    if turn <= committed:
        # Idempotent per (runId, turn). A retried turn must not double-apply, and
        # the narrator is not told off for it — a retry is usually the transport,
        # not a mistake.
        return {"committed": False, "turn": committed, "reason": "already recorded"}

    # Did the narrator look before it narrated?
    #
    # The prompt no longer carries the state, the history, or the readings on the
    # narrator's own recent turns. A narrator that skips `endless_read_runtime` is
    # therefore writing a month from the player's sentence and its own memory — which
    # is not a slow turn or an ugly turn, it is a turn about a life whose current
    # facts it never read. That is worth refusing.
    #
    # Enforced on EVIDENCE, never on the absence of it. The refusal fires only when
    # the app's own in-flight record for THIS turn exists and says no read happened.
    # A missing record proves nothing about the narrator — the app may simply not have
    # written one — and refusing on that would wedge a live life over the app's own
    # bookkeeping gap. Wrong in the safe direction: an unproven omission is allowed.
    asked_before = store.read_pending(run_id)
    if isinstance(asked_before, dict) and int(asked_before.get("turn") or 0) == turn:
        if not asked_before.get("readAt"):
            return {
                "committed": False,
                "turn": committed,
                # A machine token, and one the narrator can act on: read, then commit
                # again. The same shape as the run-id refusal, which it recovered
                # from unaided.
                "reason": "read-runtime-first",
                "detail": (
                    "Call endless_read_runtime for this run before committing a turn. "
                    "The prompt carries only the player's words; the state of this "
                    "life reaches you no other way. Then resend the WHOLE call — "
                    "prose, choices, state (and memory) — not just part of it."
                ),
            }

    # The world's memory is enrichment, not the story (like milestones and systems):
    # it is REPAIRED, never rejected whole. sanitize_memory fixes what the narrator
    # merely mis-spelled — a colon-namespaced id (the shape read_runtime itself shows
    # it), an unslugified space, a synonym for a closed vocabulary, a key already used
    # this turn, a title it wrote only into the summary — and drops only what would
    # have to be INVENTED to keep: a reference to an entity never declared. So a
    # stray slip never costs the real memory around it, let alone the prose and
    # choices already written. Repairs are logged, not warned; only genuine drops
    # reach the narrator, so it can re-declare them later. Facts are never
    # back-filled from prose, so a block whose parts all fail records no memory.
    memory = args.get("memory")
    memory_drops: list[dict[str, Any]] = []
    if memory is not None:
        index = memory_graph.build_index(store.read_chronicle(run_id))
        clean, memory_drops = memory_graph.sanitize_memory(memory, index, turn=turn)
        memory = clean or None

    # Enrichment lists are salvaged, never rejected: gains with no `field` are
    # dropped-and-warned, and the notable-events log is coerced to bounded strings.
    gains, gain_drops = _clean_gains(args.get("gains") or [])
    events = [str(e)[:200] for e in (args.get("events") or [])][:12]

    patch = args.get("statePatch")
    if isinstance(args.get("state"), dict):
        state = dict(args["state"])
        # The declaration is the story's whole state, so it REPLACES the previous one
        # — a field the narrator stops declaring is a fact that stopped being true.
        # The app's own keys are the exception: they were never the narrator's to
        # declare, and dropping them silently breaks the page rather than the story.
        for key in RESERVED_STATE_KEYS:
            if key in current and key not in state:
                state[key] = current[key]
        # The cumulative panels (digest, relations) merge forward instead of replacing,
        # so the narrator declares only what moved this span rather than re-sending the
        # whole block every turn. Omitted entirely → carry the prior forward; declared
        # partially → merge onto the prior; a null/"" sub-value retires that entry.
        for key in MERGE_STATE_KEYS:
            prior = current.get(key)
            if key not in state:
                if isinstance(prior, dict) and prior:
                    state[key] = prior
            elif isinstance(state[key], dict) and isinstance(prior, dict):
                state[key] = _merge_forward(prior, state[key])
    elif isinstance(patch, dict):
        # The write-side twin of read_runtime's `since`, and the same
        # self-certification: a narrator that can still produce the fingerprint it
        # read is patching the state it believes it is patching. Measured before
        # this existed, re-declaring the whole state was 22 KB per commit on a
        # real life — the single largest line in the narrator's transcript — and
        # every retry re-paid it in full.
        based_on = str(args.get("basedOn") or "")
        if not based_on:
            return {
                "committed": False,
                "turn": committed,
                "reason": "based-on-required",
                "detail": (
                    "A statePatch needs `basedOn`: the exact `fingerprint` your "
                    "endless_read_runtime call handed you this turn. If you no "
                    "longer hold one, send the full `state` instead."
                ),
            }
        if based_on != store.fingerprint(current):
            return {
                "committed": False,
                "turn": committed,
                "reason": "baseline-mismatch",
                "detail": (
                    "Your statePatch is built on a state this run is no longer in. "
                    "Call endless_read_runtime again, then resend the WHOLE call — "
                    "either a statePatch with the fresh fingerprint, or the full "
                    "state. Do not guess at what changed."
                ),
            }
        # NOT the full-declaration blocks above: starting from the current state,
        # the reserved keys are already present, and the recursive merge gives the
        # digest/relations semantics directly (declare what moved, null retires).
        # Running _merge_forward here as well would resurrect entries the patch
        # just retired, out of the very `prior` they were retired from.
        state = _merge_patch(current, patch)
    else:
        return {
            "committed": False,
            "turn": committed,
            "reason": "state-required",
            "detail": (
                "A turn declares where the life now stands: send `state` in full, "
                "or `statePatch` + `basedOn` when you still hold the fingerprint "
                "you read this turn."
            ),
        }
    # Snapshot of the state the NARRATOR intends, taken after its own declaration
    # is assembled but before any backend amendment. Compared with the final
    # committed state, it yields the leaf paths the backend wrote — which is
    # exactly what a delta read is allowed to send back (the narrator remembers
    # its own declarations; it cannot know these).
    declared = json.loads(json.dumps(state, default=str))
    # Neither carry-forward nor a partial patch may alias the prior state while
    # systems amend nested leaves. Keep the declaration for provenance too.
    state = json.loads(json.dumps(declared))
    for key in RESERVED_STATE_KEYS:
        # `status` is also a world panel and remains narrator-writable. The
        # remaining reserved fields describe the app's identity and birth grants.
        if key == "status":
            continue
        if key in current:
            state[key] = json.loads(json.dumps(current[key]))
        else:
            state.pop(key, None)
    state["runId"] = run_id
    state["turn"] = turn
    # Compute ledgers before evaluating achievements against their final values.
    try:
        _apply_systems(run_id, state, current, gains)
    except Exception:  # noqa: BLE001
        pass  # a system is enrichment; a bad one never blocks a committed turn
    try:
        _apply_milestones(run_id, state, current)
    except Exception:  # noqa: BLE001
        pass  # an achievement is a reward, never a reason to block a committed turn

    # The player closed this life with this turn. Read from the app's own
    # in-flight record (written by turn.advance_turn before the narrator was
    # asked), never from anything the narrator sent — so a narrator can neither
    # close a life the player is still living nor keep open one the player ended.
    # `retiredByPlayer` is the flagship's declared ending condition; a world that
    # declares no such ending still closes, under the `retired` id below.
    _asked = store.read_pending(run_id) or {}
    closing = _asked.get("close") is True and int(_asked.get("turn") or 0) == turn
    if closing:
        state["retiredByPlayer"] = True

    # Load the world pack once (reused for the choices gate and the panel warnings).
    pack = None
    _wid = state.get("worldId")
    if isinstance(_wid, str) and _wid:
        try:
            _worlds = _DATA / "worlds"
            _lang = state.get("language")
            _path = _worlds / f"{_wid}.md"
            if isinstance(_lang, str) and _lang and (_worlds / f"{_wid}.{_lang}.md").is_file():
                _path = _worlds / f"{_wid}.{_lang}.md"
            if _path.is_file():
                pack = read_world(_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pack = None

    # A people field is a list of people. A roster sent as one string is split
    # here when it names people; one that names nobody is refused BEFORE commit.
    if pack is not None:
        people_detail = _normalize_people(pack.template, state, current)
        if people_detail:
            return {
                "committed": False,
                "turn": committed,
                "reason": "people-list-required",
                "detail": people_detail,
            }

    # A living turn MUST offer choices; only a terminal turn may omit them. Refuse a
    # choiceless non-ending turn BEFORE anything commits, so the player is never handed
    # a page with no action. Terminal = the narrator passes `ending: true`, or the
    # committed state fires a declared world ending. Gated on a loadable pack: a
    # synthetic turn with no world cannot be judged for endings and is left alone.
    choices = _clean_choices(args.get("choices") or [])
    try:
        _earlier = [e for e in store.read_chronicle(run_id) if int(e.get("turn") or 0) < int(turn)]
    except Exception:  # noqa: BLE001
        _earlier = []  # an unreadable history only loses the spacing, never the turn
    choices, fateful_drops = _space_fateful(choices, _earlier)
    if closing:
        # A closed life's last page offers nothing to press: the ending page
        # (inheritance, live again, back to the shelf) is what comes next.
        choices = []
    if not choices and pack is not None and not closing:
        fired = any(e.when is not None and e.when.evaluate(state) for e in pack.template.endings)
        if args.get("ending") is not True and not fired:
            sent = args.get("choices")
            # Name the TRUE failure. "No choices" when the narrator sent some is
            # undebuggable from its side — it retries the same call forever
            # (observed live). Distinguish absent from sent-but-unusable, and spell
            # out the exact accepted shape.
            if isinstance(sent, list) and sent:
                detail = (
                    f"You sent {len(sent)} choices but none had a usable caption, so "
                    "all were dropped. Each choice must be an object with a "
                    "non-empty string `label` (optional: `id`, `fateful`, `art`), "
                    'e.g. {"id": "flee", "label": "逃跑"}. Resend the WHOLE call '
                    "with choices in that shape."
                )
            else:
                detail = (
                    "This turn has no `choices`, so the player would have nothing to "
                    "do. Resend the WHOLE call with `choices`. A character who cannot "
                    "deliberately act — a newborn, an infant, someone asleep, bound, "
                    "or carried along by events — still gets choices: offer what this "
                    "life leans into or takes from what happens around it, written in "
                    "the player's own voice (\"I reach toward the noise beyond the "
                    'door", "I keep the name they gave me"), not as a deliberate '
                    "plan they are too young to make. If the life or world has ended, "
                    "pass `ending: true` (or declare state that fires a world ending) "
                    "— only a terminal turn may omit choices."
                )
            return {
                "committed": False,
                "turn": committed,
                "reason": "choices-required",
                "detail": detail,
            }
    # A terminal turn closes the life ON DISK, not only on the page it commits.
    # `ending: true` used to buy a choiceless page and nothing else: no `ended` in
    # state, so resolve_ending said the life went on, the play view showed a dead
    # page with no controls and no ending, and the turn route would narrate a month
    # after the death. A world-law ending had the opposite split — the play view
    # judged it over while every shelf reader keyed on the flag listed it as being
    # lived. Stamping here makes the flag the one record every reader agrees on. A
    # narrator's own ending id is kept; else the world ending that fired names it.
    fired_id = ""
    if pack is not None:
        fired_id = resolve_ending(pack.template, state)
    if args.get("ending") is True or fired_id or closing:
        flag = state.get("ended")
        default: str | bool = fired_id or ("retired" if closing else True)
        state["ended"] = flag if isinstance(flag, str) and flag else default
    # Hold the month back ONCE if the review finds a slip it can name. The marker is
    # what makes it once: the next attempt at the same turn commits whatever it
    # sends, so a false positive costs one resend and never wedges a life.
    review_notes: list[str] = []
    if not closing:
        try:
            review_notes = continuity.review_turn(
                prose=str(args["prose"]),
                state=state,
                voice=voice_of(current),
                language=str(current.get("language") or "en"),
                unit=pack.template.clock_unit if pack is not None else "",
                turn=int(turn),
                earlier=_earlier,
                holdings=memory_graph.holdings_view(
                    memory_graph.build_index(
                        [*_earlier, {"turn": turn, "memory": memory}] if memory else _earlier
                    )
                ),
            )
        except Exception:  # noqa: BLE001 — the review is a nicety, never a reason to lose a month
            review_notes = []
    if review_notes and not store.review_held(run_id, turn):
        store.note_review_held(run_id, turn)
        return {
            "committed": False,
            "turn": committed,
            "reason": "revise-once",
            "detail": (
                "Before this month is stored, fix what follows, then resend the WHOLE call "
                "(prose, choices, state and memory): "
                + " | ".join(review_notes)
                + ". If a point is wrong, resend unchanged and it will be stored as it is."
            ),
        }

    store.commit_state(run_id, state)
    # Provenance rides with the commit: leaves where the final state differs from
    # the narrator's declaration were backend-written (reserved-key carry,
    # digest/relations merge results, turn, milestones, systems). A failure here
    # only degrades the next delta read to whole-panel resends — never the commit.
    try:
        store.mark_provenance(run_id, turn=turn, paths=store.leaf_diff_paths(declared, state))
    except Exception:  # noqa: BLE001
        pass
    # What the player asked for, recovered from the in-flight record the app wrote
    # before speaking. The narrator is told the intent in prose and never echoes it
    # back, so this is the only place it can be preserved — and without it, reviewing
    # a past month shows the outcome with the choice that caused it missing.
    asked = store.read_pending(run_id) or {}
    action = str(asked.get("action") or "") if int(asked.get("turn") or 0) == turn else ""

    # The turn's cost, recorded where the commit happens (only this process sees
    # it). storyMs runs from the app's own ask (mark_pending, written before
    # dispatch) to this commit; readMs is how long the narrator took to look
    # before it wrote. Advisory rows for the perf page — never a reason to fail
    # the commit they measure.
    if int(asked.get("turn") or 0) == turn:
        now = time.time()
        asked_at = float(asked.get("askedAt") or 0.0)
        read_at = float(asked.get("readAt") or 0.0)
        TurnPerf(_DATA, run_id).mark(
            turn,
            "commit",
            storyMs=int((now - asked_at) * 1000) if asked_at else None,
            readMs=int((read_at - asked_at) * 1000) if asked_at and read_at >= asked_at else None,
            toolCalls=int(asked.get("steps") or 0) or None,
            # The sequence behind that count, and the only copy that lasts: the
            # turn loop clears the in-flight record once it observes this landing
            # (``turn.py``), and the next month's ``mark_pending`` would overwrite
            # it regardless — so a turn's tool trail exists permanently in this
            # row or nowhere. The names are re-read defensively because the
            # record is JSON on disk.
            tools=[t for t in (asked.get("tools") or []) if isinstance(t, str)] or None,
            form="patch" if isinstance(patch, dict) else "full",
            declaredBytes=len(
                json.dumps(patch if isinstance(patch, dict) else args.get("state"), default=str)
            ),
        )

    entry: dict[str, Any] = {
        "turn": turn,
        "prose": args["prose"],
        "action": action,
        "choices": choices,
        # What this turn marked notable, and what it credited a gain to. Both
        # are how the anti-halo readings become measurable; `source` is
        # deliberately NOT required — a narrator that forgot to say where five
        # gold came from has still narrated a real turn, and the omission is
        # surfaced to the next turn rather than refused here.
        "events": events,
        "gains": gains,
    }
    picked = _picked_choice(action, _earlier)
    if picked is not None:
        # Which offered choice the player pressed, observed by the app itself — the
        # action is the button's own label. A fateful pick becomes the decision
        # event the memory graph recalls later (memory_graph._decision_event).
        entry["picked"] = picked
    if memory is not None:
        # Same JSON record as the prose (design §6.2): the fact delta and the
        # story it narrates commit together or not at all, and every index over
        # them is derived and rebuildable from this line.
        entry["memory"] = memory
    # The standing this month ENDED on, so re-reading a past page shows that
    # month's situation instead of today's. A snapshot rather than the state itself:
    # a chronicle records what the page looked like, and resolving panels later
    # would need the world pack that was in force then — a later pack edit would
    # silently rewrite history. Absent when the pack could not be loaded; the page
    # then falls back to the live panels.
    if pack is not None:
        try:
            entry["digest"] = gate_digest(pack.template.digest_categories, state)
            entry["panels"] = shape_panels(pack.template, state, pack.capability_packs)
        except Exception:  # noqa: BLE001
            # A month that narrated fine is not lost over a summary snapshot.
            pass
    store.append_turn(run_id, entry)
    result: dict[str, Any] = {"committed": True, "turn": turn}
    # Non-blocking corrections: a dropped memory block, and an always-on panel that
    # resolved blank (renamed field ids). The turn is committed either way. (A
    # choiceless non-ending turn is refused ABOVE, before commit, not warned here.)
    warnings: list[dict[str, Any]] = []
    for _drop in memory_drops:
        warnings.append(
            {
                "panel": "memory",
                "field": _drop["field"],
                "expected": _drop["expected"],
                "detail": _drop["detail"],
            }
        )
    # Salvaged enrichment: gains that named no field, and stray top-level args the
    # schema would once have refused the whole turn over.
    warnings.extend(gain_drops)
    warnings.extend(fateful_drops)
    for _note in review_notes:
        warnings.append({"field": "prose", "expected": "continuity", "detail": _note})
    for _key in args.get("_dropped_top_level") or []:
        warnings.append(
            {
                "field": _key,
                "expected": "a declared field of endless_advance_turn",
                "detail": (
                    f"Dropped the unknown top-level argument {_key!r}; the turn "
                    "committed without it."
                ),
            }
        )
    declared = any(k not in RESERVED_STATE_KEYS and k != "turn" for k in state)
    if pack is not None and declared:
        try:
            empties = always_panels_empty(pack.template, state)
            if empties:
                warnings.extend(empties)
                result["hint"] = (
                    "A panel below came out blank even though you declared state. "
                    "Declare each field by the exact id shown in `declareById`, "
                    "inside the `state` you pass here (at the top level, or nested "
                    "under `state.<panel>`) — a value under a renamed key or a "
                    "label does not reach the panel and shows as empty."
                )
        except Exception:  # noqa: BLE001
            pass  # a warning is a nicety; never let it disturb a committed turn
    if warnings:
        result["warnings"] = warnings
    return result


#: How many months one read returns when the narrator does not say.
#:
#: Inherited from the rolling-summary era, where turns beyond this many were folded
#: into an app-computed summary and pushed into every prompt. The summary is gone —
#: the narrator pages its own history from the newest end now — but the number kept
#: its meaning: about a year of months is what carries the texture of where a life
#: currently is, and anything older is something to go and look up rather than
#: something to be handed unasked.
RECENT_TURNS = 12

#: How many lore entries one read may surface. A theme-heavy turn can match many
#: keyword entries at once (measured: 9 full entries), which is the wholesale dump
#: the narrator's prompt forbids; the cap keeps only the most relevant few.
MAX_LORE = 4

#: The fields that let a narrator RECOGNISE a recall candidate it is already
#: holding. Everything else is body, which a held candidate does not re-send.
_RECALL_IDENTITY = ("id", "turn", "title")


def _pluck_paths(state: dict[str, Any], paths: list[str]) -> dict[str, Any]:
    """A nested dict holding only the leaves ``paths`` name, read from ``state``.

    Paths are the dotted form ``RunStore.leaf_diff_paths`` produces. A path that
    no longer resolves (a backend-retired leaf: present in the baseline, absent
    now) is skipped — its retirement was the narrator's own declared null, so
    there is nothing new to show it.
    """
    root: dict[str, Any] = {}
    for path in paths:
        parts = path.split(".")
        src: Any = state
        for part in parts:
            if isinstance(src, dict) and part in src:
                src = src[part]
            else:
                src = _PLUCK_MISS
                break
        if src is _PLUCK_MISS:
            continue
        dst = root
        for part in parts[:-1]:
            nxt = dst.setdefault(part, {})
            if not isinstance(nxt, dict):
                nxt = dst[part] = {}
            dst = nxt
        dst[parts[-1]] = src
    return root


#: Sentinel for a path that stopped resolving mid-walk (never a real state value).
_PLUCK_MISS = object()

#: Chronicle fields that exist for the PAGE, not for the narrator: the panels and
#: digest a past month ended on, snapshotted so re-reading it shows that month's
#: situation. Both are rendered from the state the same full read carries whole,
#: and measured on real lives they were most of a full read (185 KB of 226 KB at
#: the default depth), which pushed it past the harness's tool-output limit.
_PAGE_ONLY_FIELDS = ("panels", "digest")


def _narrator_month(entry: dict[str, Any]) -> dict[str, Any]:
    """A chronicle entry as the narrator re-reads it: the page snapshots left out.

    A choice's ``art`` goes too. It is the drawing the page shows on a weighty
    option, which the narrator made once and never needs to read back; on a real
    life it was 4 KB of a 12-month re-read. The month's ``memory`` keeps only the
    names and ids of what it remembered: each summary there retells the prose that
    is sent whole beside it, measured larger than the prose itself on two of four
    lives, and the graph still holds it for ``memoryEvents``.
    """
    month = {k: v for k, v in entry.items() if k not in _PAGE_ONLY_FIELDS}
    memory = month.get("memory")
    if isinstance(memory, dict):
        month["memory"] = _memory_names(int(entry.get("turn") or 0), memory)
    choices = month.get("choices")
    if isinstance(choices, list):
        # Only what was OFFERED: the label, and whether it was weighty. The id,
        # `effect` and `tint` are how the page drew a past button, which nothing
        # written now can use; the player's pick is the month's `action`.
        month["choices"] = [
            {k: v for k, v in c.items() if k in _PAST_CHOICE_FIELDS} if isinstance(c, dict) else c
            for c in choices
        ]
    return month


#: The parts of a past month's choice a re-read keeps.
_PAST_CHOICE_FIELDS = ("label", "fateful")


#: How many of the newest months in the window a full read gives as whole prose.
#: The rest of the window comes as `_month_summary` rows. Measured on four real
#: lives, twelve whole months were 11-24 KB of a 32-35 KB read; four whole months
#: plus eight summaries keep a year of reach at about half that.
FULL_MONTHS = 4

#: The size a full read is held under, in characters of the tool result. Owned by
#: `limits`, so any other read built for the narrator holds the same line; bound
#: here as a module name so `_fit_read` reads it at call time.
READ_CEILING = limits.READ_CEILING

#: How long a summary's one line, and its action, may run.
_LINE_CHARS = 160

#: How long one declared event may run in an older month's summary row.
_HAPPENED_CHARS = 220


def _clip(text: str, limit: int = _LINE_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _month_summary(entry: dict[str, Any]) -> dict[str, Any]:
    """An older month in a few lines, built by the app from what was committed.

    The turn, what the player did, the events the narrator marked that month, and
    the first line of its prose. The ids of the month's remembered events come
    along, so the narrator can ask for one in full with ``memoryEvents``.
    """
    turn = int(entry.get("turn") or 0)
    row: dict[str, Any] = {"turn": turn, "short": True}
    action = str(entry.get("action") or "").strip()
    if action:
        row["action"] = _clip(action)
    events = [_clip(str(e)) for e in entry.get("events") or [] if str(e).strip()]
    if events:
        row["events"] = events
    prose = str(entry.get("prose") or "").strip()
    if prose:
        first = prose.split("\n", 1)[0]
        row["line"] = _clip(first)
    memory = entry.get("memory")
    if isinstance(memory, dict):
        # What the month's declared events SAY, not only that they exist: a
        # restarted conversation reads this row instead of the prose, and a
        # one-line opening cannot carry "a boy gave you a stone".
        happened = []
        for ev in memory.get("events") or []:
            if not isinstance(ev, dict):
                continue
            title = " ".join(str(ev.get("title") or "").split())
            detail = " ".join(str(ev.get("summary") or "").split())
            line = f"{title}: {detail}" if title and detail and detail != title else title or detail
            if line:
                happened.append(_clip(line, _HAPPENED_CHARS))
        if happened:
            row["happened"] = happened[:3]
        ids = [
            memory_graph.event_id(turn, str(ev.get("key")))
            for ev in memory.get("events") or []
            if isinstance(ev, dict) and ev.get("key")
        ]
        if ids:
            row["eventIds"] = ids
    return row


def _memory_names(turn: int, memory: dict[str, Any]) -> dict[str, Any]:
    """A month's memory declaration reduced to what names each thing it holds."""
    named: dict[str, Any] = {}
    events = [
        {"id": memory_graph.event_id(turn, str(ev["key"])), "title": ev.get("title") or ""}
        for ev in memory.get("events") or []
        if isinstance(ev, dict) and ev.get("key")
    ]
    if events:
        named["events"] = events
    entities = [
        {"id": ent["id"], "name": ent.get("name") or ""}
        for ent in memory.get("entities") or []
        if isinstance(ent, dict) and ent.get("id")
    ]
    if entities:
        named["entities"] = entities
    return named


#: The fields of a world's Library row the narrator writes by. The rest of the row
#: (the shelf card's promise and possibilities, panel and pack counts, the
#: staleness and improvement markers) is for the Library page and was resent on
#: every full read for nothing.
_NARRATOR_WORLD_FIELDS = ("worldId", "title", "language", "lineage", "clockUnit", "styles")


def _narrator_world(row: dict[str, Any]) -> dict[str, Any]:
    """A world's summary row reduced to what narrating in it needs."""
    return {k: row[k] for k in _NARRATOR_WORLD_FIELDS if k in row}


def _flag_when_true(row: dict[str, Any], key: str) -> dict[str, Any]:
    """``row`` with boolean ``key`` kept only when true (a missing flag reads false)."""
    if row.get(key) is False:
        return {k: v for k, v in row.items() if k != key}
    return row


def _result_chars(out: dict[str, Any]) -> int:
    """The size of ``out`` as `call_tool` will send it."""
    return len(_encode({"ok": True, **out}))


#: How much of the newest month's prose a read over the ceiling keeps, from its
#: END: where the month left off is what the next month continues from.
_NEWEST_TAIL_CHARS = 2_000


def _person_mark(card: dict[str, Any]) -> str:
    """A people card's tag on the recall-sent record: its id and a body digest."""
    body = json.dumps(card, sort_keys=True, ensure_ascii=False)
    return f"person:{card['id']}:{hashlib.sha1(body.encode('utf-8')).hexdigest()[:12]}"


def _fit_read(
    out: dict[str, Any], lived: list[dict[str, Any]], delivered: list[str] | None = None
) -> None:
    """Hold the WHOLE read under `READ_CEILING`, cutting the least needed first.

    Measured on a real pod: cutting only the re-read months left full reads at
    28-30K characters on long lives, and an explicit ``includeProse`` or a small
    ``recentTurns`` pushed them to 33-45K, past the harness's 30,000-character
    cut. So every block counts, and the cuts run in this order, each only while
    the read is still over:

    1. ``rulebook`` (``includeProse``): the whole book never fits beside a read;
       chapters are asked for by id instead.
    2. The oldest re-read summaries, then the older whole months shortened to
       summaries (the newest stays whole for now).
    3. Past the opening: ``handToAgent`` and ``opening`` (their answers already
       live in the state).
    4. The lowest-ranked ``lore`` bodies (the entry stays, named, ``trimmed``),
       then the lowest-ranked ``memoryCandidates`` and ``people`` cards.
    5. The newest month's prose, kept from its end, then that month as a summary.

    Never cut: the state, the brief, the shape, the scenes, the voice, the
    fingerprint and the chapter list — what the month being written stands on.
    Everything cut is named in ``recentTrimmed``. A recall body cut here is taken
    off ``delivered`` so the conversation is not recorded as holding it.
    """
    if _result_chars(out) <= READ_CEILING:
        return
    sent = delivered if delivered is not None else []
    months: list[dict[str, Any]] = out.get("recentTurns") or []
    by_turn = {int(e.get("turn") or 0): e for e in lived}
    cut: dict[str, Any] = {}

    def report() -> None:
        out["recentTrimmed"] = {
            **cut,
            "note": (
                "Cut to fit the read: what is named here was left out or shortened. "
                "Ask for an event by id with `memoryEvents`, a chapter by id with "
                "`chapters`."
            ),
        }

    def over() -> bool:
        return _result_chars(out) > READ_CEILING

    def unsend(tag: str) -> None:
        while tag in sent:
            sent.remove(tag)

    report()  # counted while trimming, so the report itself fits too
    if "rulebook" in out:
        out.pop("rulebook")
        cut["rulebook"] = "dropped"
        report()
    while months and months[0].get("short") and over():
        cut.setdefault("dropped", []).append(int(months.pop(0).get("turn") or 0))
        report()
    while over():
        whole = [i for i, m in enumerate(months) if not m.get("short")]
        if len(whole) <= 1:
            break
        turn = int(months[whole[0]].get("turn") or 0)
        months[whole[0]] = _month_summary(by_turn[turn])
        cut.setdefault("shortened", []).append(turn)
        report()
    # Past the opening, what the world hands the narrator to OPEN with is spent:
    # its setting surfaces through `lore`, its grants and the player's answers are
    # in the state. Measured: a turn-2 read was 27.8K after every month was cut.
    if int(out.get("turn") or 0) >= 1:
        for key in ("handToAgent", "opening"):
            if over() and out.pop(key, None) is not None:
                if key == "handToAgent":
                    out.pop("handToAgentNote", None)
                cut[key] = "dropped"
                report()
    for row in reversed(out.get("lore") or []):
        if not over():
            break
        if "text" in row:
            row.pop("text")
            row["trimmed"] = True
            unsend(str(row.get("id") or ""))
            cut.setdefault("lore", []).append(row.get("id"))
            report()
    for key in ("memoryCandidates", "people"):
        rows = out.get(key) or []
        while rows and over():
            row = rows.pop()
            unsend(str(row.get("id") or "") if key == "memoryCandidates" else "")
            if key == "people" and not row.get("held") and row.get("id"):
                unsend(_person_mark(row))
            cut.setdefault(key, []).append(row.get("id"))
            report()
        if key in out and not rows:
            out.pop(key)
    newest = months[-1] if months else None
    if newest is not None and not newest.get("short") and over():
        prose = str(newest.get("prose") or "")
        if len(prose) > _NEWEST_TAIL_CHARS:
            newest["prose"] = "…" + prose[-_NEWEST_TAIL_CHARS:].lstrip()
            newest["proseClipped"] = True
            cut["newest"] = "clipped"
            report()
        if over():
            turn = int(newest.get("turn") or 0)
            months[-1] = _month_summary(by_turn.get(turn, newest))
            cut["newest"] = "shortened"
            report()
    if not cut:
        out.pop("recentTrimmed", None)


def _read_runtime(args: dict[str, Any]) -> dict[str, Any]:
    """What the narrator needs to know, pulled rather than pushed.

    The prompt used to carry all of this — state, recent turns, the anti-halo
    readings — which meant the narrator paid for every part of it on every turn
    whether the month needed it or not. It is reference material, not instruction,
    and reference material belongs behind a tool.

    ``since`` is a fingerprint from a previous call and is what makes a delta safe.
    A narrator that can still produce one still holds the state it named; a narrator
    whose context was compacted lost the fingerprint along with the state, asks with
    nothing, and receives everything. The app never has to guess whether the
    baseline survived, because the question answers itself.
    """
    run_id = args["runId"]
    store = _store()
    state = store.read_state(run_id)
    chronicle = store.read_chronicle(run_id)
    # Turn 0 is the app's own bridge record (design §9), not a narrated month:
    # the narrator learns of an inheritance through the SUMMARY below and the
    # graph, never by re-reading the raw record as if it were story.
    lived = [e for e in chronicle if int(e.get("turn") or 0) >= 1]
    recent = args.get("recentTurns", RECENT_TURNS)
    fingerprint = store.fingerprint(state)

    # Resolved here, ABOVE the lore block, because lore now respects it too: a
    # delta read (a baseline the narrator could only still name if its context
    # survived) means the continuous session already holds the world's standing
    # setting, so `always` lore rides only on a FULL read — the same rule the
    # recent months, restraint reading and table of contents already follow.
    since = str(args.get("since") or "")
    baseline = store.baseline_for(run_id, since) if since else None
    full_read = baseline is None

    # Recall material the narrator is already holding. A delta read is the narrator
    # CERTIFYING that its context survived (it could not otherwise name the
    # baseline), so every body delivered earlier in this conversation is still in
    # front of it and re-sending it buys nothing. On a full read it is holding
    # nothing, so everything goes in full and the record is replaced.
    held = set() if full_read else store.recall_sent(run_id)
    # Bodies actually delivered by THIS read, recorded once at the end.
    delivered: list[str] = []
    # Whole blocks left out because this conversation already holds them, named
    # so the narrator reads "as you were given it" rather than "absent".
    held_blocks: list[str] = []

    out: dict[str, Any] = {
        "runId": run_id,
        "turn": int(state.get("turn") or 0),
        # Hand this back as `since` next turn and only the changes come with it.
        "fingerprint": fingerprint,
    }

    def once(key: str, value: Any) -> None:
        """Send ``value`` under ``key`` unless this conversation holds that exact body.

        Rides the recall-sent record, so it inherits its two resets: a full read
        replaces the record (the narrator proved it holds nothing) and a rotation
        stamp invalidates it. The tag is the body's own content tag, so a block
        that CHANGED is a new tag and goes out whole.
        """
        tag = f"{key}:{RunStore.content_tag(value)}"
        if tag in held:
            held_blocks.append(key)
            return
        out[key] = value
        delivered.append(tag)

    # The scenes the narrator mounted, re-sent only when they changed (a player
    # answer, a mount, a dismissal) since this conversation last saw them.
    mounted = _scene_ledger(run_id).mounted()
    if mounted:
        once("scenes", mounted)
    else:
        out["scenes"] = mounted

    # Lorebook — keyword-triggered setting, complementing the state-gated chapters.
    # The world's reserve of background, surfaced only when a name/place/force it
    # names shows up in the recent months or the player's action this turn (matched
    # case-insensitively as substrings); `always` entries surface every turn. This
    # is the lighter, ST-lorebook-style companion to chapters: chapters gate on
    # STATE, lore on KEYWORDS.
    try:
        world_id = state.get("worldId")
        if isinstance(world_id, str) and world_id:
            worlds = _DATA / "worlds"
            language = state.get("language")
            lore_path = worlds / f"{world_id}.md"
            if isinstance(language, str) and language:
                variant = worlds / f"{world_id}.{language}.md"
                if variant.is_file():
                    lore_path = variant
            if lore_path.is_file():
                entries = read_world(lore_path.read_text(encoding="utf-8")).template.lore
                if entries:
                    pending = store.read_pending(run_id) or {}
                    action_low = str(pending.get("action") or "").lower()
                    prose_low = "\n".join(
                        str(e.get("prose") or "") for e in lived[-recent:]
                    ).lower()
                    # Rank what surfaces so the few we send are the most relevant:
                    # entries named in the player's ACTION first, then ones only in
                    # recent prose, then `always` entries (full reads only). Capped —
                    # dumping every keyword match (measured: 9 full entries on a
                    # theme-heavy turn) is exactly the "never dump it wholesale" the
                    # narrator's own prompt already forbids, so the cap enforces it
                    # instead of restating it in a per-turn note.
                    ranked: list[tuple[int, Any]] = []
                    for e in entries:
                        keys = [k.lower() for k in e.keys]
                        if action_low and any(k in action_low for k in keys):
                            ranked.append((0, e))
                        elif prose_low and any(k in prose_low for k in keys):
                            ranked.append((1, e))
                        elif e.always and full_read:
                            ranked.append((2, e))
                    ranked.sort(key=lambda t: t[0])
                    # A held entry still SURFACES — the keyword matched, so this
                    # month is about it and the narrator should know that — but its
                    # body is omitted and named as held instead. The world's standing
                    # setting does not change, so the text it received earlier in
                    # this conversation is still the current text.
                    matched = []
                    for _, e in ranked[:MAX_LORE]:
                        row: dict[str, Any] = {"id": e.id}
                        if e.name:
                            row["name"] = e.name
                        if e.id in held:
                            row["held"] = True
                        else:
                            row["text"] = e.text
                            delivered.append(e.id)
                        matched.append(row)
                    if matched:
                        out["lore"] = matched
    except Exception:  # noqa: BLE001
        pass  # lore is an enrichment; a failure here must never break a runtime read

    # The world's memory, recalled — never pushed whole (design §7.1). The
    # system offers a handful of old events scored by deterministic rules; the
    # narrator decides whether any of them naturally comes due this turn. Using
    # one means declaring `echoes` on the new event in the commit — mentioning
    # it in prose alone creates nothing.
    graph = memory_graph.build_index(chronicle)
    if graph["events"]:
        pending = store.read_pending(run_id) or {}
        candidates = memory_graph.recall_candidates(
            graph,
            turn=int(state.get("turn") or 0) + 1,
            action=str(pending.get("action") or ""),
        )
        if candidates:
            # Drop the internal scoring fields (`reasons`, `lastEchoedTurn`): they
            # exist for the recall ranking, not for the narrator, which acts on the
            # event's id/title/summary. The "declare echoes when you use one" rule
            # lives in the endless_advance_turn tool description, so no per-turn
            # memoryNote is needed.
            #
            # A held candidate keeps the fields the narrator needs to RECOGNISE it
            # (`id`, `turn`, `title`) and loses the body it already has. A committed
            # event is immutable, so the summary it received earlier in this
            # conversation is still the whole truth about that month — which is why
            # omitting it costs nothing, while re-sending it cost a measured 43
            # deliveries of one event on a single life.
            rows: list[dict[str, Any]] = []
            for c in candidates:
                if not isinstance(c, dict):
                    continue
                cid = str(c.get("id") or "")
                if cid and cid in held:
                    row = {k: c[k] for k in _RECALL_IDENTITY if k in c}
                    row["held"] = True
                else:
                    row = {k: v for k, v in c.items() if k not in ("reasons", "lastEchoedTurn")}
                    if cid:
                        delivered.append(cid)
                rows.append(row)
            out["memoryCandidates"] = rows
    # The standing facts of the life, on EVERY read (full and delta). Each is small,
    # and a delta read cannot be trusted to still hold them: a gift from twenty
    # turns ago was forgotten and "found" again as someone else's.
    carried = memory_graph.holdings_view(graph)
    if carried:
        out["holding"] = carried
    standing = memory_graph.commitments_view(graph)
    if standing:
        out["standing"] = standing
    open_threads = memory_graph.threads_view(graph)
    if open_threads:
        out["openThreads"] = open_threads
    if graph.get("aim"):
        out["chapterAim"] = graph["aim"]["text"]
    # The people this month is about: how each stands with the protagonist and
    # when they were last seen, plus one offstage person still tied to them.
    # A card's identity in the recall-sent record includes a digest of its body,
    # so an UNCHANGED card is named as held, and one whose standing moved is sent
    # again in full — the narrator never trusts a stale stance.
    if graph["entities"]:
        pending = store.read_pending(run_id) or {}
        cards = memory_graph.people_cards(
            graph,
            turn=int(state.get("turn") or 0) + 1,
            action=str(pending.get("action") or ""),
        )
        rows = []
        for card in cards:
            mark = _person_mark(card)
            if mark in held:
                row = {"id": card["id"], "name": card["name"], "held": True}
                if card.get("offstage"):
                    row["offstage"] = True
            else:
                row = card
                delivered.append(mark)
            rows.append(row)
        if rows:
            out["people"] = rows
    # The person this life is told in: the player's pick at birth, a reserved key
    # the narrator cannot change. Sent on every read, delta included, because it
    # is the one line that keeps a narrator from drifting between "you", "I" and
    # "he" — a drift live lives showed within three turns. A life born before the
    # pick existed reads the stable default.
    voice = voice_of(state)
    lang = state.get("language")
    out["voice"] = voice
    out["voiceRule"] = Content(lang if isinstance(lang, str) else "en")(f"voice.{voice}")

    # The app's own lines for the month being asked — the player's style, page
    # length, art switch, a close request — recorded in the in-flight record by the
    # turn loop (``turn.turn_notes``) instead of being written into the user
    # message. Only the record for the NEXT month counts: a stale one from an
    # older attempt says nothing about this one. Sent once per conversation while
    # unchanged; a changed setting is a new tag and goes out again.
    asked = store.read_pending(run_id) or {}
    notes = asked.get("notes")
    if (
        int(asked.get("turn") or 0) == int(state.get("turn") or 0) + 1
        and isinstance(notes, list)
        and notes
    ):
        once("thisTurn", [str(n) for n in notes])

    wanted_events = args.get("memoryEvents") or []
    if wanted_events:
        out["memoryEvents"] = memory_graph.event_neighbourhood(
            graph, [str(e) for e in wanted_events]
        )

    if baseline is not None:
        delta = store.diff(baseline, state)
        prov_turn, prov_paths = store.provenance(run_id)
        # Provenance is trusted only when it describes THIS state's commit: an
        # older record would suppress amendments the narrator has never seen.
        # Without trustworthy provenance the whole changed panel is sent — the
        # fail-safe direction is more data, never a silently missing fact.
        if prov_paths and prov_turn == int(state.get("turn") or 0):
            prov = set(prov_paths)
            changed_leaves = store.leaf_diff_paths(baseline, state)
            computed = [p for p in changed_leaves if p in prov and p != "turn"]
            out["changed"] = _pluck_paths(state, computed)
            # Panels the narrator changed by its OWN declaration: named, not
            # re-sent. It wrote those words this turn; within a surviving session
            # (which a resolvable baseline proves) it still holds them, and
            # echoing them back was the bulk of a delta on a real life.
            out["yours"] = sorted(
                {p.split(".", 1)[0] for p in changed_leaves if p not in prov and p != "turn"}
            )
        else:
            out["changed"] = delta["changed"]
        # Named rather than sent. "The rest is as it was" is only a sentence the
        # narrator can trust because it named the state that "was" refers to.
        out["unchanged"] = delta["same"]
        out["gone"] = delta["gone"]
        out["basedOn"] = since
    else:
        out["state"] = state
        if int(state.get("turn") or 0) >= 1:
            # A full read is a baseline too: the fingerprint above names exactly
            # the state just sent. Said here because a fresh conversation (an idle
            # or budget rotation) reads in full every time, and narrators measured
            # in that position re-declared the whole state — 20-24 KB of output
            # per turn where a patch was 0.4-3.6 KB.
            lang_patch = state.get("language")
            out["commitWith"] = Content(lang_patch if isinstance(lang_patch, str) else "en")(
                "read.patch", fingerprint=fingerprint
            )
        if since:
            # Said out loud: a narrator that asked for a delta and got a snapshot
            # should know its baseline was not recognised, not quietly assume the
            # world reset.
            out["note"] = "baseline unknown; full state returned"

    # The narrator's session is ONE continuous conversation across a life's turns,
    # so on a delta read — one that carried a baseline it could only still name if
    # its context survived — it already holds every month it wrote. Re-sending the
    # recent chronicle there pays, every turn, for prose the narrator has in front
    # of it. So the recent months ride only on a FULL snapshot: the same missing
    # baseline that means "this narrator was compacted and needs re-anchoring" (and
    # the life's first read). An explicit recentTurns request is always honoured —
    # that is how the narrator deliberately pages back through older history.
    # ``recentTurns`` used to have an escape hatch — an explicit request was always
    # honoured, on the theory that it was how a narrator deliberately paged back
    # through older history. Measured on a real life, that hatch was the whole
    # behaviour: the narrator supplied the parameter on 48 calls and every one asked
    # for the TAIL (1, 2, 3 or 5), never once for anything older. A gate keyed on a
    # parameter's ABSENCE is dead the moment the model helpfully fills it in, and this
    # one was. So the certification is now the only rule: a narrator that can name its
    # baseline is holding the months it wrote and gets none of them back. Reaching one
    # specific old month already has its own door in ``memoryEvents``, which asks by
    # id instead of by depth.
    #
    # Only the newest `FULL_MONTHS` come back whole. The older months of the window
    # come as app-built summaries, so a full read still reaches a year back at a
    # fraction of the size; `_fit_read` cuts the window further, oldest first,
    # if the read would still not fit under the harness's tool-result limit.
    if full_read:
        window = lived[-recent:] if recent else []
        cut = max(0, len(window) - FULL_MONTHS)
        whole = [_narrator_month(e) for e in window[cut:]]
        # The choices a month offered matter only on the newest one, which the
        # player is answering now. On an older month the player already chose:
        # its `action` says what they did, and the options they passed over were
        # about 300-550 characters a month on the live lives.
        for month in whole[:-1]:
            month.pop("choices", None)
        out["recentTurns"] = [_month_summary(e) for e in window[:cut]] + whole
    else:
        out["recentTurns"] = []
    # The app's own readings of its recent behaviour (R7). A measurement, not an
    # instruction — which is exactly why it belongs in a tool result and not in the
    # imperative part of a prompt.
    #
    # Gated like the recent months, and for the same reason: this reading exists to
    # remind a narrator of generosity it might have FORGOTTEN, but on a continuous
    # session it has forgotten nothing — every month it wrote is still in front of
    # it. So the reading rides only on a FULL read, which is precisely the moment a
    # narrator lost that context (a compaction, or the first turn) and genuinely
    # needs reminding. On a delta read it is omitted rather than recomputed and
    # re-pushed every turn.
    if baseline is None:
        out["restraint"] = {
            "density": event_density(lived),
            "attribution": attribution(lived),
            # The same readings as a sentence, in the world's own language. Kept
            # because a narrator acts on "you have handed this life three windfalls
            # in six months" and merely notices `{"perTurn": 3.0}`.
            "note": compose_restraint(lived, state.get("language") or "en"),
        }
        # What the last life left to this one (design §9): names and one-line
        # summaries, stamped by the bridge — never the ancestor's graph, whose
        # run id is not even in this payload. Rides only on a full read, like
        # everything else a continuous session already holds.
        from legacy import narrator_summary

        inherited = narrator_summary(graph, str(state.get("language") or "en"))
        if inherited is not None:
            out["legacy"] = inherited

    world_id = state.get("worldId")
    if isinstance(world_id, str) and world_id:
        # A run is bound to one language for its whole life; its variant file
        # (``<id>.<lang>.md``) is the rulebook the narrator reads, falling back to
        # the base ``<id>.md`` when the run is in the world's primary language.
        worlds = _DATA / "worlds"
        language = state.get("language")
        path = worlds / f"{world_id}.md"
        if isinstance(language, str) and language:
            variant = worlds / f"{world_id}.{language}.md"
            if variant.is_file():
                path = variant
        if path.is_file():
            pack = read_world(path.read_text(encoding="utf-8"))
            clock = continuity.elapsed_view(int(state.get("turn") or 0), pack.template.clock_unit)
            if clock:
                out["elapsed"] = clock
            if baseline is None:
                habits = continuity.pacing_notes(chronicle)
                if habits:
                    out["habits"] = habits
            # Static per pack, so once per conversation: a delta read names it as
            # held. A pack edited mid-life is a new tag and goes out again.
            once("world", _narrator_world(summarize(pack)))
            # The growth reading needs the world's own gain names, which only
            # the pack knows — so the restraint note is completed here, once the
            # pack is read, on the same full reads that carry it.
            restraint = out.get("restraint")
            if isinstance(restraint, dict):
                counted = [row["field"] for row in gain_fields(pack.template)]
                if counted:
                    restraint["growth"] = growth_quiet(lived, counted)
                    restraint["note"] = compose_restraint(
                        lived, state.get("language") or "en", gain_fields=counted
                    )
            # The brief and the shape: this is the ONLY place they reach the
            # narrator, since no user message carries them. Once per conversation,
            # on the recall-sent record: a full read resets that record, so it
            # always carries both; a delta read names them in `held` when this
            # conversation already has them. A delta read in a conversation that
            # never got them (a rotation stamp or a rebuilt slot emptied the
            # record, but a replayed transcript left the narrator a fingerprint)
            # still gets them, so no conversation writes before its rules arrive.
            once("brief", brief(pack.template))
            once("shape", declaration_shape(pack.template))
            # The table of contents, but not on every turn.
            #
            # A narrator cannot ask for a chapter it was never told exists, so the
            # contents has to reach it — but the contents is static per world and
            # measured on the flagship it is about a fifth of the book, which means
            # sending it every turn costs more than the book did by the fifth turn.
            #
            # So: with a full snapshot it comes whole, and with a delta only the
            # chapters the world has just opened come with it. Same rule as the state,
            # and self-healing for the same reason — a narrator that lost its baseline
            # gets no delta and therefore gets the contents again.
            if baseline is None:
                out["chapters"] = [
                    _flag_when_true(row, "brief") for row in contents(pack.template, state)
                ]
                # A fresh pull is what the opening turn makes, and what a compacted
                # narrator falls back to. It carries everything that used to be
                # pushed into the opening prompt, so that prompt can be just the run
                # id: the world's always-open rules, how to record state, and the
                # opening groups — including which the world settles rather than the
                # player, the anti-halo signal that must not be lost (R7). The brief
                # and the shape ride just above, once per conversation.
                #
                # The opening groups AND the player's own answer to each — the
                # value is what the narrator must honour (the chosen sex, race,
                # name…). Listing only the questions here, with the answers buried
                # in state.opening, is why a choice like sex went unhonoured. A
                # blank/world-decided group carries no value; the narrator settles
                # those itself.
                #
                # Past the first page the questions are settled. Only the answers
                # still bind, so only answered groups come, without `worldDecides`;
                # a world-settled group the narrator already settled lives on in
                # the state and the prose it wrote.
                first_page = int(state.get("turn") or 0) == 0
                answers = state.get("opening")
                answers = answers if isinstance(answers, dict) else {}
                opening_out: list[dict[str, Any]] = []
                for g in pack.template.opening:
                    entry: dict[str, Any] = {"id": g.id, "label": g.label}
                    # Sent only when true: most groups are the player's, and the
                    # read's description says a missing flag is false.
                    if first_page and g.random:
                        entry["worldDecides"] = True
                    val = answers.get(g.id)
                    if isinstance(val, (str, int, float)) and str(val).strip():
                        entry["value"] = str(val)
                    elif not first_page:
                        continue
                    opening_out.append(entry)
                out["opening"] = opening_out
                # What the world hands the narrator at the opening: the lore/systems/
                # roles it named in `handToAgent`. Turn 1 has no prior prose for
                # keyword injection to match, so this is how the opening's setting and
                # mechanics reach the narrator; a chosen role's grants seed the state.
                # Only on the first page (design world-as-data §3.4): later pages
                # have prose for `lore` to match, and the grants are in the state.
                # On the live lives it was 1.0-2.7K of every later full read.
                handoff = _resolve_handoff(pack.template) if first_page else None
                if handoff:
                    out["handToAgent"] = handoff
                    out["handToAgentNote"] = (
                        "This world's opening setting, app-run systems and starting "
                        "roles: weave the setting in as it matters, and honour a taken "
                        "role's grants in the state you declare."
                    )
            else:
                newly = opened_since(pack.template, baseline, state)
                if newly:
                    out["chaptersOpened"] = newly

            # Bodies only when named. `includeProse` still means the whole book, for
            # a world that declared no chapters and for a caller that genuinely wants
            # all of it.
            wanted = args.get("chapters") or []
            if wanted:
                got: dict[str, str] = {}
                refused: list[dict[str, str]] = []
                for cid in wanted:
                    try:
                        got[str(cid)] = read_chapter(pack.template, state, str(cid))
                    except ChapterError as exc:
                        # Refused with a reason, never silently omitted: a chapter
                        # that vanishes from the answer reads as a world with nothing
                        # to say on the subject.
                        refused.append({"id": exc.chapter_id, "reason": exc.reason})
                out["chapterText"] = got
                if refused:
                    out["chaptersRefused"] = refused
            if args.get("includeProse"):
                out["rulebook"] = pack.prose

    # Recorded so the app can see whether the narrator actually looked before it
    # narrated. Not enforced yet, on purpose: refusing a commit from a narrator that
    # skipped this would be a hard stop on a live life, and the honest order is to
    # measure the behaviour first and enforce once it is known.
    if held_blocks:
        out["held"] = held_blocks
    # Every read, delta included: a delta read carries no months, but it can carry
    # a whole rulebook, chapter bodies and recall bodies.
    _fit_read(out, lived, delivered)
    # Written LAST, so it records what this read actually put in front of the
    # narrator (recall bodies and whole blocks alike) rather than what was merely
    # selected. A full read replaces the set: the narrator has just proved it is
    # holding nothing.
    store.mark_recall_sent(run_id, delivered, reset=full_read)

    store.note_runtime_read(run_id, turn=int(state.get("turn") or 0) + 1)
    return out


def _probe_state(run_id: str) -> dict[str, Any]:
    """Run state for a compile-probe, best-effort. A scene binds against state, so
    the probe wants it, but a scene mounts whether or not state is readable — an
    unreadable state just means binds fall back to literals."""
    try:
        return _store().read_state(run_id) or {}
    except Exception:  # noqa: BLE001
        return {}


def _mount_scene(args: dict[str, Any]) -> dict[str, Any]:
    ledger = _scene_ledger(args["runId"])
    ledger.mount(
        args["sceneId"],
        args["spec"],
        asks=bool(args.get("asks")),
        region=str(args.get("region") or ""),
        label=str(args.get("label") or ""),
    )
    # A compile-probe of the STORED (normalized) spec, so the narrator learns which
    # elements will not render — the scene still mounts regardless, and this never
    # raises. The mount identity is NOT returned: a narrator holding it could forge
    # an answer to the question it just asked.
    sid = slugify_scene_id(args["sceneId"])
    warnings = scene_warnings(sid, ledger.spec(sid), _probe_state(args["runId"]))
    return {"mounted": sid, **({"warnings": warnings} if warnings else {})}


def _update_scene(args: dict[str, Any]) -> dict[str, Any]:
    ledger = _scene_ledger(args["runId"])
    ledger.update(args["sceneId"], args["spec"])
    sid = slugify_scene_id(args["sceneId"])
    warnings = scene_warnings(sid, ledger.spec(sid), _probe_state(args["runId"]))
    return {"updated": sid, **({"warnings": warnings} if warnings else {})}


def _await_scene(args: dict[str, Any]) -> dict[str, Any]:
    """Never blocks.

    A blocking wait would hold a turn open against a person who may have walked
    away, and the turn loop's own timeout would then kill the narration rather
    than the wait. So this reports whether an answer is there yet and lets the
    narrator decide.
    """
    ledger = _scene_ledger(args["runId"])
    answer = ledger.answer(args["sceneId"])
    if answer is None:
        return {"answered": False, "sceneId": args["sceneId"]}
    return {"answered": True, "sceneId": args["sceneId"], "answer": answer}


def _dismiss_scene(args: dict[str, Any]) -> dict[str, Any]:
    ledger = _scene_ledger(args["runId"])
    ledger.dismiss(args["sceneId"])
    return {"dismissed": args["sceneId"]}


def _paint_backdrop(args: dict[str, Any]) -> dict[str, Any]:
    """Record the narrator's brief; the backend spawns the illustrator to draw it.

    Bound to the turn the narrator is writing (the in-flight page), so the art the
    illustrator commits lands on the right page even though it arrives a beat later.

    This is also where the player's art settings are ENFORCED, because every brief
    passes through exactly here:

    - ``backdrops`` off: the brief is acknowledged and dropped — nothing is queued,
      no illustrator runs, and the page never enters a "painting" wait. The answer
      tells the narrator plainly so it stops spending the call.
    - ``sparse`` cadence: a new brief within ``SPARSE_GAP_TURNS`` turns of the last
      committed art is declined and the current backdrop stays. A replacement brief
      for a page whose art is ALREADY pending passes — that is recovery, not a new
      spend.
    - style allowlist: a disabled style is rewritten to the player's preferred
      enabled one before the brief is stored, so the illustrator only ever reads
      briefs it is allowed to paint.
    """
    run_id = args["runId"]
    turn = _backdrop_turn(run_id)
    cfg = read_settings(_DATA)
    if not cfg["backdrops"]:
        BackdropTimeline(_DATA, run_id).mark(turn, "declined:art-off")
        return {
            "backdrop": "off",
            "turn": turn,
            "note": (
                "the player has turned page art off in the app settings; no image "
                "will be drawn. Skip endless_paint_backdrop for the rest of this life."
            ),
        }
    if _backdrop_store(run_id).exact(turn) is not None:
        # The page already has its art. A request stored now would never be
        # serviced (recovery starts only for a page with no exact art) yet would
        # still read as "painting" — the late-illustrator race: recovery asks the
        # narrator to repair, the illustrator commits a beat later, and the
        # narrator's replacement brief re-opens a page that is already finished.
        BackdropTimeline(_DATA, run_id).mark(turn, "declined:already-painted")
        return {
            "backdrop": "kept",
            "turn": turn,
            "note": "this page already has its art; continue without another brief.",
        }
    live = _store().read_backdrop_request(run_id)
    if (
        live
        and int(live.get("turn") or 0) == turn
        and int(live.get("attempts") or 0) > 0
        and not live.get("fallbackAllowed")
    ):
        # The illustrator starts as soon as a brief lands, so a second brief in
        # the same turn would either be ignored by the illustrator already
        # painting the first or start a second one racing it for the same page.
        # The first brief stands; a recovery re-brief (fallbackAllowed) still
        # replaces it.
        BackdropTimeline(_DATA, run_id).mark(turn, "declined:already-painting")
        return {
            "backdrop": "queued",
            "turn": turn,
            "note": (
                "this page's art is already being painted from your first brief; "
                "continue the turn without another one."
            ),
        }
    brief = rewrite_brief_style(str(args["brief"]), cfg["styles"], preferred_style(cfg["styles"]))
    if cfg["backdropCadence"] == "sparse":
        pending = _store().read_backdrop_request(run_id)
        replacing = bool(pending and int(pending.get("turn") or 0) == turn)
        last = _backdrop_store(run_id).latest_turn()
        if not replacing and last is not None and turn - last < SPARSE_GAP_TURNS:
            BackdropTimeline(_DATA, run_id).mark(turn, "declined:cadence")
            return {
                "backdrop": "kept",
                "turn": turn,
                "note": (
                    "the player chose sparse page art: the current backdrop stays "
                    f"for now (a new one is accepted after turn {last + SPARSE_GAP_TURNS}). "
                    "Continue the turn without art."
                ),
            }
    _store().request_backdrop(
        run_id, turn=turn, brief=brief, pending_at=_writing_attempt(run_id, turn)
    )
    BackdropTimeline(_DATA, run_id).mark(turn, "requested", lane=brief_lane(brief))
    return {"backdrop": "queued", "turn": turn}


def _trace_store(run_id: str) -> TraceStore:
    """Server-side traced underlays; fragments never enter the model's context."""
    return TraceStore(_DATA, run_id)


def _candidate_store(run_id: str) -> CandidateStore:
    """Server-side traced reference candidates awaiting the Illustrator's pick."""
    return CandidateStore(_DATA, run_id)


def _render_trace_previews(run_id: str, tag: str, desktop: str, mobile: str) -> dict[str, str]:
    """Render safe desktop+mobile PNG thumbnails for one underlay; return their paths."""
    from backdrop import _render_svg_thumbnail

    preview_dir = _DATA / "runs" / run_id / "backdrop-previews"
    previews: dict[str, str] = {}
    for label, fragment in (("desktop", desktop), ("mobile", mobile)):
        vw, vh, w, h = (800, 600, 400, 300) if label == "desktop" else (450, 900, 150, 300)
        doc = (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vw} {vh}">'
            f'<rect width="{vw}" height="{vh}" fill="#0b0e17"/>{fragment}</svg>'
        )
        path = preview_dir / f"backdrop-preview-trace-{tag}-{label}.png"
        _render_svg_thumbnail(doc, path, w, h)
        previews[label] = str(path.resolve())
    return previews


def _require_scene_underlay(run_id: str, turn: int, request: dict[str, Any]) -> None:
    """A brief that asked for a SCENE must have gone through the trace tool.

    Nothing used to check this. `_apply_underlay` requires the `etr-underlay`
    placeholder only when a trace record EXISTS, so an Illustrator that skipped
    `endless_trace_reference` entirely and hand-drew the page committed cleanly and
    was stored as an ordinary motif — no underlay, no receipt, no trace of the
    intent. A real page did exactly that, and afterwards nothing could tell whether
    the narrator had asked for a motif or the scene lane had been quietly abandoned,
    because the brief is cleared the moment art commits.

    A base underlay satisfies this: the gate is "the lane ran", not "a photograph was
    found". The refusal names the one call that fixes it, and it fires at draft time
    as well as commit so the Illustrator learns before it renders previews.

    A brief that declares a painterly STYLE (watercolor/oil/minimal) opts OUT of the
    trace pipeline by design: the scene is hand-drawn in that style, so requiring a
    trace record would force a search the narrator explicitly routed around. Only the
    ``photo`` style — and the historical style-less scene brief, which keeps its old
    meaning — must run the trace lane.
    """
    if str(request.get("lane") or "") != "scene":
        return
    if str(request.get("style") or "") in {"watercolor", "oil", "minimal"}:
        return
    if isinstance(_trace_store(run_id).load(turn), dict):
        return
    raise BackdropError(
        "this brief declared LANE: scene, so the page must be built on a traced "
        "underlay: call endless_trace_reference first (then endless_select_reference "
        'if it offers candidates) and put one <g id="etr-underlay"/> in each SVG. '
        "If the search finds nothing it hands you a procedural base, which also "
        "satisfies this — what is refused is skipping the lane silently."
    )


def _apply_underlay(run_id: str, turn: int, svg: str, variant: str) -> str:
    """Splice a stored underlay, failing closed when a traced scene omits it."""
    trace = _trace_store(run_id).load(turn)
    if isinstance(trace, dict):
        fragment = trace.get(variant)
        if not isinstance(fragment, str) or not fragment:
            raise BackdropError(f"the stored trace has no {variant} underlay")
        return compose_with_underlay(svg, fragment, require_placeholder=True)
    return compose_with_underlay(svg, None)


#: The degradation shared by every TERMINAL scene miss — no photograph exists, or none
#: can be traced here. Both leave the same page to draw, so they must not drift apart:
#: the base is a tonal ground and the Illustrator still owes a real scene above it.
_HAND_DRAWN_GROUND = (
    "The procedural tonal base is NOT the finished image; it is a tonal GROUND. Put "
    'one <g id="etr-underlay"/> in each SVG for that ground, then author a real '
    "hand-drawn scene above it — architecture, light, and evidence composed with the "
    "same care as any scene, never a few bars over bare tone. Paint it in a painterly "
    "style (watercolor suits most scenes; read that style's skill file if your task "
    "names one) and take it through the full review pass before committing. Do not "
    "settle for the bare base."
)


def _base_underlay_next(search: dict[str, Any]) -> str:
    """What to tell the Illustrator when the lane produced a procedural base.

    A base underlay used to be reported as a finished outcome — "here is a tonal
    base, compose over it" — which left no way back even when the search had failed
    for a reason the Illustrator could fix in one call. The reasons need different
    answers, so this branches on the audit rather than saying one thing:

    - ``no-candidates``: the search is SPENT — the forced single-keyword retry (see
      _trace_reference) already ran and still found nothing, so no free-license
      photograph exists for this page. The base is a tonal GROUND, not the finished
      image: the Illustrator authors a real hand-drawn scene over it, with the full
      review pass. This is the intended degradation; committing the bare base is only
      the timeout safety net (commit_underlay_only), never the instruction here.
    - ``tracer-unavailable``: references WERE found and this host cannot trace any of
      them. Terminal for the same reason and answered the same way — a hand-drawn
      scene — because no query and no later turn can install a missing dependency. It
      gets its own lead sentence so nobody reading the page hunts for a photograph
      that was there all along.
    - ``search-failed``: the archive did not answer. Retrying the SAME query is the
      right move here, and rewording would be superstition.
    - ``fetch-failed`` / no query: nothing to retry — compose over the base.
    """
    reason = str(search.get("reason") or "")
    tail = (
        ' Put one <g id="etr-underlay"/> in each SVG with no other marks and commit '
        "that — the base alone is a finished backdrop. Add a few sparse marks only if "
        "they clearly help; never paint a full scene from scratch over it."
    )
    if reason == "no-candidates":
        return (
            "no free-license photograph exists for this page — the search is spent "
            "(only the narrow CC0/public-domain slice is searched, so many subjects "
            "have no usable photo even when the open web does). " + _HAND_DRAWN_GROUND
        )
    if reason == "no-fit":
        return (
            "you declined every traced photograph because none shows this page's "
            "place, so no photo is in play and none will be searched again. " + _HAND_DRAWN_GROUND
        )
    if reason == "tracer-unavailable":
        return (
            "references were found for this page but this host cannot trace a "
            "photograph at all — the tracer is not installed, so no query and no "
            "retry can produce an underlay here. " + _HAND_DRAWN_GROUND
        )
    if reason == "photo-off":
        return (
            "the player disabled the photo-trace pipeline in the app settings, so no "
            "archive was searched. The procedural tonal base is a GROUND, not the "
            'finished image: put one <g id="etr-underlay"/> in each SVG for it, then '
            "author a real hand-drawn scene above it in a painterly style (watercolor "
            "suits most scenes; read that style's skill file if your task names one) "
            "and take it through the full review pass before committing."
        )
    if reason == "search-failed":
        return (
            "the image archive did not answer (a network error or a rate limit), so "
            "a procedural tonal base is ready. This says nothing about your query: "
            "call endless_trace_reference once more with the SAME words before "
            "changing them." + tail
        )
    return (
        "no usable photographic reference exists for this page, so a quiet "
        "procedural tonal base is active." + tail
    )


#: How many times a SCENE miss is handed back to the illustrator to retry with a
#: better single keyword before the lane settles for a procedural base. One forced
#: retry: the common failure is a multi-word subject that misses the narrow
#: free-license slice while its head noun hits, and one re-search fixes it. A
#: second miss settles rather than wedging the page.
_TRACE_RETRY_CAP = 1

#: A transient fetch failure or a rate-limit (429) on the image host can fail EVERY
#: candidate even though the search FOUND them, and a backdrop is never re-fetched on
#: a later turn — so a one-second blip would cost that page its photo permanently.
#: When the search returned candidates but none traced, the fetch/trace pass is
#: repeated up to this many times (total, including the first) with a short backoff —
#: the search itself is not repeated — before settling for the procedural base.
_FETCH_RETRY_ATTEMPTS = 2
_FETCH_RETRY_BACKOFF_SECS = 0.75


def _trace_reference(args: dict[str, Any]) -> dict[str, Any]:
    """Trace the top reference candidates for the Illustrator to choose among.

    The *photo* lane (default) searches Openverse then Wikimedia Commons; the *art*
    lane searches the Met then the (key-gated) Smithsonian. Up to
    TRACE_CANDIDATE_COUNT references are traced and stashed server-side; the
    Illustrator reads the per-candidate previews and calls endless_select_reference
    to pick the most fitting one. When no photo matches, a single procedural tonal
    base is set active directly — there is nothing to choose.
    """
    run_id = args["runId"]
    turn = int(args["turn"])
    request = _store().read_backdrop_request(run_id)
    if not request or int(request.get("turn") or 0) != turn:
        raise BackdropError("no backdrop is waiting for this run and turn")
    brief_id = str(args.get("briefId") or "")
    _require_wanted_page(run_id, turn, brief_id)
    # 0.65, not 0.5: the fragment sits over a dark sky, so opacity is a
    # brightness dial for the whole composition — at 0.5 every traced tone is
    # pulled halfway to near-black and pages read darker than intended.
    opacity = float(args.get("opacity", 0.65))
    ramp = args.get("ramp")
    query = (args.get("query") or "").strip()
    lane = str(args.get("source", "photo"))
    if lane not in {"photo", "art"}:
        raise BackdropError("a trace source must be 'photo' or 'art'")
    desktop_focal = (
        float(args.get("desktopFocalX", 0.5)),
        float(args.get("desktopFocalY", 0.5)),
    )
    mobile_focal = (
        float(args.get("mobileFocalX", 0.5)),
        float(args.get("mobileFocalY", 0.5)),
    )

    traced: list[dict[str, Any]] = []
    search_audit: dict[str, Any] = {"reason": "no-query", "matched": "", "attempts": []}
    # The player can disable the traced-reference pipeline entirely (settings
    # ``styles`` without "photo"). Briefs are rewritten to a painterly style before
    # the illustrator reads them, so this path is a defensive belt for an
    # illustrator that reached the tool anyway: no archive is contacted, no photo is
    # fetched, and the answer routes it to the hand-drawn path the settings chose.
    if query and "photo" not in read_settings(_DATA)["styles"]:
        query = ""
        search_audit = {"reason": "photo-off", "matched": "", "attempts": []}
    if query:
        candidates, search_audit = search_candidates(query, lane, misses=MissCache(_DATA))
        # Candidates existed but the fetch/trace can transiently fail every one (a
        # network blip or a 429 on the image host). Retry the fetch pass a bounded
        # number of times with a short backoff — the search is not repeated — before
        # settling for the base. The happy path breaks on the first success and the
        # backoff sleep never runs.
        tracer_missing = ""
        for fetch_attempt in range(_FETCH_RETRY_ATTEMPTS):
            for candidate in candidates:
                try:
                    photo = fetch_photo(candidate["url"])
                    desktop = build_underlay_fragment_bounded(
                        photo,
                        view=(800, 600),
                        ramp=ramp,
                        opacity=opacity,
                        focal=desktop_focal,
                    )
                    mobile = build_underlay_fragment_bounded(
                        photo,
                        view=(450, 900),
                        ramp=ramp,
                        opacity=opacity,
                        focal=mobile_focal,
                    )
                except TracerUnavailable as exc:
                    # Nothing about this photograph: the tracer is absent, so every
                    # remaining candidate fails identically. Trying the next one — or
                    # the whole pass again — buys nothing but a slower page. Caught
                    # before BackdropError because it is a subclass of it.
                    tracer_missing = str(exc)
                    break
                except BackdropError:
                    continue
                traced.append(
                    {
                        "desktop": desktop,
                        "mobile": mobile,
                        "source": {k: candidate[k] for k in ("title", "pageUrl", "license")},
                    }
                )
                if len(traced) >= TRACE_CANDIDATE_COUNT:
                    break
            if traced or tracer_missing or fetch_attempt + 1 >= _FETCH_RETRY_ATTEMPTS:
                break
            time.sleep(_FETCH_RETRY_BACKOFF_SECS)
        # Candidates existed and not one of them became an underlay even after the
        # bounded re-fetch — a different failure from "nothing matched", recorded so
        # it is not mistaken for a query miss. Which failure matters: a missing tracer
        # is a HOST fault that no query and no later turn can fix, and calling it
        # fetch-failed is what told the Illustrator to ship the bare tonal base.
        if not traced and candidates:
            if tracer_missing:
                _warn(
                    f"scene lane degraded: {len(candidates)} reference(s) matched "
                    f"{query!r} but none could be traced — {tracer_missing}"
                )
                search_audit = {
                    **search_audit,
                    "reason": "tracer-unavailable",
                    "detail": tracer_missing,
                }
            else:
                search_audit = {**search_audit, "reason": "fetch-failed"}

    # The search and fetches took seconds; the life may have been deleted or the
    # page abandoned meanwhile. Nothing below may write for it then.
    _require_wanted_page(run_id, turn, brief_id)
    if traced:
        # Offer the choice: stash candidates and clear any stale active underlay so a
        # leftover from an earlier trace cannot be spliced before the Illustrator picks.
        _candidate_store(run_id).save(
            turn=turn,
            query=query,
            candidates=traced,
            search=search_audit,
            base={
                "desktop": procedural_base_fragment(view=(800, 600), ramp=ramp, opacity=opacity),
                "mobile": procedural_base_fragment(view=(450, 900), ramp=ramp, opacity=opacity),
            },
        )
        _trace_store(run_id).clear()
        options = [
            {
                "index": i,
                "source": cand["source"],
                "previews": _render_trace_previews(
                    run_id, f"cand{turn}-{i}", cand["desktop"], cand["mobile"]
                ),
            }
            for i, cand in enumerate(traced)
        ]
        return {
            "underlay": "reference",
            "candidateCount": len(options),
            "candidates": options,
            "turn": turn,
            "next": (
                "read every candidate's desktop AND mobile previews together, then "
                "call endless_select_reference with the `index` whose real structure "
                "and light best fit the brief. If NONE of them shows this page's "
                "place — a different setting, era, time of day, or kind of space — "
                "pass index -1 instead: a wrong photograph traced as the place is "
                "worse than a hand-drawn one. Draw only after selecting."
            ),
        }

    # No usable CC0/public-domain reference matched. The miss is almost always the
    # QUERY, not the world: only the attribution-free slice is searched and it is
    # narrow, so a multi-word subject rarely lands in it while a single common noun
    # usually does (the images exist under CC BY-SA etc. and are dropped by the
    # permit gate). Rather than silently settle for a procedural base — which the
    # illustrator then decorates into a flat page — hand the miss back ONCE and make
    # the illustrator pick its single most-relevant keyword and search again. The
    # scene gate refuses a commit while no trace exists, so the retry is enforced,
    # not merely advised. A single-word query has nothing left to simplify, and the
    # retry is bounded by _TRACE_RETRY_CAP; either of those settles for the base
    # instead of wedging the page.
    retries = int(request.get("traceRetries") or 0)
    if (
        search_audit.get("reason") == "no-candidates"
        and len(query.split()) > 1
        and retries < _TRACE_RETRY_CAP
    ):
        _store().update_backdrop_request(run_id, traceRetries=retries + 1)
        _candidate_store(run_id).clear()
        _trace_store(run_id).clear()
        return {
            "underlay": "none",
            "turn": turn,
            "retry": retries + 1,
            "next": (
                f"No attribution-free (CC0/public-domain) reference matched "
                f'"{query}". Only the free-license slice is searched and it is '
                "narrow, so a multi-word subject usually misses while a single "
                "common noun hits. Call endless_trace_reference ONCE more with the "
                "SINGLE most-relevant noun for the thing itself — the commonest "
                "word a photographer could have stood in front of (the core object "
                "or place), with no qualifier, era, weather, or mood. Do not settle "
                "for a base yet: the page cannot commit a scene without a trace."
            ),
        }

    # Retry budget spent, a single-word miss, or a transient / absent-query miss:
    # settle on a single procedural base so the page can still commit and never wedges.
    desktop = procedural_base_fragment(view=(800, 600), ramp=ramp, opacity=opacity)
    mobile = procedural_base_fragment(view=(450, 900), ramp=ramp, opacity=opacity)
    _candidate_store(run_id).clear()
    fragment_id = _trace_store(run_id).save(
        turn=turn,
        desktop=desktop,
        mobile=mobile,
        source=None,
        kind="base",
        query=query,
        search=search_audit,
    )
    previews = _render_trace_previews(run_id, fragment_id, desktop, mobile)
    return {
        "underlay": "base",
        "fragmentId": fragment_id,
        "turn": turn,
        "source": None,
        "previews": previews,
        "next": _base_underlay_next(search_audit),
    }


#: The ``index`` that declines every traced candidate. Selection used to be forced:
#: the only way out of three wrong photographs was to pick one, so a rooftop plank
#: bridge was published as a rope bridge in a forest and a night dormitory window
#: as a 1920s daytime campus. Of 6 committed traced-reference pages audited, 4 did
#: not show the place the prose described. Declining settles the page's own tonal
#: base with reason ``no-fit``, which routes to the hand-drawn scene path exactly
#: like a search that found nothing — the honest outcome the ladder's four-word
#: floor already chose over "confidently wrong".
_DECLINE_ALL = -1


def _decline_references(run_id: str, turn: int, candidates: dict[str, Any]) -> dict[str, Any]:
    raw_base = candidates.get("base")
    base: dict[str, Any] = raw_base if isinstance(raw_base, dict) else {}
    desktop = base.get("desktop") or procedural_base_fragment(view=(800, 600))
    mobile = base.get("mobile") or procedural_base_fragment(view=(450, 900))
    raw_search = candidates.get("search")
    search: dict[str, Any] = raw_search if isinstance(raw_search, dict) else {}
    search_audit = {**search, "reason": "no-fit"}
    fragment_id = _trace_store(run_id).save(
        turn=turn,
        desktop=desktop,
        mobile=mobile,
        source=None,
        kind="base",
        query=str(candidates.get("query") or ""),
        search=search_audit,
    )
    _candidate_store(run_id).clear()
    return {
        "selected": None,
        "underlay": "base",
        "fragmentId": fragment_id,
        "turn": turn,
        "source": None,
        "previews": _render_trace_previews(run_id, fragment_id, desktop, mobile),
        "next": _base_underlay_next(search_audit),
    }


def _select_reference(args: dict[str, Any]) -> dict[str, Any]:
    """Promote one traced candidate to the active underlay after the Illustrator's review."""
    run_id = args["runId"]
    turn = int(args["turn"])
    index = int(args["index"])
    _require_wanted_page(run_id, turn, str(args.get("briefId") or ""))
    candidates = _candidate_store(run_id).load(turn)
    if not candidates:
        raise BackdropError(
            "no reference candidates are waiting for this page; call endless_trace_reference first"
        )
    options = candidates.get("candidates") or []
    if index == _DECLINE_ALL:
        return _decline_references(run_id, turn, candidates)
    if not 0 <= index < len(options):
        raise BackdropError(
            f"pick an index between 0 and {len(options) - 1}, "
            f"or {_DECLINE_ALL} when none of them shows this page's place"
        )
    chosen = options[index]
    fragment_id = _trace_store(run_id).save(
        turn=turn,
        desktop=chosen["desktop"],
        mobile=chosen["mobile"],
        source=chosen.get("source"),
        kind="reference",
        query=str(candidates.get("query") or ""),
        # Carried from the trace that produced these candidates, so the committed
        # receipt can name which ladder rung actually matched.
        search=candidates.get("search"),
    )
    _candidate_store(run_id).clear()
    return {
        "selected": index,
        "fragmentId": fragment_id,
        "source": chosen.get("source"),
        "next": (
            "the chosen reference is now the page's underlay. Put exactly one "
            '<g id="etr-underlay"/> in each SVG (above your sky, below every mark); '
            "the server splices it in at draft and commit."
        ),
    }


def _run_gone(run_id: str) -> bool:
    """Whether this life was deleted: it has no state and no art brief.

    ``RunStore.delete_run`` drops both, along with the run directory. An
    illustrator can still be running then: the app SDK cannot cancel a spawn, so
    it finishes its own turn and its late calls land here. Every write an art tool
    makes goes under ``runs/<id>/`` and would recreate that directory, so each one
    asks this first. Requiring BOTH to be absent keeps isolated tooling working,
    where a brief is recorded for a run id that never had state.
    """
    try:
        store = _store()
        if store.read_backdrop_request(run_id) is not None:
            return False
        store.read_state(run_id)
    except CorruptRunState:
        return False  # damaged, but still there
    except StoreError:
        return True
    return False


def _page_abandoned(run_id: str, turn: int) -> bool:
    """Whether ``turn`` is an uncommitted page that no narrator is writing any more.

    The same test the backend's recovery uses to stop (``routes._page_abandoned``):
    the page is ahead of the committed one and no live in-flight attempt is writing
    it (the attempt ended, went stale, or was never there). Art for such a page has
    no words to sit behind. A committed page is never abandoned, so the narrator's
    recovery of a page already shown is untouched.
    """
    try:
        store = _store()
        committed = int((store.read_state(run_id) or {}).get("turn") or 0)
    except StoreError:
        return False
    if int(turn) <= committed:
        return False
    return turn_in_flight(store, run_id, int(turn)) is None


def _require_wanted_page(run_id: str, turn: int, brief_id: str = "") -> None:
    """Refuse an illustrator call whose life was deleted or whose page was abandoned.

    Checked on entry AND again just before a handler's first write: a trace spends
    seconds on the network, and the life can be deleted in between. A ``brief_id``
    that is not the live brief's is refused too (unless the narrator's recovery
    gate is open), so an illustrator left over from an abandoned attempt cannot
    trace or select for the retry's brief.
    """
    if _run_gone(run_id):
        raise BackdropError("this life was deleted; stop")
    if _page_abandoned(run_id, turn):
        raise BackdropError("this page was abandoned before its words were written; stop")
    if brief_id:
        try:
            live = _store().read_backdrop_request(run_id)
        except StoreError:
            live = None
        if live and int(live.get("turn") or 0) == int(turn) and not live.get("fallbackAllowed"):
            live_id = str(live.get("briefId") or "")
            if live_id and live_id != brief_id:
                raise BackdropError(
                    "this page's brief was replaced; stop — the current brief has its own "
                    "illustrator"
                )


def _require_live_brief(run_id: str, turn: int, request: dict[str, Any], brief_id: str) -> None:
    """Refuse a draft drawn for a brief that is not this page's live brief.

    The illustrator can start before its page's prose commits, so an illustrator
    whose narrator attempt was abandoned can still be running when a retry writes a
    new brief for the same turn. The ``briefId`` it was handed is the only thing
    that tells the two apart. A named brief that differs from the live one is
    refused unless the narrator's recovery gate is open (any art then repairs the
    page, as before). While the turn is still being written under an early-bound
    brief, naming no brief is refused too.
    """
    live_id = str(request.get("briefId") or "")
    if not live_id or request.get("fallbackAllowed"):
        return
    if brief_id and brief_id != live_id:
        raise BackdropError(
            "this page's brief was replaced; stop — the current brief has its own illustrator"
        )
    if not brief_id and request.get("pendingAt") is not None and _turn_uncommitted(run_id, turn):
        raise BackdropError("pass the briefId from your task to endless_submit_backdrop_draft")


def _submit_backdrop_draft(args: dict[str, Any]) -> dict[str, Any]:
    """Validate one Illustrator draft and return safe raster preview paths."""
    run_id = args["runId"]
    turn = int(args["turn"])
    request = _store().read_backdrop_request(run_id)
    if not request or int(request.get("turn") or 0) != turn:
        raise BackdropError("no backdrop is waiting for this run and turn")
    brief_id = str(args.get("briefId") or "")
    _require_wanted_page(run_id, turn)
    _require_live_brief(run_id, turn, request, brief_id)
    _require_scene_underlay(run_id, turn, request)
    # The stored source carries the server's element ids (``data-eid``) so a
    # revision can patch by id; everything rendered or published is the source
    # with those ids stripped, i.e. exactly the bytes the illustrator wrote.
    source = annotate(
        {
            "markup": args["markup"],
            "mobile": args["mobile"],
            "buttons": args.get("buttons") or "",
        }
    )
    draft = _store_backdrop_draft(run_id, turn, brief_id, source)
    return {
        "backdrop": "drafted",
        "draftId": draft["draftId"],
        "turn": turn,
        "previews": draft["previews"],
        "outline": _draft_outline(source),
        "next": _draft_next(read_settings(_DATA)["artQuality"]),
    }


def _store_backdrop_draft(
    run_id: str, turn: int, brief_id: str, source: dict[str, str], revision_of: str = ""
) -> dict[str, Any]:
    """Splice the underlay into a draft's stripped source, validate, render, store.

    The one path both a first draft and a patch revision take, so a revision is
    sanitized (``compile_backdrop`` inside ``submit``) on its MERGED result exactly
    as a whole draft is.
    """
    markup = _apply_underlay(run_id, turn, strip_eids(source.get("markup", "")), "desktop")
    mobile = _apply_underlay(run_id, turn, strip_eids(source.get("mobile", "")), "mobile")
    buttons = strip_eids(source.get("buttons", "")) or None
    return _backdrop_draft_store(run_id).submit(
        markup,
        mobile,
        turn=turn,
        buttons=buttons,
        brief_id=brief_id,
        source=source,
        revision_of=revision_of,
    )


def _draft_outline(source: dict[str, str]) -> dict[str, str]:
    """The element outline per SVG (desktop, mobile, buttons), never the markup."""
    names = {"markup": "desktop", "mobile": "mobile", "buttons": "buttons"}
    return {names[k]: outline(v) for k, v in source.items() if k in names and v}


def _revise_backdrop_draft(args: dict[str, Any]) -> dict[str, Any]:
    """Apply element patches to a stored draft and store the result as a new version.

    The same gates as a first draft (live brief, page still wanted, scene
    underlay), then the ops are applied all-or-nothing to the patched draft's
    source, and the merged SVGs go through the same underlay splice, full
    sanitizer and preview render. A refused op or a merged result the sanitizer
    refuses stores nothing; the draft that was patched stays as it was, and
    stays committable after a successful revision too.
    """
    run_id = args["runId"]
    turn = int(args["turn"])
    request = _store().read_backdrop_request(run_id)
    if not request or int(request.get("turn") or 0) != turn:
        raise BackdropError("no backdrop is waiting for this run and turn")
    brief_id = str(args.get("briefId") or "")
    _require_wanted_page(run_id, turn)
    _require_live_brief(run_id, turn, request, brief_id)
    _require_scene_underlay(run_id, turn, request)
    base_id = args["draftId"]
    base = _backdrop_draft_store(run_id).require(base_id, turn)
    source = base.get("source") if isinstance(base.get("source"), dict) else {}
    if not source:
        raise BackdropError(
            "this draft predates element patches; submit the revision as a whole new "
            "draft with endless_submit_backdrop_draft"
        )
    patched = apply_ops({k: str(v) for k, v in source.items()}, args["ops"], base_id)
    draft = _store_backdrop_draft(
        run_id, turn, brief_id or str(base.get("briefId") or ""), patched, revision_of=base_id
    )
    sent = patch_bytes(args["ops"])
    whole = sum(len(strip_eids(v).encode("utf-8")) for v in patched.values())
    return {
        "backdrop": "revised",
        "draftId": draft["draftId"],
        "revisionOf": base_id,
        "version": draft.get("version"),
        "turn": turn,
        "previews": draft["previews"],
        "outline": _draft_outline(patched),
        "patchBytes": sent,
        "draftBytes": whole,
        "next": (
            "read every new preview together. Commit with endless_commit_backdrop "
            "passing only runId, turn and the draftId you judge better: this "
            f"revision's, or {base_id} if the revision made the page worse. Never "
            "a third draft."
        ),
    }


def _draft_next(art_quality: str) -> str:
    """What the draft answer tells the illustrator to do with its previews.

    The player's art-quality tier decides what the review pass owes. ``standard``
    (the default) is a structural sanity glance so the first competent draft
    ships: measured, the polish revision cost ~40 s a page for no visible gain.
    ``polished`` keeps the lane's full review contract with its one revision.
    """
    commit = (
        "commit with endless_commit_backdrop passing only runId, turn and THIS "
        "draftId — never the markup."
    )
    patch = (
        "make it as element patches with endless_revise_backdrop_draft (this "
        "draftId plus ops on the ids in `outline`: replace, insert_after, "
        "insert_before, remove, set_attrs) — never re-type the whole SVG"
    )
    if art_quality == "polished":
        return (
            "polished art mode: read every preview together and follow the lane's "
            "review-pass contract (at most one revision, reviewed before you commit "
            "its draftId); " + patch + ". Then " + commit
        )
    # Standard keeps its measured wording on purpose: naming the cheap patch tool
    # here made the illustrator "fix" 3 of 5 renders that were not broken, which
    # turned the first-draft tier back into a revision tier.
    return (
        "standard art mode: read the previews together only to confirm nothing is "
        "structurally broken (blank frame, clipped subject, unreadable composition). "
        "Do not spend a revision pass on polish — only a broken render earns one "
        "corrected draft. Then " + commit
    )


def _require_commit_brief(run_id: str, turn: int, draft: dict[str, Any]) -> str:
    """Refuse publishing a draft drawn for a brief that is no longer the page's.

    Returns the brief id to stamp on the stored art. A draft that names no brief
    (an older illustrator, or a page briefed after its commit) keeps today's rules.
    A named one is refused when the live brief for this page is a different one
    (unless the narrator's recovery gate is open), when the page's prose never
    committed and its brief is gone (the attempt was abandoned), or when the page
    already holds art answering a different brief.
    """
    drawn_for = str(draft.get("briefId") or "")
    try:
        live = _store().read_backdrop_request(run_id)
    except StoreError:
        live = None
    if live is not None and int(live.get("turn") or 0) != int(turn):
        live = None
    if not drawn_for:
        return str(live.get("briefId") or "") if live else ""
    if live is None:
        landed = _backdrop_store(run_id).brief_id(turn)
        if landed:
            # Art for this page already landed (the server's underlay fallback,
            # or a first commit). A late commit for the SAME brief may still
            # replace it, as before; one for another brief may not.
            if landed != drawn_for:
                raise BackdropError("this page already has art for its current brief; stop")
            return drawn_for
        if _turn_uncommitted(run_id, turn):
            raise BackdropError("this page was abandoned before its words were written; stop")
        return drawn_for
    live_id = str(live.get("briefId") or "")
    if live_id and live_id != drawn_for and not live.get("fallbackAllowed"):
        raise BackdropError(
            "this page's brief was replaced; stop — the current brief has its own illustrator"
        )
    return live_id or drawn_for


def _reviewed_draft_markup(
    draft: dict[str, Any], args: dict[str, Any]
) -> tuple[str, str, str | None]:
    """The SVGs to publish: the reviewed draft's own, by its id.

    The commit publishes what was rendered and reviewed, so the illustrator passes
    only the ``draftId``. Markup it still sends anyway must be byte-identical to
    that draft — a commit can never carry an unreviewed edit. A draft recorded
    before drafts kept their source (a gateway restart across an upgrade) has
    nothing to publish by id, so it still needs the markup passed explicitly.
    """
    source = draft.get("source") if isinstance(draft.get("source"), dict) else {}
    sent = {k: args.get(k) for k in ("markup", "mobile", "buttons")}
    if not source:
        if not (isinstance(sent["markup"], str) and isinstance(sent["mobile"], str)):
            raise BackdropError(
                "this draft predates commit-by-id; resubmit it with "
                "endless_submit_backdrop_draft, then commit the new draftId"
            )
        return sent["markup"], sent["mobile"], sent["buttons"]
    # The stored source carries the server's element ids; what is published (and
    # what an echoed markup is compared with) is the source without them.
    clean = {k: strip_eids(str(source.get(k) or "")) for k in ("markup", "mobile", "buttons")}
    for key in ("markup", "mobile", "buttons"):
        given = sent[key]
        if isinstance(given, str) and given.strip() and given != clean[key]:
            raise BackdropError(
                f"`{key}` differs from the reviewed draft; commit publishes the draft "
                "by its draftId — pass only runId, turn and draftId, or submit the "
                "change as a new draft and review it first"
            )
    return clean["markup"], clean["mobile"], clean["buttons"] or None


def _commit_backdrop(args: dict[str, Any]) -> dict[str, Any]:
    """Publish one reviewed Illustrator final; the draft itself was never public."""
    run_id = args["runId"]
    turn = int(args["turn"])
    draft_id = args["draftId"]
    drafts = _backdrop_draft_store(run_id)
    draft = drafts.require(draft_id, turn)
    _require_wanted_page(run_id, turn)
    drawn_for = _require_commit_brief(run_id, turn, draft)
    # Enforced at publication too, not only at draft: the draft store survives a
    # gateway restart, so a draft accepted before this gate existed must not walk
    # through it. `endless_commit_fallback_backdrop` is deliberately NOT gated — it
    # is the repair path for a page whose illustrators already failed, and refusing
    # it would leave the page with no art at all.
    _live = _store().read_backdrop_request(run_id)
    if isinstance(_live, dict) and int(_live.get("turn") or 0) == turn:
        _require_scene_underlay(run_id, turn, _live)
    trace = _trace_store(run_id).load(turn)
    source = trace.get("source") if isinstance(trace, dict) else None
    trace_audit = None
    if isinstance(trace, dict):
        kind = trace.get("kind")
        if kind not in {"reference", "base"}:
            kind = "reference" if isinstance(source, dict) else "base"
        trace_audit = {
            "pipeline": "trace",
            "underlay": kind,
            "fragmentId": str(trace.get("fragmentId") or ""),
            "query": str(trace.get("query") or ""),
            "used": True,
        }
        search = trace.get("search")
        if isinstance(search, dict):
            if kind == "base":
                fallback: dict[str, Any] = {
                    "reason": str(search.get("reason") or "no-candidates"),
                    "attempts": search.get("attempts") or [],
                }
                # A HOST fault (no tracer) is the one reason a reader cannot deduce
                # from the reason word alone — and the one that makes every later page
                # flat too — so it carries what was missing.
                if search.get("detail"):
                    fallback["detail"] = str(search.get("detail"))
                trace_audit["fallback"] = fallback
            elif search.get("matched"):
                # Which ladder rung won, so a brief that only ever matches after
                # widening is visible as a brief to rewrite, not a silent success.
                trace_audit["matched"] = str(search.get("matched"))
    raw_markup, raw_mobile, raw_buttons = _reviewed_draft_markup(draft, args)
    markup = _apply_underlay(run_id, turn, raw_markup, "desktop")
    mobile = _apply_underlay(run_id, turn, raw_mobile, "mobile")
    _require_wanted_page(run_id, turn)
    version = _backdrop_store(run_id).set(
        markup,
        raw_buttons,
        turn,
        mobile,
        source=source if isinstance(source, dict) else None,
        trace=trace_audit,
        brief_id=drawn_for,
    )
    try:
        drafts.discard(draft_id, turn)
        _trace_store(run_id).clear()
    except (BackdropError, OSError):
        # The final is already atomically published. A stale or concurrently
        # replaced draft record and leftover private thumbnails are cleanup debt,
        # never a reason to report that publication failed.
        pass
    try:
        store = _store()
        request = store.read_backdrop_request(run_id)
        if request and int(request.get("turn") or 0) == turn:
            store.clear_backdrop_request(run_id)
    except StoreError:
        # BackdropStore deliberately accepts human-shaped ids in isolated tooling;
        # recovery bookkeeping uses the stricter production run-id contract. Art
        # that already validated and stored must not be rolled back over cleanup.
        pass
    return {"backdrop": "committed", "version": version, "turn": turn}


#: Underlay-only shells: a valid backdrop that is nothing but the traced photo (or
#: procedural base) spliced into the one placeholder. The overlay was always
#: optional, so this is a complete page — used by the server-side timeout fallback.
_UNDERLAY_ONLY_DESKTOP = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 600" '
    'preserveAspectRatio="xMidYMid slice"><g id="etr-underlay"/></svg>'
)
_UNDERLAY_ONLY_MOBILE = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 450 900" '
    'preserveAspectRatio="xMidYMid slice"><g id="etr-underlay"/></svg>'
)


def commit_underlay_only(data_dir: Path, store: RunStore, run_id: str, turn: int) -> bool:
    """Publish the traced underlay ALONE as the page's backdrop, with no model.

    The server-side fallback for a page whose illustrator ran out of time: the
    underlay (a traced photograph or a procedural tonal base) is already a complete
    backdrop — the overlay was always optional — so composing it into a bare
    placeholder shell and publishing it hands the player a real image instead of
    the hand-drawn one the narrator recovery would otherwise produce.

    Parameterized by ``data_dir``/``store`` rather than the module globals so the
    route layer (which owns the RunStore and the real data dir) can call it. Returns
    whether it published: ``False`` when no usable trace exists yet (the illustrator
    never reached ``endless_trace_reference``), leaving the narrator recovery as the
    last resort.
    """
    trace = TraceStore(data_dir, run_id).load(turn)
    if not isinstance(trace, dict):
        return False
    desktop_frag = trace.get("desktop")
    mobile_frag = trace.get("mobile")
    if not (isinstance(desktop_frag, str) and desktop_frag):
        return False
    if not (isinstance(mobile_frag, str) and mobile_frag):
        return False
    source = trace.get("source") if isinstance(trace.get("source"), dict) else None
    kind = trace.get("kind")
    if kind not in {"reference", "base"}:
        kind = "reference" if source else "base"
    trace_audit = {
        "pipeline": "trace",
        "underlay": kind,
        "fragmentId": str(trace.get("fragmentId") or ""),
        "query": str(trace.get("query") or ""),
        "used": True,
        "serverFallback": True,
    }
    markup = compose_with_underlay(_UNDERLAY_ONLY_DESKTOP, desktop_frag, require_placeholder=True)
    mobile = compose_with_underlay(_UNDERLAY_ONLY_MOBILE, mobile_frag, require_placeholder=True)
    try:
        live = store.read_backdrop_request(run_id)
    except StoreError:
        live = None
    brief_id = str(live.get("briefId") or "") if live and int(live.get("turn") or 0) == turn else ""
    version = BackdropStore(data_dir, run_id).set(
        markup, None, turn, mobile, source=source, trace=trace_audit, brief_id=brief_id
    )
    try:
        TraceStore(data_dir, run_id).clear()
        request = store.read_backdrop_request(run_id)
        if request and int(request.get("turn") or 0) == turn:
            store.clear_backdrop_request(run_id)
    except (BackdropError, StoreError, OSError):
        # The backdrop is already atomically published; cleanup debt is not a
        # reason to report the fallback failed.
        pass
    BackdropTimeline(data_dir, run_id).mark(
        turn, "server-fallback-commit", underlay=kind, version=version
    )
    return True


def _commit_fallback_backdrop(args: dict[str, Any]) -> dict[str, Any]:
    """Rare narrator-authored art, accepted only after worker recovery failed."""
    run_id = args["runId"]
    turn = int(args["turn"])
    store = _store()
    request = store.read_backdrop_request(run_id)
    if not (
        request and request.get("fallbackAllowed") is True and int(request.get("turn") or 0) == turn
    ):
        raise BackdropError(
            "direct narrator backdrop commit is available only for the page "
            "whose illustrator recovery failed"
        )
    _require_wanted_page(run_id, turn)
    version = _backdrop_store(run_id).set(
        args["markup"], args.get("buttons"), turn, args.get("mobile")
    )
    store.clear_backdrop_request(run_id)
    return {"backdrop": "committed", "version": version, "turn": turn}


def _clear_backdrop(args: dict[str, Any]) -> dict[str, Any]:
    _backdrop_store(args["runId"]).clear(_backdrop_turn(args["runId"]))
    return {"backdrop": "cleared"}


def _export_world(args: dict[str, Any]) -> dict[str, Any]:
    world_id = args["worldId"]
    if not world_id or "/" in world_id or "\\" in world_id or world_id.startswith("."):
        raise ToolInputError("arguments.worldId", "a world id, not a path")
    path = _DATA / "worlds" / f"{world_id}.md"
    if not path.is_file():
        raise WorldError(f"no such world: {world_id}")

    world = read_world(path.read_text(encoding="utf-8"))
    out_dir = _DATA / "exports"
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{world_id}.md"
    tmp = target.with_suffix(".md.tmp")
    tmp.write_text(serialize_world(world), encoding="utf-8")
    os.replace(tmp, target)
    return {"worldId": world_id, "path": str(target), "bytes": target.stat().st_size}


def _read_draft(args: dict[str, Any]) -> dict[str, Any]:
    """Hand the worldsmith the pasted text AND the authoritative spec to follow.

    The brief is assembled from ``compile.py`` (COMPILER_BRIEF for structure +
    CLEANING_CONTRACT for playability), never duplicated into the agent prompt, so
    the one place the header spec lives is the same one the gate enforces.
    """
    draft_id = args["draftId"]
    store = _drafts()
    raw = store.read_raw(draft_id)
    store.note_step(draft_id, "endless_read_draft", stage="reading")
    return {"rawText": raw, "brief": f"{COMPILER_BRIEF}\n\n{CLEANING_CONTRACT}"}


def _submit_world_draft(args: dict[str, Any]) -> dict[str, Any]:
    """Validate the worldsmith's compiled world and store it for review.

    The header is checked by ``accept_compiled_header`` — the SAME gate a
    hand-written world goes through — so an unplayable structure (a bad primitive,
    a panel with no `always`, an illegal `when`) is refused here rather than at
    play time. A refusal is stored as the draft's problem, not raised, so the
    review page can say what could not be worked out.
    """
    draft_id = args["draftId"]
    prose = args["prose"]
    header = args["header"]
    dropped = [d for d in (args.get("dropped") or []) if isinstance(d, str)]
    store = _drafts()
    store.note_step(draft_id, "endless_submit_world_draft", stage="writing")

    result = accept_compiled_header(prose, header)
    if not result.ok or result.pack is None or result.world_text is None:
        store.store_failed(
            draft_id,
            result.problem or "the world could not be compiled",
            field=result.field or "",
        )
        return {"stored": True, "accepted": False, "problem": result.problem, "field": result.field}

    world_id = result.pack.template.id
    store.store_ready(
        draft_id,
        world_text=result.world_text,
        world_id=world_id,
        preview=preview(result.pack),
        warnings=result.warnings,
        referenced_paths=result.referenced_paths,
        dropped=dropped,
    )
    return {"stored": True, "accepted": True, "worldId": world_id, "warnings": result.warnings}


_HANDLERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "endless_advance_turn": _advance_turn,
    "endless_read_runtime": _read_runtime,
    "endless_mount_scene": _mount_scene,
    "endless_update_scene": _update_scene,
    "endless_await_scene": _await_scene,
    "endless_dismiss_scene": _dismiss_scene,
    "endless_paint_backdrop": _paint_backdrop,
    "endless_trace_reference": _trace_reference,
    "endless_select_reference": _select_reference,
    "endless_submit_backdrop_draft": _submit_backdrop_draft,
    "endless_revise_backdrop_draft": _revise_backdrop_draft,
    "endless_commit_backdrop": _commit_backdrop,
    "endless_commit_fallback_backdrop": _commit_fallback_backdrop,
    "endless_clear_backdrop": _clear_backdrop,
    "endless_export_world": _export_world,
    "endless_read_draft": _read_draft,
    "endless_submit_world_draft": _submit_world_draft,
}


# ── protocol ─────────────────────────────────────────────────────────────


def list_tools() -> list[dict[str, Any]]:
    return _TOOLS


#: A backslash that does NOT begin a valid JSON escape (``\" \\ \/ \b \f \n \r \t
#: \uXXXX``). A narrator that hand-writes a JSON string for ``state``/``memory``
#: often leaves a lone backslash (a Windows path, a LaTeX-ish token, an escaped
#: quote it forgot to double), which makes the whole string un-parseable and wastes
#: the turn. Doubling exactly those backslashes repairs the common case without
#: touching a real escape.
_BAD_JSON_ESCAPE = re.compile(r'\\(?!["\\/bfnrtu])')


def _repair_json_escapes(raw: str) -> str:
    return _BAD_JSON_ESCAPE.sub(r"\\\\", raw)


def _lenient_json_object(raw: str) -> dict[str, Any] | None:
    """Parse *raw* as a JSON object, repairing a malformed escape once if needed.

    A narrator sometimes double-encodes ``state``/``memory`` as a JSON STRING, and
    that string sometimes carries a malformed escape (a lone backslash). Both are
    recoverable server-side rather than worth a refused, wasted turn: try a plain
    parse, then a parse with stray backslashes doubled. Returns the object, or
    ``None`` when it is not a recoverable JSON object.
    """
    text = raw.strip()
    if not text:
        return None
    for attempt in (text, _repair_json_escapes(text)):
        try:
            value = json.loads(attempt)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(value, dict):
            return value
    return None


def _lenient_json_array(raw: str) -> list[Any] | None:
    """The array twin of :func:`_lenient_json_object`, for ``choices``."""
    text = raw.strip()
    if not text:
        return None
    for attempt in (text, _repair_json_escapes(text)):
        try:
            value = json.loads(attempt)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(value, list):
            return value
    return None


#: The tools whose wall-clock is worth auditing — the backdrop pipeline. Every
#: other tool (reads, advance_turn) is timed by the turn loop already; recording
#: them here would only bury the backdrop steps the audit is about.
_BACKDROP_TIMED_TOOLS = frozenset(
    {
        "endless_paint_backdrop",
        "endless_trace_reference",
        "endless_select_reference",
        "endless_submit_backdrop_draft",
        "endless_revise_backdrop_draft",
        "endless_commit_backdrop",
        "endless_commit_fallback_backdrop",
    }
)


def _record_backdrop_timing(run_id: Any, name: str, args: dict[str, Any], t0: float) -> None:
    """Append one backdrop-pipeline timing event. Best-effort and non-raising.

    ``serverMs`` is the time spent INSIDE the handler (the trace, the render); the
    gap the reader computes between two events is the model's own thinking and
    generation between calls. Together they say which half of the wait to fix.
    """
    if name not in _BACKDROP_TIMED_TOOLS or not isinstance(run_id, str) or not run_id:
        return
    try:
        # A deleted life's timeline would recreate its run directory: a late call
        # from an illustrator still running after the delete records nothing.
        if _run_gone(run_id):
            return
        raw_turn = args.get("turn")
        turn = (
            int(raw_turn)
            if raw_turn is not None
            else int(_store().read_state(run_id).get("turn") or 0)
        )
        BackdropTimeline(_DATA, run_id).mark(
            turn, f"tool:{name}", serverMs=int((time.monotonic() - t0) * 1000)
        )
    except Exception:  # noqa: BLE001 — timing must never break a tool
        pass


#: Blocks sent exactly as stored. A null inside the state is the narrator's own
#: "retire this" marker and an empty panel is still a panel it declared, so the
#: state (full, or the delta's `changed` slice of it) is never thinned.
_VERBATIM_KEYS = frozenset({"state", "changed"})


def _lean(value: Any) -> Any:
    """``value`` without the dict entries that say nothing: null, "", [] and {}.

    Every byte a tool returns is resent on every later model call of the
    conversation, and an empty field carries no fact the narrator can use. The
    read's description says what an omitted field means (empty, blank). List
    items are kept as they are, empty or not, because their position can matter.
    """
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if key in _VERBATIM_KEYS:
                out[key] = item
                continue
            item = _lean(item)
            if item is None or (isinstance(item, (str, list, dict)) and not item):
                continue
            out[key] = item
        return out
    if isinstance(value, list):
        return [_lean(item) for item in value]
    return value


def _encode(payload: dict[str, Any]) -> str:
    """A tool reply as the narrator reads it: lean, and with no padding whitespace."""
    return json.dumps(_lean(payload), ensure_ascii=False, separators=(",", ":"))


#: Said with every schema refusal, because what a narrator did after one was not
#: always a fix. Measured on a pod: after the host refused five commits whose
#: `arguments` had been sent as a JSON string, the narrator probed this server
#: with seven calls under a made-up run id ("x") to bisect the payload. Each was
#: refused on the run id before anything else was looked at, so they taught it
#: nothing and cost a page 6.37 credits.
_RETRY_SAME_CALL = (
    "Fix only that and resend the SAME call, whole, with `arguments` as a JSON "
    "object (never a string holding JSON)."
)
_RETRY_RUN_ID = (
    "The run id is checked before anything else, so a call under a made-up id "
    "tests nothing. Use the 32-character run id your message gives, unchanged. " + _RETRY_SAME_CALL
)


def _retry_hint(field: str) -> str:
    """How to retry after a schema refusal of ``field``."""
    return _RETRY_RUN_ID if field.rsplit(".", 1)[-1] == "runId" else _RETRY_SAME_CALL


def call_tool(name: str, args: dict[str, Any]) -> str:
    """Validate, dispatch, and answer as JSON text.

    Every failure is reported as data rather than raised: a raised exception
    reaches the narrator as a protocol error it cannot act on, while a named
    field is something it can fix on the next attempt.
    """
    dropped_top_level: list[str] = []
    try:
        # A narrator decorates the run id despite the addressing giving it bare
        # ("run-<id>", "run-id-<id>"); recover the embedded id before anything
        # validates or looks it up, so the opening read is not wedged by a mangling
        # the model cannot see is wrong.
        _normalize_run_id_arg(args)
        # The mandatory first read must never be refused over a bad OPTIONAL arg —
        # the narrator has to be able to look before it narrates. Normalize/drop the
        # enrichment args before the schema sees them.
        if name == "endless_read_runtime":
            _sanitize_read_runtime_args(args)
        # A narrator that double-encodes an object sends it as a JSON STRING, and
        # that string sometimes carries a malformed escape — both would otherwise
        # refuse the whole turn. Recover server-side instead of wasting a round.
        #
        # `state` is REQUIRED, so it is recovered (parse, then parse-with-repair)
        # and left as-is only when unrecoverable — the schema then still gives the
        # narrator the clear "got str" message. `memory` is enrichment, so an
        # unrecoverable block is DROPPED and the turn still commits.
        if name == "endless_advance_turn":
            if isinstance(args.get("statePatch"), str):
                recovered = _lenient_json_object(args["statePatch"])
                if recovered is not None:
                    args["statePatch"] = recovered
            if isinstance(args.get("state"), str):
                recovered = _lenient_json_object(args["state"])
                if recovered is not None:
                    args["state"] = recovered
            if isinstance(args.get("memory"), str):
                recovered = _lenient_json_object(args["memory"])
                if recovered is not None:
                    args["memory"] = recovered
                else:
                    args.pop("memory", None)
            # `choices` gets the same courtesy: a double-encoded array would fail
            # the schema ("got str"), and player-facing choices are the one field
            # whose loss refuses the whole turn at the choices-required gate — the
            # narrator then sees a refusal for a field it sent (observed live).
            if isinstance(args.get("choices"), str):
                recovered_list = _lenient_json_array(args["choices"])
                if recovered_list is not None:
                    args["choices"] = recovered_list
            # A stray top-level key (a model typo, a field from a different tool) is
            # DROPPED-and-warned rather than letting `additionalProperties: False`
            # refuse the whole turn. The prose/choices/state the narrator DID send
            # are the story; one misplaced key must not cost them.
            _props = _INPUT_SCHEMAS["endless_advance_turn"].get("properties", {})
            for _key in [k for k in args if k not in _props]:
                dropped_top_level.append(_key)
                args.pop(_key, None)
        _validate(name, args)
    except ToolInputError as exc:
        return _encode(
            {
                "ok": False,
                "field": exc.field,
                "expected": exc.expected,
                "applied": False,
                "retry": _retry_hint(exc.field),
            }
        )

    handler = _HANDLERS.get(name)
    if handler is None:  # unreachable: _validate rejects unknown names first
        return _encode({"ok": False, "error": "unknown tool", "applied": False})

    # Count this call as a unit of in-flight progress, so the play page advances a
    # cell per tool call. Best-effort and before dispatch (the call is happening
    # regardless of what the handler returns); it only records while a turn is
    # actually pending, and never blocks the tool.
    run_id = args.get("runId")
    if isinstance(run_id, str) and run_id:
        try:
            _store().note_tool_call(run_id, name)
        except Exception:  # noqa: BLE001
            pass

    _timer_start = time.monotonic()
    try:
        call_args = dict(args)
        if dropped_top_level:
            # Handed to the handler under a private key (added AFTER validation, so
            # the schema never sees it) so it can surface each drop as a warning.
            call_args["_dropped_top_level"] = dropped_top_level
        result = handler(call_args)
    except ToolInputError as exc:
        _record_backdrop_timing(run_id, name, args, _timer_start)
        return _encode(
            {"ok": False, "field": exc.field, "expected": exc.expected, "applied": False}
        )
    except (StoreError, WorldError, SceneLedgerError, BackdropError, DraftError) as exc:
        _record_backdrop_timing(run_id, name, args, _timer_start)
        return _encode({"ok": False, "error": str(exc), "applied": False})
    _record_backdrop_timing(run_id, name, args, _timer_start)
    return _encode({"ok": True, **result})


def main() -> None:  # pragma: no cover — process entry point
    if _IMPORT_ERROR or run_mcp_stdio_loop is None:
        _die(_IMPORT_ERROR or "stdio loop unavailable")
    run_mcp_stdio_loop(SERVER_NAME, SERVER_VERSION, list_tools, call_tool)


if __name__ == "__main__":  # pragma: no cover
    main()
