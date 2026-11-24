# Reviewer output format

One JSON object per line, written to the output file named in the brief. No other output file.

```json
{"role": "reviewer-conformance", "severity": "must", "category": "Duplicates an existing helper, constant or rule",
 "file": "apps/api/src/app/modules/x/x.service.ts", "line": 42, "summary": "One sentence: the defect.",
 "rule_ref": "CS-05", "counterexample": "libs/utils/src/is-unique-constraint-error.ts",
 "failure_scenario": null}
```

- `severity`: `must` (a defect or a broken written rule), `nit` (taste, non-blocking), `question`.
- `category`: exactly one category name from `ledger/taxonomy.md`.
- `rule_ref`: a guide item id when a written item is broken, else null.
- `counterexample`: the path of the existing code the change should have used or followed, else null.
- `failure_scenario`: inputs or state → wrong output, crash or lost data, verified by reading the code,
  else null.
- A `must` finding carries at least one of `rule_ref`, `counterexample`, `failure_scenario`; otherwise
  report it as a `nit` or drop it.
- Report an empty file when there is nothing to report; do not invent findings to fill it.

Verifier lines add `"verdict": "confirmed" | "plausible" | "rejected"`, `"evidence"` (what in the code
supports or refutes it) and `"duplicates"` (the indexes of merged findings).
