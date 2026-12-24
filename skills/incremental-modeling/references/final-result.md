# Final Incremental Result

Write `spec/final-result.json` in the working output directory. Keep narrative fields short and plain text; detailed reasoning belongs in the linked evidence. Use the run ID provided by the task.

```json
{
  "version": 1,
  "run_id": "<current-run-id>",
  "summary": "Updated the model and harness; the admission defect remains present.",
  "validation_limits": ["The bounded model-checking campaign did not exhaust its queue."],
  "findings": [
    {
      "id": "CR-3",
      "title": "Configuration admission released before application",
      "status": "REPRODUCED",
      "source": "code-review",
      "cause": "Advance moves the admission cursor before membership application.",
      "trigger": "Advance the first entry, then propose a second before applying the first.",
      "consequence": "A second membership change commits before the first takes effect.",
      "severity": "High",
      "likelihood": "Medium",
      "conditions": "A second change must arrive before the first takes effect.",
      "evidence": ["spec/confirmation-CR-3.md"],
      "persistence": {
        "sites": ["raft.go:advance"],
        "premises": ["The caller contract permits acknowledgement before membership application."],
        "dependencies": [{"root": "source", "path": "raft.go"}]
      }
    }
  ]
}
```

For a current confirmation, `id`, `title`, `status`, `source`, `cause`, `trigger`, `consequence`, and `evidence` are required. `source` is `model-checking` only for an actual model-checking counterexample; otherwise use `code-review`. Use the final confirmation status, including any completed debate or repair. New findings need unused IDs; reanalysis of the same historical issue keeps its ID. `FIXED` and other dispositions use the same fields and cite the evidence supporting that conclusion.

Evidence paths must identify existing nonempty files under `spec/`, `harness/`, or `traces/`, or top-level Markdown files. Do not cite the generated final reports as their own confirmation evidence. Keep reproduction commands, observed outcomes, and source identity in the evidence.

First assess `severity` (`Critical`, `High`, `Medium`, or `Low`) for `REPRODUCED`, `ENV_LIMITED` and `MASKED` using the [severity rubric](../../bug-classification/guide.md#severity-rubric). Explain the impact in `consequence`. Omitted severity is shown as unassessed.

Then, for each `REPRODUCED` bug only, use the [likelihood rubric](../../bug-classification/guide.md#likelihood-rubric) to rate how easily a user can hit it. Set `likelihood` to `High`, `Medium` or `Low` and explain the required `conditions` in one sentence. Rate every reproduced bug. If the evidence leaves room for doubt, choose the best-supported level and explain the uncertainty in `conditions`. Do not change severity based on likelihood. Keep ratings in their own fields, not in the narrative.

`persistence` is optional. For automatic reuse, supply the applicable `premises` and relevant `dependencies` using the existing [Persistent Findings selectors](../../bug-confirmation/references/persistent-findings.md). Optional `sites`, `actions`, and `invariants` help matching; model-linked findings also need model dependencies. The tool computes hashes, source identity, and the historical-record revision binding. Missing or invalid reuse metadata leaves the current conclusion intact and marks the record **not automatically reusable**.

To reuse a historical conclusion instead of confirming it again, use a short entry:

```json
{"id": "CR-3", "reuse": "Same mechanism and consequence; the caller contract and reachability premises still apply."}
```

The command checks the historical record and dependencies and generates the reuse receipt. Do not copy the original conclusion into this entry or relabel it as a current reproduction. A failed applicability check requires targeted reanalysis; it does not silently reuse stale evidence.

Omit `likelihood` and `conditions` on reuse. The command keeps the previous severity of any reused finding if you omit `severity`. For a previously reproduced bug, it also retains the original likelihood and conditions when available. If the trigger or its prerequisites changed, reassess the bug instead of reusing it.

Include every prior unresolved finding, even if no new defect was found. Use `"findings": []` only when there are no new or prior unresolved findings. An omitted prior defect is not considered fixed.

Generate and validate the final outputs:

```bash
specular ci-result --work=/path/to/current/.specular-output
```

This creates `ci-report.md`, `confirmed-bugs.md` with any available ratings, `ci-verdict.json` and the internal reporting and persistence records. Generated files are overwritten on each invocation; edit only the final result and its evidence. The command returns success even when the valid CI verdict is FAIL. Core input errors return failure with a correction message. After an interruption, use the normal manual resume; no automatic correction loop is added.
