# ADR-003: Persist a private planner scratchpad

- Status: Accepted
- Date: 2026-12-06
- Scope: Adventure Mode background planning in `components/story`
- Extends [ADR-002](adr-002-story-game-module.md) with planner-only working memory.

## Context

Each new planner invocation starts from current state and bounded story history.
The planner's tool exchanges are available during the active invocation. Across
invocations, a plan can lose unresolved branches, off-screen motives, and the
reasoning behind contingent choices. Shared sticky notes carry concise guidance
for the other story roles and have an adventure-specific authoring contract.

## Decision

Give each theater's background planner one private, free-text scratchpad. The
planner receives the most recently committed text as part of its task.
`append_scratchpad(text)` adds an entry separated by a newline.
`overwrite_scratchpad(text)` replaces the entire value so the planner can
consolidate, revise, or clear its working plan.

The configurable cap is `story_planning.deep_planning.scratchpad_character_limit`,
which defaults to 12,000 characters. The initial task and accepted tool results
warn at 80% of the cap. Oversized edits are rejected and preserve the current
staged text.

A planning pass requires an accepted scratchpad write before it can complete.
The planner can explicitly retain a current plan by overwriting it with the same
text. A completion without an accepted write receives feedback and follows the
bounded invocation retry. A failed pass leaves its updates pending for recovery
while foreground story processing continues.

`BackgroundPlanning` stores the scratchpad in the theater's `story.sqlite`.
The scratchpad, shared planner note publication, and planning update
acknowledgements commit in one transaction. Retries start from the saved plan.
The scratchpad is supplied only to the planner. Theater output downloads and
asset ZIPs exclude the story databases and their SQLite sidecars.

## Prompt layout

Keep stable instructions and the frozen story journal ahead of the task. Order
the task as shared sticky notes, scratchpad, game state, source revision, then
new story updates. Serialize each snapshot field once. During tool continuations,
append incoming events and include refreshed sticky notes or game state when
they change. Retry feedback follows the original task and any updates received
during the attempt.

## Consequences

The planner can preserve more detailed working context while giving the other
roles concise guidance through shared sticky notes. The cap bounds how much
private text each invocation receives. The required write adds a tool exchange
and makes scratchpad maintenance part of each successful planning pass.

Storing the working plan in a shared sticky would expose it in other role prompts
and tie its format to the adventure's sticky contract. Replaying full planner
conversations would also carry obsolete branches and tool exchanges into later
requests, making the retained context harder to bound.

## Verification

Integration tests exercise append, consolidation, limit enforcement, completion
validation, planner isolation, and restart recovery. A prompt test checks that
changing only the incoming story updates preserves the preceding task text
byte for byte. A three-action live playtest of *The Library of Origins* restored
the exact checkpoint after reopening the session. Gemini reported cached input
on 16 of 25 planner requests during that run.
