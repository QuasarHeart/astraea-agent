Analyze task requirements and establish a minimum viable task contract. This phase is read-only except for task-state updates.

The original instruction is already preserved verbatim in `TaskState.instruction` and `TaskContract.goal`. Do not copy it into the state update or invent a second immutable-goal field.

Inspect the workspace map and source evidence needed to disambiguate requirements. Use existing `source_notes` before rereading a file. Do not rely on filenames or modification times alone.

Write a small first update with `update_task_state` containing only:
- `deliverables` and `acceptance_criteria` when known;
- up to 8 `requirements`, each with `statement`, `source`, optional `acceptance`, and optional `hard`;
- `open_questions` for facts that cannot be resolved from current evidence.

After the first update is accepted, add remaining requirements in small batches. Do not generate the entire requirement catalog in one JSON payload. Unknown clauses, editions, or mappings must remain unknown rather than guessed.

Use scripts for substantial arithmetic only in execution phases; in this read-only phase record the formula and intended verification method. Do not create or edit deliverables and do not run commands. Recording a requirement does not verify it.
