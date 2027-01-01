# Story processing

`StoryEngine` binds the responder, player and Narratron game modules, recorder, planner, journals, references, and
ADK session to a theater. `tools/story/story_tool.py` is the live-agent adapter.
`StoryInputGatheringCycle` in `input_gathering_cycle.py` gathers spoken actions
(including auto-begin) and committed game receipts through
`canvas_state_manager.story.input_cycle` before foreground story roles run (`story.cycle`
remains an alias). It appends waiting input so every accepted action is retained.

`story_planning.input_cycle_duration` controls the minimum interval between batch
starts in seconds (default 15 when absent or null; zero means immediate serialized
execution). The first input starts immediately, like `with_cycle_cooldown`.
Subsequent inputs are retained in one batch until both the active batch and its
interval finish; they never replace one another or extend the interval. If the
active batch takes longer than the interval, waiting input starts as soon as it
finishes. `wait_for_pending_events()` drains intervals for deterministic tests
and harnesses, including the latest pending output and background planning.

`StoryOutputDisplayCycle` in `output_display_cycle.py` independently controls
canvas narration and dialogue through `story.output_cycle`. It replaces waiting
output so only the newest scene becomes the next cycle's content.
`story_planning.output_cycle_duration` sets the minimum display time in seconds
(default 15; zero presents every ready output immediately). The first output
appears immediately. During its dwell, newer outputs replace the single waiting
slot without extending the current dwell. After the dwell expires, the latest
waiting output is shown; if nothing is waiting, the current scene stays visible.
The display interval starts after scene preparation commits to canvas state, so
preparation time cannot shorten the current content's display time.
Input processing, recording, and planning continue during display dwell.

Each output carries its originating input batch's first durable journal position.
Displayed positions only increase: outputs 1, 3 are allowed when 3 supersedes
waiting output 2, but 2 can never appear after 3, even on late delivery or retry.
Narration and dialogue advance together. Beautification and speech synthesis
start only when a scene is promoted, so waiting or superseded scenes cannot
cancel the current scene's speech. The waiting slot and ordering watermark are
saved with canvas state and restored when an engine starts. Engine shutdown
cancels output timers while retaining that checkpoint.

At dispatch, the turn journal atomically freezes cycle membership. The sole
cycle worker runs the unified ADR-004 pipeline: `PlayerGameModule` (`actor="player"`)
resolves player-initiated game transitions (spoken/text actions via a fast
`DecisionProvider` gate or UI receipts) and produces a grounded narrative brief
before `StoryResponseModule` narrates; routine UI moves may skip the responder
and proceed straight to `NarratronGameModule` (`actor="narratron"`), which executes
opponent counter-moves or post-response world mutations (and may request narration
once on a UI-skipped turn); `StoryRecorderModule` reconciles player receipts,
narration, and Narratron receipts atomically; and `StoryPlanningModule` plans
asynchronously in the background. Game-only cycles honor explicit decisions to
skip narration.

The turn journal remains separate. All other story events live in
`StoryRecordingJournal` in `story.sqlite`, with one canonical event payload per
row. Its pending view drives factual recording; its completed-history view
contains resolved player attempts, recorded player/Narratron game actions,
recorded story outputs, and successful foreground lore reads. Publishing a
completed response or game receipt adds history position and view annotations
to its existing row, without copying the payload. Game-entry narration and
individual player actions have their own event kinds. A resolved attempt can
fail in the story and still be a successful processing completion. Pending
inputs, failed recording, and rejected narration stay out of history.

Foreground responder and recorder document reads append lore events, including
the exact returned excerpt, to the same store. Searches, listings, failed reads,
automatic instruction loading, and background planner reads do not append lore
events. Normal lore is shared across roles; pinned role documents stay private.
The journal exposes filtered `recent_history(kinds=...)` and role-specific
`prompt_context(...)` views. History positions order successful story events
and lore reads in one sequence. Event insertion/history publication is atomic;
factual note state and recording progress retain their atomic commit boundary.

## Factual recording

The recorder uses the configured text provider and defaults to the responder
model. Each committed event includes the current factual notes, their schemas,
the pinned recorder guide and any associated response and game receipts.
A decision request selects up to four supplementary sources from visible lore,
character and scene references, planner notes and the latest four history
positions (subject to the configured history limit). Repairs reuse this selection.

One structured response supplies all note patches and canonical references.
Field patches merge into the frozen snapshot. Single-value and freeform notes
use complete text. The recorder validates ownership and note constraints before
publishing. It allows two further attempts, retaining valid topics while asking
for corrections. Exhaustion leaves the event pending. Validated decisions use
the existing journal format so restart recovery can publish without regenerating.

## Responder and planner history

