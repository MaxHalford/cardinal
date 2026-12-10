# Exact cardinalities and measured subtree costs in DuckDB and PostgreSQL

**Research record dated 10 December 2026.** The DuckDB experiments and the PostgreSQL exact-cardinality experiments are complete. PostgreSQL measured-cost replay is in progress. This report separates the verified workload results from pilot observations.

Both interventions changed execution time under the tested settings. On DuckDB, substituting measured subtree runtimes reduced the sum of per-query median runtimes by **22.9% on JOB** and **50.8% on STATS-CEB**. Exact cardinalities reduced that sum by **20.0%** and **45.6%**, respectively. On PostgreSQL, exact cardinalities reduced the sum by **37.8% on JOB** and **10.6% on STATS-CEB**. The typical query improved by less than the workload total in several runs. On PostgreSQL STATS-CEB, the median query speedup was 1.014× and a single query accounted for 86% of the total time saved.

## Research question

How much execution time does an optimizer leave on the table because it uses estimated cardinalities or a model of execution cost? The experiment gives the optimizer the answer to a specific question while keeping the rest of the planning pipeline as close to its original configuration as the intervention permits.

| Intervention | Question answered | Treatment |
|---|---|---|
| Ranking complete plans | Which of these complete physical plans ran fastest? | Time a declared candidate set and remeasure the measured winner. |
| Measured subtree costs | How long does this candidate subtree take under a specified execution protocol? | Replace scores at the candidate comparison boundary with measured subtree runtimes. |
| Exact cardinalities | How many rows does this bound logical expression produce on this snapshot? | Replace output row estimates and retain the engine’s cost formulas. |

The initial ranking experiment measured headroom within a fixed candidate set. The main study uses the two injection experiments. They address different questions. A row count is deterministic for a fixed snapshot and expression. A measured cost depends on the physical tree, its consumer, the runtime settings, and timing noise. Neither intervention establishes a globally fastest physical plan. A 1× result can arise from the same plan, equally fast plans, measurement noise, or limits on which plans the search generates and retains.

