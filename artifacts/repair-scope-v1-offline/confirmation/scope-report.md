# Repair scope review

Artifact kind: preparation; stage: confirmation.
Preparation artifacts contain no experiment results. Unverified evidence is excluded from formal paired cost ratios.

Review public issue and baseline contracts first; then patches and traces; official failure attribution last.

References use path, sha256 and (for traces) one-based event_index. Retain uncertainty; never infer coverage from TODO or tool counts.

Complete cells: 0/20. Unreviewed dimensions: 100.

| Arm | Known resolved / fixed N | Reachable count | Incomplete |
| --- | --- | --- | --- |
| A | 0/10 | [0, 10] | 10 |
| B | 0/10 | [0, 10] | 10 |

| Instance | Pair | A outcome / state | B outcome / state |
| --- | --- | --- | --- |
| astropy__astropy-13398 | unknown | not_run / missing | not_run / missing |
| astropy__astropy-13453 | unknown | not_run / missing | not_run / missing |
| pydata__xarray-3677 | unknown | not_run / missing | not_run / missing |
| pydata__xarray-3993 | unknown | not_run / missing | not_run / missing |
| pytest-dev__pytest-5787 | unknown | not_run / missing | not_run / missing |
| pytest-dev__pytest-7236 | unknown | not_run / missing | not_run / missing |
| sphinx-doc__sphinx-7440 | unknown | not_run / missing | not_run / missing |
| sphinx-doc__sphinx-7889 | unknown | not_run / missing | not_run / missing |
| sympy__sympy-12489 | unknown | not_run / missing | not_run / missing |
| sympy__sympy-13615 | unknown | not_run / missing | not_run / missing |

Cost totals, medians, paired differences, unknown counts and original evidence paths: [component-summary.json](component-summary.json).

Human assessments and separate official failure attribution: [scope-review.jsonl](scope-review.jsonl).

No adoption conclusion is inferred automatically. Diagnostic and confirmation stages remain separate.
