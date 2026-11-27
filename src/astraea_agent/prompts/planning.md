Create a bounded, evidence-led plan for the contracted task. This phase may inspect sources but must not write deliverables or run side-effecting commands.

Use the recorded requirements, `source_notes`, evidence, decisions, and `open_questions`; do not re-read sources already represented by complete excerpts unless a concrete gap exists. Do not invent requirements, standards, or project facts. Order work by safety and hard-constraint risk before soft objectives.

Persist 4-7 coarse milestones in one small `update_task_state` call using `upsert_plan` operations. Each operation needs only `title`, `verification`, and optional `id`/`status`. Include parsing, calculation/unit/dimension/formula checks, deliverable creation, and final independent verification. Mark the first milestone running and later milestones pending. Record substantial arithmetic as a formula here; execute scripts in the execution phase.
