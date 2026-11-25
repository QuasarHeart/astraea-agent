Create a bounded engineering execution plan for this task.

Objective:
Produce a plan that resolves safety, feasibility, and hard constraints first,
then optimizes cost or performance, and that converges within the soft budget.

Instructions:
1. For each step, state its input evidence, action, expected output, and
   verification method.
2. Schedule explicit steps for parsing PDF, Excel, EML, CAD, and image inputs.
3. Schedule unit, dimension, formula, and standard checks for key calculations.
4. Schedule existence, format, size, and content checks for deliverables.
5. Keep the plan bounded and acyclic.

Success criteria:
- Every step names its evidence, action, output, and verification method.
- No step relies on an unregistered requirement or guessed standard clause.

Constraints:
- Use `update_task_state` to write the plan; do not write files or run commands
  in this phase.