The responder and planner start each invocation without prior agent conversations.
The role view renders the combined history as immutable JSON lines.
`story_planning.history_event_limit` is the maximum
combined event count (default 20; zero disables history).
`story_planning.history_chunk_size` is the number of oldest events discarded at
overflow (default/null: half the maximum, at least one). With defaults, history
grows to 20 events, then drops 10 when event 21 arrives, retaining events 11–21.
It grows again through event 30 before dropping the next chunk. Chunk boundaries
survive restarts. Inputs, outputs, and lore reads each count as separate events;
multiple inputs can reference one shared output.

At the first model request of each invocation, the session freezes that role's
history prefix for all its tool continuations. New completion/lore events appear
in the next invocation. Appending events preserves the exact history text prefix
until a whole chunk rolls over. The responder receives narrative game summaries
rather than raw game receipts. Current role tasks, sticky notes, lore, and game
state retain their existing permissions. Tool calls and results remain available
within the active invocation; ADK history is retained only for auditing. Existing
saves seed history from successful turn checkpoints. Old ADK conversations are
never replayed.

`BackgroundPlanning` independently consumes a durable stream of accepted player
intentions, committed game actions, generated responses, and recorded outcomes.
Input gathering and output display intervals never gate planning, and planner
work or failure never holds the foreground cycle. Updates arriving during a
planning invocation enter its next model request, preserving tool exchanges and
role isolation in the shared ADK session. Inputs remain intentions until an
output or recorded outcome establishes what happened. Responses enter planning
even while they wait for display or are superseded on the canvas.
Planner update batches also use the configured event window (at least one live
update when history is disabled). An accumulated backlog is coalesced to its
newest updates; successful publication acknowledges older updates together with
the current checkpoint. The planner receives the latest state and the bounded
interleaved journal history rather than replaying every missed update.

The planner receives a private free-text scratchpad at the start of each pass.
It can append working notes or overwrite them to consolidate its plans. The
scratchpad saves in `story.sqlite` with planner note publication and update
acknowledgements, and is only supplied to the planner. A pass must successfully
write the scratchpad before it can commit. The planner can explicitly retain
its current text by overwriting it with the same text. Set its character cap
with `story_planning.deep_planning.scratchpad_character_limit` (default 12000).
The planner sees a consolidation warning starting at 80% of the cap. Oversized
edits are rejected and the previous text is preserved.
The planner prompt keeps the journal prefix first, followed by the shared
sticky notes, saved scratchpad, game snapshot, and newest story updates.
Tool continuations append incoming updates to the active conversation.
See [ADR-003](adr/adr-003-private-planner-scratchpad.md) for the design decision.

`story_planning.deep_planning.token_budget_per_event` in `app.yaml` caps generated
and thinking tokens across model/tool continuations (default 16384). Zero
disables planning, including pending work recovered on restart; foreground
recording and responses continue. New updates refill the allowance to this cap;
unused tokens never accumulate, and batches never multiply the allowance.
Planning has no event-count batch cap or enable flag. Without new content, the planner
finishes naturally or stops at the budget; there are no idle refinement passes.
Per-request output/thinking limits, lore-call limits, and the invocation timeout
also remain in place. Planner note publication and update acknowledgements commit
atomically. Foreground roles can use older planning guidance: planner-only
changes never invalidate recorder work. Publication preserves the newest planner
notes while still enforcing sticky ownership, schema validation, and freshness
of factual notes and shared topics being written. The planner reconciles against
fresh state before publishing stale work.

Failures retain committed stage progress and the original cycle membership.
The next input, explicit retry, or engine restart resumes the missing stages.
A failed factual stage blocks dependent story processing while leaving intake
available. Pending planner updates recover independently on new input, explicit
retry, or restart, without repeating recording or narration. There is no automatic
endless retry loop.
Partially processed saves from the earlier scheduler resume as separate cycles
so their existing responses and receipts cannot be merged or discarded. Queued
actions enter the responder's current task only when their cycle starts;
the planner receives them immediately as unresolved intentions.

The cycle lock covers queue bookkeeping only. Engine execution, game access,
notifications, and future completion happen outside that lock. No engine state
lock is held over model work. Game commits do not wait for story workers, and
their story callbacks execute outside the game lock. The engine drains the game
outbox in revision order so concurrent post-commit callbacks preserve causality.
Result callbacks are isolated from stage completion. Every worker exit releases
the flight, including exceptions before role execution. Shutdown drains accepted
input and joins the planner before closing the session and journals.

The earlier design and role contracts are recorded in
[`adr-001-recorder-planner-responder.md`](adr/adr-001-recorder-planner-responder.md),
the extraction of single-pass game control with `lore/GAME.md` is recorded in
[`adr-002-story-game-module.md`](adr/adr-002-story-game-module.md),
and the unified `PlayerGameModule` / `NarratronGameModule` pipeline is recorded in
[`adr-004-unified-game-pipeline.md`](adr/adr-004-unified-game-pipeline.md).
Its foreground wait hook and tool-owned scheduling are superseded by this cycle.
