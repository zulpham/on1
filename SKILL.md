---
name: postgres-plan-regression-guard
description: Catch PostgreSQL query plan regressions in CI before they reach production. Use when a query got slower after a deploy, migration, ANALYZE, or index change with no SQL change; when setting up EXPLAIN baselines for critical queries; or when reviewing whether a plan change is a regression or benign. Captures committed EXPLAIN (FORMAT JSON) baselines, diffs plan shape semantically, and gates on shape change plus cost, actual time, and buffer growth — never on raw planner cost alone.
---

# PostgreSQL Plan Regression Guard

The most frustrating slow query is the one nobody edited. The SQL text is
unchanged, but statistics shifted, an index was dropped, or data distribution
moved, and the planner silently chose a worse plan. `pg_stat_statements`
shows the slowdown; it says nothing about the plan. The only proof is a
before/after diff — and nobody keeps the "before".

This skill keeps the before. It is a temporal guard, not a plan reader:
committed baseline → semantic plan diff → CI gate → reviewed baseline refresh.

## The workflow

### 1. Pick the queries worth guarding

Guard the few queries whose regression would page someone: checkout, login,
the dashboard query, the nightly job's hot path. Five to twenty queries, not
the whole schema. A gate that guards everything gets deleted the first time
it cries wolf.

### 2. Capture baselines on representative data

Plans depend on data volume and distribution. A baseline captured on an empty
dev database guards nothing. Capture against production-like data (a restored
snapshot, a seeded staging database at realistic scale), after `ANALYZE`, with
representative parameter values:

```sql
EXPLAIN (FORMAT JSON, COSTS, BUFFERS)
SELECT * FROM orders WHERE customer_id = 42 ORDER BY created_at DESC LIMIT 50;
```

Store one JSON file mapping query name → raw EXPLAIN output, committed to the
repository next to the migrations it guards:

```json
{
  "orders_by_customer": [ { "Plan": { "Node Type": "Index Scan", "...": "..." } } ],
  "recent_orders":      [ { "Plan": { "Node Type": "Index Scan", "...": "..." } } ]
}
```

Add `ANALYZE` to the capture only on a safe environment (see Safety). Without
it you still get shape and estimated cost; with it you also get actual time
and buffers, which are the metrics that cannot lie. Never capture with
`COSTS OFF`: the guard rejects cost-less plans as input errors, because a
shape change without cost cannot be judged.

Assemble the mapping mechanically, not by hand — one `psql` call per query,
merged with `jq`:

```bash
psql "$DATABASE_URL" -Atc "EXPLAIN (FORMAT JSON, COSTS, BUFFERS) SELECT ..." \
  | jq --arg name orders_by_customer '{($name): .}' > /tmp/one.json
jq -s 'add' /tmp/one.json /tmp/two.json > baselines/plans.json
```

Actual time from a single capture is noisy in CI. The guard's 10ms delta
floor absorbs small-query wobble; for queries near that floor, capture three
times and keep the median run's file, or gate on shape + buffers and treat
time as advisory (`--time-ratio` set high).

### 3. Gate in CI

After migrations run against the staging database, capture the same queries
the same way and compare:

```bash
python3 scripts/plan_guard.py baselines/plans.json current/plans.json
# exit 0 = no regression, 1 = regression (block the deploy), 2 = input error
```

`scripts/plan_guard.py` is stdlib-only Python: no database connection, no
network, no credentials. It reads the two files you captured and decides:

- **Shape changed and estimated cost rose ≥ 1.5x** → regression. Shape is the
  planner's decision tree (node types, relations, indexes, join types, sort
  and group keys, conditions with literals normalized), so
  `customer_id = 42` vs `customer_id = 43` is the same shape, while
  Index Scan → Seq Scan is not.
- **Same shape, cost rose ≥ 3x** → regression: statistics or data volume
  shifted under an unchanged decision.
- **Actual time rose ≥ 2x with at least 10ms absolute delta** → regression.
  The delta floor exists so a 0.05ms → 0.4ms wobble never blocks a deploy.
- **Shared buffers touched rose ≥ 2x** → regression, even if the cache made
  it look fast today.
- **A guarded query missing from the current capture** → regression. The gate
  fails closed; a vanished query is exactly how a regression hides.
- Shape changed but cost did not rise → warning, not failure. Review it, and
  if the new plan is genuinely better or equivalent, refresh the baseline in
  the same pull request so the change is reviewed by a human, in the open.

Tune thresholds with `--cost-ratio`, `--hard-cost-ratio`, `--time-ratio`,
`--min-time-delta-ms`, `--buffer-ratio`. Use `--json` for machine-readable
output.

### 4. When the gate fires, diagnose before you refresh

Never refresh a baseline just to make CI green. That converts the guard into
a rubber stamp and destroys the evidence. Instead, in order:

1. **Statistics**: was `ANALYZE` run after the migration or bulk load? Stale
   statistics are the most common cause of a sudden plan flip. Check
   `pg_stats` row estimates against reality for the relations in the diff.
2. **Indexes**: did the migration drop, rename, or invalidate an index the
   baseline plan used? Is a new index competing and losing?
3. **Data distribution**: did a backfill change selectivity (one tenant now
   holds 40% of rows)? The planner may be right and the query may need a
   different shape — that is a finding, not a nuisance.
4. **Parameters**: prepared statements can flip between custom and generic
   plans. Capture with the parameter values production actually sends,
   including the skewed ones.
5. **Settings**: `work_mem`, `random_page_cost`, `enable_seqscan` and friends
   differ between environments. A baseline captured under different settings
   than CI will flap forever; pin the settings in both places.

Only after the cause is named does the baseline get refreshed — in the pull
request, with the reason in the commit message.

## Safety rules (non-negotiable)

- `EXPLAIN ANALYZE` **executes** the statement. Never run it on `INSERT`,
  `UPDATE`, `DELETE`, or DDL against production, and never on a write
  statement anywhere outside a transaction you roll back:

  ```sql
  BEGIN;
  SET LOCAL statement_timeout = '5s';
  EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) UPDATE ...;
  ROLLBACK;
  ```

- Prefer a read-only role and a replica or staging snapshot for captures.
  Set `statement_timeout` on every capture session.
- Plan JSON can contain literal values from your queries (customer IDs,
  emails in filters). Review baselines before committing them to a public
  repository; use synthetic parameter values for captures you publish.
- This skill never connects to a database, never reads credentials, and never
  sends data anywhere. Captures are files you produce; the guard only reads
  them.

## Refusals

Refuse, and offer the safe alternative, when asked to:

- auto-refresh baselines in CI so the gate always passes (offer: reviewed
  refresh in the pull request, with the diagnosed cause);
- run `EXPLAIN ANALYZE` on a write statement against production (offer:
  rollback-wrapped capture on a replica or staging snapshot);
- disable the gate because it fired (offer: diagnose with the checklist
  above; a firing gate is the product working).

## What this skill is not

It does not read a single plan and prescribe indexes — that is a different,
well-served job. It guards plan *stability over time*: the baseline lifecycle,
the semantic diff, and the gate. If there is no baseline yet, the first task
is capturing one on representative data, not tuning thresholds.
