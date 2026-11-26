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

Use update_task_state to persist requirements, standards, assumptions, deliverables, and acceptance criteria. Do not create/edit deliverable files or run commands in this phase. Do not claim a requirement is verified merely because it was recorded.
