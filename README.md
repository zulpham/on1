# postgres-plan-regression-guard

**Your query got 50x slower and nobody changed the SQL. This skill catches that in CI, before production does.**

```bash
npx skills add zulpham/on1
```

```text
$ python3 scripts/plan_guard.py examples/baseline.json examples/current-regressed.json
[FAIL] orders_by_customer (cost 218.01x, time 804.17x, buffers 1050.00x)
       regression: plan shape changed (Index Scan became Seq Scan) and estimated cost rose 218.01x
       regression: actual time rose 804.17x (0.12ms -> 96.50ms)
       regression: shared buffers touched rose 1050.00x
       warning: new sequential scan on: orders
[ok  ] recent_orders (cost 1.20x, time 1.20x, buffers 1.11x)

1 regression(s), 1 ok
```

## Why

PostgreSQL plans flip silently: statistics shift after `ANALYZE`, a migration
drops an index, a backfill changes selectivity — and the same SQL text now
runs a sequential scan. `pg_stat_statements` shows the slowdown but says
nothing about the plan. The proof is a before/after diff, and nobody keeps
the "before".

This agent skill keeps the before:

1. **Baseline** — capture `EXPLAIN (FORMAT JSON)` for your critical queries on
   production-like data; commit the file next to your migrations.
2. **Diff** — a stdlib-only Python guard compares plan *shape* semantically
   (node types, indexes, join types; parameter literals normalized), plus
   estimated cost, actual time, and shared buffers.
3. **Gate** — CI fails the deploy on a real regression and passes benign
   drift. A guarded query missing from the capture fails closed.
4. **Refresh** — baselines change only in a reviewed pull request, after the
   cause is named. Never auto-refreshed to make CI green.

## Install

```bash
npx skills add zulpham/on1
```

Works with Claude Code, Codex, Cursor, and other agents that read `SKILL.md`.
The bundled guard also runs standalone, no agent required:

```bash
python3 scripts/plan_guard.py baselines/plans.json current/plans.json
python3 scripts/plan_guard.py --help   # thresholds: cost, time, buffers
```

Exit codes: `0` no regression, `1` regression found, `2` input error.
`--json` for machine-readable output.

## Try the examples

```bash
python3 scripts/plan_guard.py examples/baseline.json examples/current-benign.json
# 0 regression(s), 2 ok  — cost drifted 1.20x, shape held, deploy proceeds

python3 -m unittest discover -s tests -v
# 10 eval cases: identical, index-to-seq-scan regression, benign drift,
# missing query fails closed, small-time wobble, parameter literals, and
# malformed/empty/cost-less input rejected instead of passing.
# Agent-behavior evals, including the refusal cases, are in EVALS.md.
```

## Safety

The guard never connects to a database, never reads credentials, and never
sends data anywhere — it compares two JSON files you captured. The skill
teaches the capture discipline that keeps you safe: `EXPLAIN ANALYZE`
executes the statement, so writes are captured only inside a rolled-back
transaction on a replica or staging snapshot, with `statement_timeout` set.

## Version

v1.0.0 — see [CHANGELOG.md](CHANGELOG.md).

## License

MIT — see [LICENSE](LICENSE).

---

Built and evaluated in the open as part of a 30-day SKILL.md experiment; the
research log, including hypotheses that were killed and why, is published at
[zulpham/l0g](https://github.com/zulpham/l0g).
