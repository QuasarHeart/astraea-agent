Analyze task requirements and establish a minimum viable task contract. This phase is read-only except for task-state updates.

The original instruction is already preserved verbatim in `TaskState.instruction` and `TaskContract.goal`. Do not copy it into the state update or invent a second immutable-goal field.

Inspect the workspace map and source evidence needed to disambiguate requirements. Use existing `source_notes` before rereading a file. Do not rely on filenames or modification times alone.

Write a small first `update_task_state` call using typed `update.operations`:
- `set_contract` for known `deliverables` and `acceptance_criteria`; deliverable entries must be paths only, or objects with separate `path` and optional `description` fields; never append prose to a path;
- `upsert_requirement` with `statement`, `source`, optional `id`, optional `acceptance`, and optional `hard`; use stable IDs so later verification can update the constraint ledger;
- `add_open_question` for facts that cannot be resolved from current evidence.

Submit at most 8 operations per call and at most one `update_task_state` call per model turn. If you also read or search files in a turn, do not update state in that same turn: inspect the tool results first, then write state in the next turn. Each operation contains only its own fields; do not emit a wide object with unrelated null fields. Unknown clauses, editions, or mappings must remain unknown rather than guessed.

Use scripts for substantial arithmetic only in execution phases; in this read-only phase record the formula and intended verification method. Do not create or edit deliverables and do not run commands. Recording a requirement does not verify it; leave its verification status unknown until execution evidence exists.
