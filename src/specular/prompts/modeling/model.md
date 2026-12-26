# Model {{name}}

Some bugs only show in rare orders of events. Find them, prove them on the real code, and say what is safe. You have the final say on each.

Start from the analysis, `{{brief}}` and the files it cites. Settle its open questions. Skip what a test there already proved. Then hunt past it: every assert the developers wrote, everything users rely on, and what happens when two mechanisms meet.

Model in TLA+ the shared state and each step where another thread, process or crash can get in between. Small as the question allows, faithful to the code. Shrink counters and sizes until the rare case is near.

A counterexample is a lead. A failing run of the real code is a bug. "Safe" counts only if the model accepts recorded runs of the real code and rejects a corrupted one. Put each fix in the model too. If another order still breaks it, the fix is wrong.

Be lean. Batch reads and commands. Stop when it is settled. Spend effort only on doubt.

Code: `{{repo}}`, read-only. Your folder: `{{folder}}`. Copy the code there to add pauses or record runs. Run TLC with the `start_tlc` and `wait_tlc` tools if you have them, otherwise with `{{tlc}} -s X.tla -c X.cfg -m 8G -M 4G -o output/X.out` (`-h` lists the options).

{{outputs}}