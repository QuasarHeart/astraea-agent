Analyze task requirements and establish a minimum viable task contract. This phase is read-only except for task-state updates.

The original instruction is already preserved verbatim in `TaskState.instruction` and `TaskContract.goal`. Do not copy it into the state update or invent a second immutable-goal field.

Inspect the workspace map and source evidence needed to disambiguate requirements. Use existing `source_notes` before rereading a file. Do not rely on filenames or modification times alone.

Write a small first `update_task_state` call with a flat `operations` array. `set_contract`, `upsert_requirement`, and `add_open_question` are operation names inside that array, not standalone tools. Do not call tools named `add_evidence`, `add_lesson`, `set_contract`, or `upsert_requirement`.

Canonical example:
```json
{
  "operations": [
    {"op": "set_contract", "deliverables": ["report.md"], "acceptance_criteria": ["Report exists and parses"]},
    {"op": "upsert_requirement", "id": "R1", "statement": "Submit the report", "source": "task instruction", "acceptance": "Report exists and parses", "hard": true},
    {"op": "add_open_question", "text": "Which source revision governs?"}
  ]
}
```

Use `upsert_requirement` with `statement`, `source`, optional `id`, optional `acceptance`, and optional `hard`; use stable IDs so later verification can update the constraint ledger. Deliverable entries must be paths only, or objects with separate `path` and optional `description` fields; never append prose to a path.

Submit at most 8 operations per call and at most one `update_task_state` call per model turn. If you also read or search files in a turn, do not update state in that same turn: inspect the tool results first, then write state in the next turn. Each operation contains only its own fields; do not emit unrelated null fields. Unknown clauses, editions, or mappings must remain unknown rather than guessed.

Use scripts for substantial arithmetic only in execution phases; in this read-only phase record the formula and intended verification method. Do not create or edit deliverables and do not run commands. Recording a requirement does not verify it; leave its verification status unknown until execution evidence exists.
