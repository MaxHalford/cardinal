# PostgreSQL join-order oracles

Use PostgreSQL 18.7 at `f5c41f6681c910b3f69951bf6fb97c6d74605d25`.
Apply [the planner patch](../patches/postgresql-18.7-oracle.patch) before the build.
Use JOB at `a39603662e023e449cb2121997a5034df9e02ebf` and STATS-CEB at
`670cb8d4bf4cbfa32f94fdf17f33973d3fd67d1b`.

## Treatments

- **Exact cardinality.** Replace row estimates for base relations and inner join
  relations in `costsize.c`. Execute exact counts for the bound restrictions
  of each requested relation. Group join inputs by the columns in their join
  predicates and multiply group multiplicities using PostgreSQL `numeric`.
  Count disconnected equality components separately and multiply their counts.
  Preserve the native one-row floor for zero. Retain the native cost model.
  Seed replay with counts for identical bound SQL from the same benchmark
  database. Record each reused answer when PostgreSQL requests it.
  The collector discourages nested loops and allows up to four parallel
  workers for grouped counts. The request log records the settings.
  Benchmark queries use their original serial settings.
  The treatment covers unparameterized logical output counts. Other statistics,
  parameterized row estimates, and selectivity estimates inside cost formulas
  remain native.
- **Measured cost.** Capture the executable plan for each standalone serial
  candidate at `add_path`. Store the hash of the serialized plan as the key.
  The key includes physical operators, ordered children, target expressions,
  predicates, bindings, and plan metadata. Execute the captured subtree with
  PostgreSQL's discard receiver. Measure startup through the first row and
  total time through executor cleanup. Use one warmup and two timed executions.
  Replace both path costs with the median times in milliseconds.

Cost replay admits standalone paths in both arms. PostgreSQL also generates
parameterized paths, which can read bindings from an enclosing join. Their
runtime depends on the outer plan and the frequency of each binding. This
protocol excludes those paths from both cost arms. Report that comparison as
**measured costs for standalone paths**. The unrestricted PostgreSQL baseline
belongs to the cardinality treatment.

The cost treatment skips native cost prechecks, because their units differ
from milliseconds. PostgreSQL still compares pathkeys, uses its dominance
rules, and enumerates its usual relation subsets. Measurements cover
base and join candidates. Upper-path costing still uses PostgreSQL formulas.
The benchmark compares the final plans by complete-query execution time.
A parent may consume or rescan an input differently from the discard receiver.

## Reproduce

1. Build the patched source with a separate installation prefix. Create a
   disposable cluster with locale `C` and encoding `UTF8`. Start the server on
   a private Unix socket. Use a dedicated benchmark role with superuser access.
   The patch allows that role to load trusted captured plans from local files.
2. Run `load.py --help` for the loader arguments. For JOB, supply the same
   Parquet files as the DuckDB experiment, plus JOB's `schema.sql` and
   `fkindexes.sql`. For STATS-CEB, supply `datasets/stats_simplified` and its
   `stats.sql`. The loader records hashes and row counts. It runs
   `VACUUM (FREEZE, ANALYZE)` after loading each database.
3. Set `PGHOST`, `PGPORT`, and `PGORACLE_OUTPUT`. Run `sh run_all.sh` with
   the arguments in its usage message. Use the SHA-256 digest of the server
   binary as the build ID. The runner uses one backend per query without
   parallel query or JIT, disables GEQO, and sets `work_mem` to 64 MB.
4. Run `summarize.py RESULTS_DIR coverage.csv` to see per-query coverage.
   Compare the median
   `Execution Time` for each pair of trial sets. Use the request log to
   report oracle collection time separately. Run `run.py --query ID` to
   repeat an incomplete query with the same settings and output directory.

Both treatments stop planning at the first missing answer and restart after
each new answer. A successful replay must log a final pass with zero misses.
The runner also verifies result equality and checks STATS-CEB results against
the published counts. It verifies the plan shape on each execution. Runs have
no request or statement time limit. Record failures and unfinished queries
when reporting coverage.
