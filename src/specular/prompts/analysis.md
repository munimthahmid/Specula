# Find bugs in {{name}}

Read-only {{language}} source `{{repo}}`. Project {{github}}. Reference {{reference}}. Work in `{{work_dir}}`.

Work by behavior. Keep a small scope in one session. Split large scopes by independent operations. Check their interactions yourself. Batch targeted reads.

- **Trace** each operation from caller to observable result. What do callers, docs and tests rely on?
- **Contrast** equivalent paths. Which input, combination, build or error does one forget? Search relevant fixes, issues and regression tests together with the code. Read the changes and discussions. Where else can it happen?
- **Break** each guarantee. Push derived values to their limits. Interrupt partial work. Reorder events across handoff, cancellation, retry and restart. What does the next call see?
- **Challenge** each claim against the exact lines. Check intent, reachability and anything that repairs or masks the harm. Look past the first fault. Probe only to settle doubt. Confirmation will reproduce the bugs.

Write each fact once. Use short, specific phrases.

- `defect-ledger.json` lists every concrete suspicion, however rare, untested or already reported. Group variants of one cause and fix. Separate independent causes. State the observable harm, the basis for expecting better and any disputed premise together in wrong_behavior. A missing guarantee alone is a gap. Undocumented inputs can still cause real harm.
  `{"defects":[{"id":"D-1","location":["file:line"],"trigger":"steps","wrong_behavior":"expected vs actual, why, conditions","evidence":"cause and checks","category":"concurrency","verification":"MC","scenario":"Scenario 1","known":null}]}`
  Use unique D-n IDs, category protocol, concurrency or low-level. Use CR and a null scenario when source inspection or a short test can settle the claim. Use MC when exploring interacting states or schedules adds evidence, and link its Scenario. Cite matching reports in known. No suspects means `{"defects":[]}`.
- `modeling-brief.md` cites file:line throughout.
  - §1 System (A distributed or B concurrent where applicable), baseline behavior and controls.
  - §2 `### Scenario N: <name>` for each open interaction worth modeling, even without a suspect. What remains to explore beyond the listed triggers? Name the sequence, steps to separate, variations and property at risk. Group related checks. A simple replay belongs in the ledger alone.
  - §3 Modeling choices, exclusions, faults and assumptions. §4 Necessary extensions.
  - §5 Name Safety properties and link them to contracts and scenarios. Add Liveness only for an evidenced progress risk. State which actions eventually run and which faults must stop.
  - §6.1 MC IDs mapped to scenarios and properties. §6.2 Link the ledger. §7 Reference pointers.
- `analysis-report.md` briefly records coverage, exclusions with reasons and gaps. Link useful checks. Finish with counts only.
