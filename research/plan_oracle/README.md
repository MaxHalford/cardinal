# DuckDB join-order oracle

Run the original 113 JOB queries on DuckDB v2.0.1
(`8d78114e90a53823803660bf821f6073ac87da8c`).
Use JOB revision `a39603662e023e449cb2121997a5034df9e02ebf`.
Use the DuckDB v1.0 release assets for the IMDb tables. Save the SHA-256
manifest that `research/scripts/fetch_imdb.sh` produces.

## Build and run

Apply the [cost patch](../patches/duckdb-v2.0.1-job-oracle.patch) and the
[cardinality patch](../patches/duckdb-v2.0.1-job-cardinality.patch) to the
pinned DuckDB source. Build the release CLI with Parquet support. Set `duckdb_cli`
to its absolute path. Set `job_queries` to the pinned JOB checkout. Run this
from a scratch directory with room for the Parquet files and database.

```sh
sh /path/to/cardinal/research/scripts/fetch_imdb.sh
for source in data/imdb/*.parquet; do
    table=$(basename "$source" .parquet)
    printf "CREATE TABLE %s AS SELECT * FROM read_parquet('%s');\n" "$table" "$source"
done | "$duckdb_cli" -no-agent -bail imdb.duckdb

python3 /path/to/cardinal/research/plan_oracle/run.py \
    "$duckdb_cli" imdb.duckdb "$job_queries" ranking.jsonl --timeout 15
python3 /path/to/cardinal/research/plan_oracle/replay.py \
    "$duckdb_cli" imdb.duckdb "$job_queries" ranking.jsonl replay.jsonl
```

The runner renames the reserved alias `at` to `at_`. It leaves the query
results and projections intact. Both commands accept `--query` for pilots.
Each run creates a new output file and writes one record per query.

## Ranking

The candidate generator recombines ordered splits observed during stock
planning. It enumerates all recombinations when they fit the budget and
samples deterministically otherwise. The stock plan always enters the set.
DuckDB checks each split and reconstructs the forced tree through its normal
optimizer. Downstream passes choose physical operators and build/probe sides.

The ranking file stores the manifest, physical plans, native scores and
screening samples. It also stores fresh, interleaved confirmation trials for
stock, the native-score winner and the measured winner. A physical plan shared
by two roles is timed once per confirmation trial. The native tie rule
selects stock when it ties for the best score, then uses tree order.

Each timing process prepares the query, runs one warm-up, then profiles the
prepared executions. The runner uses one thread and an 8 GB memory limit.
It records query elapsed time and peak temporary directory usage.
The profiled interval excludes IPC and the initial PREPARE command.
It includes any planning work DuckDB performs during EXECUTE.

## Cost replay

The cache is specific to one query, engine, database and settings. The
request includes ordered child trees, relation occurrence IDs, the join
operator, and predicate occurrence IDs. Each strict pass stops at the first
missing request and records the request before aborting. The next pass reads
the measured cost in seconds. A completed run requires zero misses.

A complete tree runs the original query. A partial tree runs an explicit
inner join over the same relation occurrences. It applies the predicates
from DuckDB's bound graph, including inferred joins whose inputs are present. The consumer counts non-null values
for columns needed above the fragment. The fragment contract can differ from
execution inside a complete plan. Result latency depends on that contract.
The request log records the physical plan fingerprint and timing samples.

The replay file reports budget exhaustion and requests exposed by cost changes.
Replay preparation time includes process startup and tracing. The runtime
samples measure prepared execution. The replay file and its request log
provide the cost inputs for each pass.

## Compare results

Use `summarize.py ranking.jsonl per-query.csv --replay replay.jsonl` to
compare the two passes. The expanded candidate set also includes the
replay winner. The table keeps the original ranking result.

Use `contexts.py ranking.jsonl contexts.jsonl` to identify possible
subtree ranking reversals across parent trees. This screen uses the
candidate timings. Retime each flagged pair before drawing conclusions.

The ranking diagnostic uses up to 16 candidate trees and three trials per
query. Both injection runners have no request budget or process timeout by
default. Optional limits support short pilots.

Use `--resume previous.jsonl` with a new output path to reuse completed
queries and their answers. Keep the prior result file and its companion
`.requests.jsonl` file for the original traces. Use the same binary,
database snapshot, settings, and trial count when resuming. Use
`--verify-measurements` to validate earlier cost measurements against
the reconstructed physical plans.

## Exact cardinality replay

Apply [the cardinality patch](../patches/duckdb-v2.0.1-job-cardinality.patch)
to the same DuckDB release. The cardinality patch also works with the cost patch applied.
Build a separate CLI to preserve the measured-cost executable.

```sh
python3 /path/to/cardinal/research/plan_oracle/cardinality.py \
    "$cardinality_cli" imdb.duckdb "$job_queries" cardinality.jsonl
```

This experiment replaces the output of the join-order cardinality estimator
for each requested relation set. DuckDB retains the native cost formula
and search policy. Scan and column statistics outside this estimator still
use the native logic.

The runner renders each count from the optimizer's trace of bound
relations and predicates. It uses grouped counts to avoid storing
individual join rows. On each replay, planning stops at the first missing
count. The output records counts, the SQL that generated them, and all
unresolved requests. The final pass must use an exact value for every
in-scope request.

Use the `--cardinality cardinality.jsonl` argument to include these results
in the per-query comparison table.

## STATS-CEB

Use benchmark revision `670cb8d4bf4cbfa32f94fdf17f33973d3fd67d1b`.
Load its `datasets/stats_simplified` CSVs with the schema and table order
in `research/scripts/load_stats.sh`. Pass
`workloads/stats_CEB/stats_CEB.sql` as the query input to both runners.
They check query results against the counts in that file. The cost runner
can omit the optional ranking file.

```sh
python3 research/plan_oracle/cardinality.py "$cardinality_cli" stats.duckdb "$stats_queries" stats-cardinality.jsonl
python3 research/plan_oracle/replay.py "$duckdb_cli" stats.duckdb "$stats_queries" stats-replay.jsonl --trials 2
python3 research/plan_oracle/summarize.py stats.csv --cardinality stats-cardinality.jsonl --replay stats-replay.jsonl
```

When stock runs out of memory, the cardinality runner can still validate
and time the exact-count plan. The result records the stock error and
omits the speedup ratio.

Cost replay records a candidate that runs out of memory as infeasible.
DuckDB receives a score above every finite runtime for that candidate.
The request log leaves its measured duration empty. Both treatments
retain the configured memory limit.
