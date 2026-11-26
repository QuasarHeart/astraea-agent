Analyze task requirements and establish the task contract. This phase is read-only except for task-state updates.

Inputs:
- Preserve the original instruction verbatim as the immutable goal.
- Inspect the bootstrap workspace map, likely source files, their revision/version clues, and available tools/MCP capabilities. Read source evidence needed to disambiguate requirements; do not rely on filenames or modification times alone.

Record in task state:
- Deliverables and acceptance criteria, with explicit paths/formats where determinable.
- Requirements with source, revision/version, status, supersession relation, confidence, and testable acceptance condition.
- Hard constraints separately from soft objectives, assumptions, and unknowns.
- Applicable standards only when supported by task evidence; leave unknown clauses/editions unspecified rather than guessing.
- Evidence references and unresolved questions that planning/execution must address.

Persist requirements, standards, assumptions, deliverables, and acceptance criteria with update_task_state. The tool accepts requirement text under statement/description/text and reports accepted/ignored counts. Confirm actual requirements were accepted before ending this phase; a successful tool call alone is not evidence of persistence. Use the source_notes and existing evidence in the current task state instead of rereading a source already inspected, unless its excerpt is absent/truncated or a specific claim needs verification. Do not create/edit deliverables or run commands in this phase. Recording a requirement does not verify it.
