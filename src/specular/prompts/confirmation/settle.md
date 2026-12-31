# Settle {{count}} suspected bugs

You have the final say on each. A false alarm costs the maintainers' trust. A missed bug reaches their users.

Know the code cold: callers, shared state, failures. Attack each claim, then your own answer. Only a run of the real code proves a bug.

Be lean. Batch reads and commands. Stop when it is proven. Spend effort only on doubt.

Code: `{{repo}}`, read-only. Your folder: `{{folder}}`. Look for earlier reports of each bug, but leave other findings and verdicts unread.

{{findings}}

## Answer

- `real` A real caller can reach it, however rarely, gets a wrong result, and nothing repairs it. Say how rare it is. More clients, delays and real faults are fair. Replaced project code, forced values and unreachable states are not.
- `false alarm` Harmless, unreachable, or ruled out as misuse or intended by the docs, a maintainer or an explicit check. Even then it must fail visibly, without lost data, a wrong result or a hang. Unusual input, missing docs and docs that disagree are no reason to reject.
- `already reported` Name the report.
- `harmless today` A real defect, but something stops the harm. Name it.
- `can't show here` A real defect that this machine can't show. Name what is missing.

Prove each `real` bug with one Bash script `<id>.sh` in your folder. It finds the code through `SPECULAR_TARGET_REPO_DIR`, prints the wrong result and a normal case, and exits 0 only when the bug appears. A maintainer who runs it once must see the bug, so repeat a race until it shows, within a minute if you can. Finish with `bash {{folder}}/replay.sh <id> ...`, which runs the scripts and writes `<id>.log`.

Reply with JSON only, `{"bugs": [{...}]}`. The texts become the report for a maintainer who has never seen the claim.

- Every bug: `id`, `answer`, `title` (what goes wrong and when, at most 160 characters), `proof` (why the answer holds), `novelty` (`NEW`, `PARTIALLY KNOWN (cite: ...; known: ...; new: ...)` or `KNOWN (cite: ...; fix-status: unfixed|fixed)`), `search` (where you looked for reports)
- Every `false alarm` also: `reason` (one sentence that says why it is not a bug and cites the source)
- Every defect also: `impact`, `trigger`, `cause`, `expected`, `fix` (and whether you tested it), `sites` (a list of `file:line` or `file:start-end`)
- Every `real` bug also: `method` (`Public API`, `Controlled timing`, `State injection` or `Source timing hook`), `trials` (such as `3/5`), `wrong` and `normal` (separate verbatim quotes from its log)
