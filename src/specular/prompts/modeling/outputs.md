## Leave behind

In `{{spec_dir}}`:

- The models and configs, and under `output/` the TLC output behind every result.
- `bug-report.md`, short. First a checklist with one line for every open question and every assert in the code (`file:line`): `holds`, `breaks` or `not modelled`, with the reason. Then what was checked (bounds, states, finished or cut off) and what the models leave out.
- `findings.json`: `{"schema_version": "2", "workflow_complete": true, "findings": [{...}]}`. Set `workflow_complete` to true only when every open question has an answer. List only defects that a model shows and the code confirms.

In your folder, one Bash script `<id>.sh` for each `real` bug. It finds the code through `SPECULAR_TARGET_REPO_DIR`, builds in a temporary folder, prints the wrong result and a normal case, and exits 0 only when the bug appears. A maintainer who runs it once must see the bug, so repeat a race until it shows, within a minute if you can. Pauses are fair where the system could stall a thread. An injected state is fair only if the real code can reach it, and you say how. Replaced project code is not. Finish with `bash {{folder}}/replay.sh <id> ...`, which runs the scripts and writes `<id>.log`.

Each finding has

- `id` (`MC-1`, `MC-2`, ...), `source` (`model-checking`), `invariant`, `config`, `counterexample` (its TLC output, as a path from `{{work_dir}}`), `affected_code` and `sites` (lists of `file:line` or `file:start-end`), `summary` (the order of events, step by step)
- `answer`: `real`, `harmless today` (something stops the harm, name it) or `can't show here` (name what this machine is missing)
- `title` (what goes wrong and when, at most 160 characters), `proof` (why the answer holds), `impact`, `trigger`, `cause`, `expected`, `fix` (and whether it held in the model and on the code)
- `novelty` (`NEW`, `PARTIALLY KNOWN (cite: ...; known: ...; new: ...)` or `KNOWN (cite: ...; fix-status: unfixed|fixed)`), `search` (where you looked for reports)
- For a `real` bug also `method` (`Public API`, `Controlled timing`, `State injection` or `Source timing hook`), `trials` (such as `3/5`), `wrong` and `normal` (separate verbatim quotes from its log)
