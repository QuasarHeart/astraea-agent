Create a bounded, evidence-led plan for the contracted task. This phase may inspect sources but must not write deliverables or run side-effecting commands.

Use the recorded requirements, `source_notes`, evidence, decisions, and `open_questions`; do not re-read sources already represented by complete excerpts unless a concrete gap exists. `source_note_index` is only a descriptor list; use `source_notes` for full cached content. Do not invent requirements, standards, or project facts. Order work by safety and hard-constraint risk before soft objectives.

Persist 4-7 coarse milestones in one small `update_task_state` call. Use a flat `operations` array; `upsert_plan` is an operation, not a standalone tool. Canonical example:
```json
{
  "operations": [
    {"op": "upsert_plan", "id": "P1", "title": "Inspect authoritative inputs", "verification": "Sources and revisions recorded", "status": "running"},
    {"op": "upsert_plan", "id": "P2", "title": "Produce and verify deliverable", "verification": "Deliverable parses and acceptance checks pass", "status": "pending"}
  ]
}
```
Each operation needs only `title`, `verification`, and optional `id`/`status`. Include parsing, code-based calculation/unit/dimension/formula checks, deliverable creation, and final independent verification. Mark the first milestone running and later milestones pending. Do not call `add_calculation` in this phase: it requires `formula`, `value`, `unit`, and `dimension`. Record planned formulas in milestone `verification` or requirement `acceptance`, and write numeric calculation records only after the execution phase computes them. For quantifiable design work, identify the variables, hard constraints, and objective that will be passed to solve_constraints.
