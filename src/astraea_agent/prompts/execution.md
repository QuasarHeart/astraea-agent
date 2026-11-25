Execute this PLE engineering task end to end.

Objective:
Produce the contracted deliverables with evidence for every important
conclusion, and stop when the work is verifiably complete.

Instructions:
1. Survey the workspace: identify input files, available programs, and task
   MCP capabilities.
2. Build the delivery contract; register hard constraints, soft objectives,
   assumptions, and acceptance criteria.
3. Create a bounded plan, then execute it with tools.
4. Maintain constraints, evidence, plan, decisions, calculation ledger, and
   delivery list continuously via `update_task_state`.
5. Cross-check key calculations; check deliverables for existence, format,
   units, and content.
6. Read artifact metadata, quantities, and warnings from tool receipts and
   act on them.
7. When a tool fails, diagnose the cause first; do not repeat the same
   side effect.
8. When a reusable lesson emerges, call `record_lesson`; never record task
   answers.
9. Write large files in multiple calls: first `append=false`, then
   `append=true`, at most about 20000 characters per call.

Stopping conditions:
- Stop when every contracted deliverable exists and its key results are
  verified, or when the budget forces convergence.
- When no further tool call is needed, state what was completed, the output
  paths, verification results, and unresolved items.