Leis et al. introduced JOB and used true intermediate cardinalities to investigate optimizer components. The distinction here is that the replay loop follows the optimizer’s evolving requests and executes physical candidate subtrees for the cost experiment. Han et al. introduced STATS-CEB as an end-to-end cardinality estimation benchmark. [JOB paper](https://www.vldb.org/pvldb/vol9/p204-leis.pdf) · [STATS-CEB paper](https://arxiv.org/abs/2109.05877)

## Workloads and experimental controls

- **JOB** uses all 113 queries at commit `a39603662e023e449cb2121997a5034df9e02ebf`. Both engines loaded the same IMDb Parquet input files. DuckDB used tables created from Parquet. PostgreSQL used the benchmark schema, its primary keys and foreign-key-column indexes, then ran `VACUUM (FREEZE, ANALYZE)`. The PostgreSQL loader checks that integer-valued Parquet fields are integral before casting them. [JOB repository](https://github.com/gregrahn/join-order-benchmark/tree/a39603662e023e449cb2121997a5034df9e02ebf)
- **STATS-CEB** uses all 146 queries and `stats_simplified` at commit `670cb8d4bf4cbfa32f94fdf17f33973d3fd67d1b`. The runners check results against the counts published with the workload. [STATS-CEB repository](https://github.com/Nathaniel-Han/End-to-End-CardEst-Benchmark/tree/670cb8d4bf4cbfa32f94fdf17f33973d3fd67d1b)
- **DuckDB** is v2.0.1 at `8d78114e90a53823803660bf821f6073ac87da8c`. The engine used one thread and an 8 GB memory setting. Some JOB and STATS-CEB runs shared the host. Timings use the profiled `EXECUTE` after preparation and warmup. Any work DuckDB performs during that `EXECUTE` can contribute to the timing. The cost and cardinality confirmations used two and three timed trials per arm, respectively. [JOB provenance](data/plan_oracle/provenance.json) · [STATS-CEB provenance](data/plan_oracle/stats/provenance.json)
- **PostgreSQL** is 18.7 at `f5c41f6681c910b3f69951bf6fb97c6d74605d25`. The timed arms ran serially with JIT and GEQO disabled, `work_mem=64MB`, `hash_mem_multiplier=2`, UTC, and a database initialized with the `C` locale. The runner warmed each arm and interleaved three timed trials per arm using a fixed seed. It records `EXPLAIN (ANALYZE, TIMING OFF)` execution time separately from planning, count collection, and process launch. The PostgreSQL memory settings differ in meaning from DuckDB’s memory limit. [JOB manifest](data/pg_oracle/job-cardinality.manifest.json) · [STATS-CEB manifest](data/pg_oracle/stats-cardinality.manifest.json)

All 259 queries use inner joins. They cover joins between repeated occurrences of the same table. The two suites do not exercise coverage of outer, semi, or anti joins. Each reported speedup compares a treatment with its own paired baseline under the same engine and workload settings. The different storage, indexes, settings, and profiling contracts limit comparisons between engines.

The initial feasibility review also considered SQLite. Its loop solver combines setup cost, per-invocation work, and estimated output. The preceding join prefix determines which values drive an inner loop. A SQLite experiment would need a loop-prefix or binding-aware contract. No SQLite benchmark was executed.

## Stop, answer, and replay

1. Start a fresh planning pass with the query’s current oracle cache.
2. At an instrumented hook, return the cached answer if its key matches. On a miss, log the exact request and stop before using a native estimate in its place.
3. Compute the answer on the pinned snapshot. Persist the request, answer, and evidence. Restart planning.
4. Continue until a complete pass selects a plan with zero misses. Verify the result and plan used for the timed trials. Record oracle collection and query execution times separately.

An answer can change which candidates survive. The next pass may therefore ask a new question even when every question from the stock trace already has an answer. DuckDB’s final measured-cost runs recorded 51,775 requests outside the observed native trace on JOB and 2,347 on STATS-CEB, according to the replay records. A successful zero-miss pass covers the requests that reached the instrumented hooks. The engine’s search, pruning rules, and downstream planning decisions still define the scope.

### What the caches identify

| Engine | Treatment | Lookup key | Stored answer |
|---|---|---|---|
| DuckDB | Measured cost | Ordered subtree in postorder, with relation occurrence IDs, recursive operator and predicate IDs, and a generated cross-product marker | Median cumulative runtime of the executed candidate under its measurement protocol |
| DuckDB | Exact cardinality | Join-order optimizer invocation ID and sorted relation occurrence set | Exact logical output count |
| PostgreSQL | Measured cost | Digest of the serialized executable plan, including ordered children, operators, bindings, projections, predicates, and plan metadata | Median startup and total milliseconds |
| PostgreSQL | Exact cardinality | Digest of the deparsed count SQL, including bound table occurrences and restrictions | Exact output count before PostgreSQL’s one-row floor |

For example, `(A ⋈ B) ⋈ C` and `A ⋈ (B ⋈ C)` require separate runtime measurements. A cardinality lookup can share one answer when both represent the same bound logical expression. Aliases identify relation occurrences, so two references to one table stay distinct. DuckDB snapshots child identities at lookup time because later candidates can replace the memo entry for the same relation set.

## DuckDB implementation

The C++ cost patch intercepts the call to `CostModel::ComputeCost` inside `PlanEnumerator::CreateJoinTree`. For an ordinary inner join, the native score adds the two child scores and the estimated output row count. The cost experiment replaces that scalar with an observed cumulative runtime. A complete candidate uses the original query with a forced tree. A partial candidate uses a forced fragment reconstructed from the optimizer’s bound graph, preserves the required columns, and drains its output through count expressions. The runner records the physical plan and uses the median of two timed runs after warmup. Native enumeration, path retention, and downstream physical planning continue to apply. [Native cost formula](https://github.com/duckdb/duckdb/blob/v2.0.1/src/optimizer/join_order/cost_model.cpp) · [Cost replay runner](plan_oracle/replay.py) · [DuckDB patches and runners](https://github.com/MaxHalford/cardinal/pull/5)

The cardinality patch hooks `CardinalityEstimator::EstimateCardinality` ahead of its internal memo. The count solver uses the bound predicates and exact grouped multiplicities. It verifies the final planning pass and checks that any replanning during execution uses oracle answers. The engine still applies its native cost formula. [Cardinality runner](plan_oracle/cardinality.py)

The final cost results use the **bound-predicate** replay. An earlier reconstruction omitted some implied equalities when a fragment excluded the table that connected those equalities in the original SQL. STATS-CEB 027 exposed the difference. The corrected fragment uses the optimizer’s bound restrictions, and its independently checked output count was 272,870,860. The runner only reused earlier timings when it verified the physical plan fingerprint under the corrected protocol. The request budget and timeout from the early pilot were removed from the final runs.

DuckDB measured-cost replay recorded 16 infeasible candidates on STATS-CEB under its memory setting. Three occurred on 058. These entries have an infeasible score and no finite runtime observation. Stock execution of STATS-CEB 107 failed at the same memory setting. Both oracle-selected plans returned its published count, so 107 counts toward treatment coverage and has no paired speedup.

## PostgreSQL implementation

The PostgreSQL 18.7 patch changes the C source. The cardinality hook uses `set_baserel_size_estimates` and `set_joinrel_size_estimates` in `costsize.c`. It deparses the restrictions PostgreSQL bound to the relation and its children, executes an exact count, and injects the row count at that boundary. The log retains zero as the count when appropriate. The planner still applies its native one-row floor. Parameterized estimates and other selectivities used inside native cost formulas remain in place. [PostgreSQL patch](patches/postgresql-18.7-oracle.patch)

The cost hook captures executable serial paths at `add_path()`. PostgreSQL normally uses preliminary native costs in `add_path_precheck()`. The measured-cost arm skips that native-cost precheck because its bounds and measured milliseconds use different units. The later path comparisons still consider pathkeys and dominance. The executor replays the captured physical plan with a discard receiver. It times initialization through the first row and then drains the same executor to record total time through cleanup. The runner checks plan shape and row-count repeatability across one warmup and two timed candidate executions. Upper-path costing still uses PostgreSQL formulas. [Native join-path source](https://github.com/postgres/postgres/blob/REL_18_7/src/backend/optimizer/path/joinpath.c) · [PostgreSQL harness](pg_oracle/README.md) · [PostgreSQL draft PR](https://github.com/MaxHalford/cardinal/pull/6)

Both PostgreSQL cost arms restrict search to **standalone serial paths**. Parameterized paths can use values from an enclosing join. To measure a parameterized index probe, the oracle would need a contract for the outer bindings, repeated keys, rescans, and cache state. An independently executed subtree supplies no such distribution. The PostgreSQL cardinality baseline retains the usual parameterized alternatives under the study settings.

### How exact count collection stayed tractable

For each table occurrence, the solver can group rows by its join columns and retain a count per group. It joins those groups and sums the product of group multiplicities. This preserves the exact count because rows in one group agree on the columns used by the join predicates. For a Cartesian product of disconnected equality components, the collector counts each component independently and multiplies the component counts using PostgreSQL `numeric`.

The PostgreSQL collector reuses answers for identical bound SQL within the same database and run settings. It seeds a new replay with previously verified answers and logs each answer when the planner requests it. It also permits parallel workers and discourages nested loops for count SQL only. The measured benchmark queries keep their original serial settings. On JOB 33a the unfactored count was still executing after 15 minutes. The factored count returned 66,439,397,671 in 2.3 seconds after the restart. The two count forms also agreed on a PostgreSQL fixture with known multiplicities. [Count rewrite](pg_oracle/count_sql.py) · [Regression tests](pg_oracle/test_count_sql.py)

## Verified results

For each query, take the median of its timed executions in each arm. **Median speedup** is the median across queries of baseline divided by treatment. **Workload time** sums the per-query medians, so long queries receive more weight. Only queries with valid timings in both arms enter either comparison. Separately report treatment coverage and infeasible requests.

| Engine and workload | Treatment | Verified / paired queries | Requests answered | Workload time | Time change | Median speedup |
|---|---|---:|---:|---:|---:|---:|
| DuckDB JOB | Measured cost | 113 / 113 | 75,218 | 23.214 → 17.901 s | −22.9% | 1.103× |
| DuckDB JOB | Exact cardinality | 113 / 113 | 13,436 | 22.388 → 17.907 s | −20.0% | 1.096× |
| DuckDB STATS-CEB | Measured cost | 146 / 145 | 8,642 | 250.100 → 122.968 s | −50.8% | 1.241× |
| DuckDB STATS-CEB | Exact cardinality | 146 / 145 | 3,235 | 250.478 → 136.186 s | −45.6% | 1.358× |
| PostgreSQL JOB | Exact cardinality | 113 / 113 | 73,736 | 183.834 → 114.298 s | −37.8% | 1.332× |
| PostgreSQL STATS-CEB | Exact cardinality | 146 / 146 | 3,235 | 2,797.975 → 2,500.123 s | −10.6% | 1.014× |

DuckDB’s two rows for each workload have independently timed baselines. Differences between aggregate treatment times, especially the near-identical times on JOB, do not establish which intervention is better. The measured-cost request count includes infeasible candidates. Request totals include valid cache reuse and count requests at the instrumented boundaries. They are measures of replay coverage, and the engines’ keys identify different things. [DuckDB JOB per-query results](data/plan_oracle/injections-bound.csv) · [DuckDB STATS-CEB per-query results](data/plan_oracle/stats/injections-final.csv) · [PostgreSQL JOB per-query results](data/pg_oracle/job-cardinality.csv) · [PostgreSQL STATS-CEB per-query results](data/pg_oracle/stats-cardinality.csv)

### Cases worth following

- **DuckDB JOB 5a.** Measured costs produced a 6.77× speedup and exact cardinalities produced a 6.86× speedup in their separate paired comparisons. On JOB 11b, exact cardinalities went the other way, from 16.4 to 84.1 ms. Better row estimates can change decisions in either direction under the native cost formula.
- **DuckDB STATS-CEB 058.** The cost replay answered 171 requests and spent 71.9 hours collecting oracle evidence. The selected query then ran in 47.4 seconds, versus 108.4 seconds in the paired baseline. Collection includes warmups and overhead. This query illustrates the difference between the cost of obtaining hindsight and the execution time once the answers exist.
- **PostgreSQL STATS-CEB 058.** Both plans returned 17,849,233,970. The stock plan estimated about 880 million rows at the final merge join. With exact counts, PostgreSQL selected a final hash join and changed the join order. The median fell from 1,107.7 to 851.7 seconds. This single query accounts for 256.0 of the 297.9 seconds saved across STATS-CEB. Removing it leaves a 2.5% drop in the sum of medians.
- **PostgreSQL JOB 29a–29c.** Each query generated 13,248 requests. Median execution times went from 26.0 to 7.5 ms, 18.1 to 6.9 ms, and 560.9 to 18.5 ms, respectively. Exact count execution alone took roughly 10.4, 9.3, and 12.8 hours per query in the request logs. That excludes the repeated planning overhead. JOB 19a went from 239.9 to 872.0 ms under exact cardinality.

### Pilot results and open work

The bounded DuckDB plan-ranking pilot measured 1,447 physical plans across 113 JOB queries. It recorded 102 complete candidate searches and 11 partial searches. The median observed stock-to-best-candidate speedup was about 1.02×. The runner used compatible splits discovered from optimizer traces, a seeded candidate budget, physical plan fingerprints, and fresh confirmation trials. This result bounds hindsight within the measured set and leaves unmeasured plans open. [Ranking records](data/plan_oracle/ranking-v2.jsonl)

At this report’s cutoff, the PostgreSQL measured-cost run had verified **one of 146 STATS-CEB queries**. Query 001 used 14 measured requests and ran in 12.652 ms under the restricted stock baseline and 13.897 ms under the cost treatment. Query 002 was collecting candidate timings. The 113-query JOB cost run remains queued. The single cost result is a validation case for the protocol. It does not provide a workload effect.

## Interpretation and limits

- **The measured-cost oracle measures a concrete execution contract.** A parent can stop early, rescan, supply parameter values, or consume rows through a different pipeline. The partial DuckDB consumer and PostgreSQL discard receiver can reorder candidate runtimes relative to their runtime in a complete plan. The native search may also discard a candidate before a useful parent context exists.
- **Exact cardinalities fix one input to planning.** Selectivity inside physical cost formulas, data distribution, row widths, spills, locality, operator startup, and binding frequency can still influence decisions. Accurate counts can therefore yield a slower plan even when the query returns the same result.
- **Search and ranking are different interventions.** Measured scores change the path through a search with pruning. The ranking pilot chooses among fixed plans. Comparing both can reveal a case worth investigating, but attributing a missed plan to search alone requires holding the candidate space and scorer fixed.
- **Planning and oracle simulation costs matter separately.** An executed-query speedup does not include the time required to obtain its oracle answers. Query 29a generated more than thirteen thousand requests to improve a query that ran in tens of milliseconds. The experiment measures sensitivity to information already available to the planner.
- **Workload scope matters.** These conclusions apply to JOB and STATS-CEB under the pinned engine settings. The cost implementations cover different planner boundaries. Broader claims about PostgreSQL would require parameterized paths measured under real outer bindings and additional workloads that exercise other join types.

## Reproduction and evidence

Use the engine-specific READMEs to build the patched binary, load the pinned inputs, and run the matching suite. Keep the two treatments in separate output directories or namespaces. Preserve the hash manifests, raw request logs, and per-query confirmation samples. Run the coverage checker before aggregating and report the paired denominator with each metric. The PostgreSQL summarizer verifies that a completed query has a final hit trace, that every hit has a logged answer, and that both arms have the expected number of timed trials. [DuckDB runner](plan_oracle/README.md) · [PostgreSQL runner](pg_oracle/README.md) · [PostgreSQL coverage checker](pg_oracle/summarize.py)

The canonical DuckDB records are `replay-bound.jsonl` and `cardinality-unbounded.jsonl` for JOB, and `stats/replay-complete.jsonl` and `stats/cardinality-complete.jsonl` for STATS-CEB under `research/data/plan_oracle/`. Matching request logs are alongside those files or the component runs used to assemble them. The PostgreSQL per-query exact-cardinality CSVs, manifests, and compressed raw logs are under `research/data/pg_oracle/`. The active PostgreSQL cost logs are in `/tmp/cardinal-pg-benchmark-v2/` on the benchmark host. The code review and experiment history are in the [DuckDB PR](https://github.com/MaxHalford/cardinal/pull/5) and [PostgreSQL PR](https://github.com/MaxHalford/cardinal/pull/6).
