Build the engineering task contract for this task.

Objective:
Capture the task exactly as stated, with every requirement traceable to a
source, so later phases can execute and verify against it.

Instructions:
1. Preserve the original task goal verbatim; do not narrow its scope.
2. Extract requirements from the current workspace files; record each
   requirement's source, version, status, and replacement relation.
3. Separate hard constraints, soft objectives, assumptions, and acceptance
   criteria.
4. Register applicable standards with code, version, clause, source, and
   applicability. Mark a clause unknown when it is not provided.
5. State deliverable paths or formats explicitly.

Success criteria:
- At least one deliverable is registered.
- Every hard constraint is registered with a source.
- No standard clause is guessed.

Constraints:
- Use `update_task_state` to write requirements, standards, and contract.
- Do not perform file or command side effects in this phase.
