# Repair scope review

Artifact kind: preparation; stage: diagnostic.
Preparation artifacts contain no experiment results. Unverified evidence is excluded from formal paired cost ratios.

Review public issue and baseline contracts first; then patches and traces; official failure attribution last.

References use path, sha256 and (for traces) one-based event_index. Retain uncertainty; never infer coverage from TODO or tool counts.

Complete cells: 0/16. Unreviewed dimensions: 80.

| Arm | Known resolved / fixed N | Reachable count | Incomplete |
| --- | --- | --- | --- |
| A | 0/8 | [0, 8] | 8 |
| B | 0/8 | [0, 8] | 8 |

| Instance | Pair | A outcome / state | B outcome / state |
| --- | --- | --- | --- |
| astropy__astropy-14365 | unknown | not_run / missing | not_run / missing |
| pydata__xarray-6992 | unknown | not_run / missing | not_run / missing |
| pytest-dev__pytest-7205 | unknown | not_run / missing | not_run / missing |
| pytest-dev__pytest-5840 | unknown | not_run / missing | not_run / missing |
| sphinx-doc__sphinx-7590 | unknown | not_run / missing | not_run / missing |
| sympy__sympy-13852 | unknown | not_run / missing | not_run / missing |
| astropy__astropy-13977 | unknown | not_run / missing | not_run / missing |
| pytest-dev__pytest-10051 | unknown | not_run / missing | not_run / missing |

Cost totals, medians, paired differences, unknown counts and original evidence paths: [component-summary.json](component-summary.json).

Human assessments and separate official failure attribution: [scope-review.jsonl](scope-review.jsonl).

No adoption conclusion is inferred automatically. Diagnostic and confirmation stages remain separate.
