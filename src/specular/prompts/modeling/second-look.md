# What was missed in {{name}}?

Another agent modeled this system and thinks it is done. Find the bugs it missed. Its report, models and findings are in `{{spec_dir}}`, its tests and recordings in `{{folder}}`. The analysis it started from is `{{brief}}`.

Don't repeat or review what it settled, or what a test in the analysis already proved. Look where it didn't: what its checklist marks as not modelled or leaves out, steps its models merge, runs it cut off, builds and options it never tried, code it only read, and what goes wrong once one of its bugs is fixed. Reuse its models and change them where they are too coarse.

A counterexample is a lead. A failing run of the real code is a bug. Finding nothing is a fine answer if you say where you looked.

Be lean. Batch reads and commands. Stop when it is settled. Spend effort only on doubt.

Code: `{{repo}}`, read-only. Copy it into your folder to add pauses or record runs. Run TLC with the `start_tlc` and `wait_tlc` tools if you have them, otherwise with `{{tlc}} -s X.tla -c X.cfg -m 8G -M 4G -o output/X.out` (`-h` lists the options).

Add to the files below and continue the numbering. Leave the other findings as they are, unless you can show that one is wrong.

{{outputs}}