#!/usr/bin/env python3
"""Replay PostgreSQL base and inner-join row counts on JOB and STATS-CEB."""

import argparse
import csv
import hashlib
import json
from pathlib import Path
import random
import re
import subprocess
from time import perf_counter

from count_sql import split_components


SETTINGS = {
    "jit": "off",
    "max_parallel_workers_per_gather": "0",
    "geqo": "off",
    "work_mem": "64MB",
    "hash_mem_multiplier": "2",
    "statement_timeout": "0",
    "lock_timeout": "0",
    "DateStyle": "ISO,YMD",
    "TimeZone": "UTC",
}
MISS = re.compile(r'^ERROR:  cardinal oracle miss ([0-9a-f]{32})\nDETAIL:  (.+)$', re.M)
HIT = re.compile(r'^DEBUG:  cardinal oracle hit ([0-9a-f]{32})$', re.M)
COST_MISS = re.compile(r'^ERROR:  cardinal cost miss ([0-9a-f]{32})\nDETAIL:  (.+)$', re.M)
COST_HIT = re.compile(r'^DEBUG:  cardinal cost hit ([0-9a-f]{32})$', re.M)
EXPLAIN = "EXPLAIN (FORMAT JSON, VERBOSE, SETTINGS)"
ANALYZE = "EXPLAIN (ANALYZE, FORMAT JSON, VERBOSE, SETTINGS, TIMING OFF, BUFFERS)"
MEASURE_PATH = "EXPLAIN (ANALYZE, FORMAT JSON, VERBOSE, SETTINGS, TIMING OFF, BUFFERS OFF)"
STANDALONE = {"cardinal_oracle.standalone": "on"}
COUNT_SETTINGS = {"enable_nestloop": "off", "max_parallel_workers_per_gather": "4"}


def run_sql(args, sql, counts=None, trace=False, extra=None):
    settings = SETTINGS.copy()
    settings.update(extra or {})
    if counts is not None:
        settings["cardinal_oracle.counts"] = str(counts.resolve())
    if trace:
        settings["client_min_messages"] = "debug1"
    command = [args.psql, "-XAtq", "-v", "ON_ERROR_STOP=1", "-d", args.database]
    options = [
        f"SET {name} = '{value.replace(chr(39), chr(39) * 2)}';"
        for name, value in settings.items()
    ]
    return subprocess.run(command, input="\n".join([*options, sql]), text=True,
                          capture_output=True)


def checked(result):
    if result.returncode:
        raise RuntimeError(result.stderr.strip())
    return result.stdout


def emit(target, item):
    target.write(json.dumps(item, sort_keys=True) + "\n")
    target.flush()


def lock_manifest(args, rows):
    path = args.output / f"{args.treatment}.manifest.json"
    payload = {
        "suite": args.suite,
        "database": args.database,
        "settings": SETTINGS,
        "seed": args.seed,
        "trials": args.trials,
        "treatment": args.treatment,
        "query_sha256": {qid: hashlib.sha256(sql.encode()).hexdigest() for qid, sql, _ in rows},
        "data": json.loads(args.data_manifest.read_text()) if args.data_manifest else None,
        "build_id": args.build_id,
    }
    if path.exists():
        if json.loads(path.read_text()) != payload:
            raise RuntimeError(f"Run settings changed. Use a fresh output directory instead of {path}.")
    else:
        path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def shape(node):
    keys = (
        "Node Type", "Parent Relationship", "Subplan Name", "Parallel Aware", "Async Capable",
        "Relation Name", "Schema", "Alias", "Index Name", "Scan Direction", "Join Type",
        "Inner Unique", "Strategy", "Partial Mode", "Operation", "Output", "Filter",
        "Index Cond", "Recheck Cond", "Hash Cond", "Merge Cond", "Join Filter",
        "Sort Key", "Presorted Key", "Group Key", "Cache Key", "Cache Mode",
        "One-Time Filter", "Plans",
    )
    fields = {key: node[key] for key in keys if key in node}
    if "Plans" in fields:
        fields["Plans"] = [shape(child) for child in fields["Plans"]]
    return fields


def queries(args):
    if args.suite == "job":
        rows = [(p.stem, p.read_text(), None) for p in args.workload.glob("[0-9]*.sql")]
        rows.sort(key=lambda row: (int(re.match(r"\d+", row[0])[0]), row[0]))
        expected = 113
    else:
        rows = []
        for index, line in enumerate(args.workload.read_text().splitlines(), 1):
            count, sql = line.split("||", 1)
            rows.append((f"{index:03d}", sql, int(count)))
        expected = 146
    if len(rows) != expected or len({row[0] for row in rows}) != expected:
        raise RuntimeError(f"Expected {expected} unique queries")
    return rows


def replay(args, sql, cache, requests, qid, known_counts):
    answers = {}
    if cache.exists():
        for key, value in (line.split() for line in cache.read_text().splitlines()):
            answers[key] = int(value)
    cache.touch(exist_ok=True)
    if any(key not in known_counts or known_counts[key]["count"] != value
           for key, value in answers.items()):
        raise RuntimeError("The per-query cache differs from its request log")
    injection = cache.with_suffix(".inject")
    with injection.open("w") as out:
        for key, event in known_counts.items():
            out.write(f"{key} {event['count']}\n")
    collection_seconds = 0.0
    planning_seconds = 0.0
    while True:
        start = perf_counter()
        planning = run_sql(args, f"{EXPLAIN} {sql}", injection, trace=True)
        planning_seconds += perf_counter() - start
        misses = MISS.findall(planning.stderr)
        hits = HIT.findall(planning.stderr)
        with cache.open("a") as out:
            for key in dict.fromkeys(hits):
                if key in answers:
                    continue
                answer = known_counts[key]
                emit(requests, answer | {"query": qid, "seconds": 0.0, "reused": True,
                                         "count_settings": None})
                out.write(f"{key} {answer['count']}\n")
                answers[key] = answer["count"]
        if not misses:
            final = json.loads(checked(planning))[0]
            if not hits or not set(hits).issubset(answers):
                raise RuntimeError("The final pass did not prove oracle coverage")
            emit(requests, {"query": qid, "event": "complete", "hits": hits})
            return final, len(answers), collection_seconds, planning_seconds
        if not planning.returncode or len(misses) != 1:
            raise RuntimeError("Strict replay must stop on the first missing value")
        key, payload = misses[0]
        expressions = json.loads(payload)
        if isinstance(expressions, str):
            expressions = {"plain": expressions, "grouped": expressions}
        expression = expressions["plain"]
        if key in known_counts or hashlib.md5(expression.encode()).hexdigest() != key:
            raise RuntimeError("Invalid cache-miss identifier")
        count_sql = split_components(expressions["grouped"])
        start = perf_counter()
        count = int(checked(run_sql(args, count_sql + ";", extra=COUNT_SETTINGS)))
        elapsed = perf_counter() - start
        collection_seconds += elapsed
        if count < 0 or int(float(count)) != count:
            raise RuntimeError("Exact count exceeds planner precision")
        answer = {"query": qid, "event": "answer", "key": key,
                  "sql": expression, "grouped_sql": expressions["grouped"],
                  "executed_sql": count_sql,
                  "count": count, "seconds": elapsed, "reused": False,
                  "count_settings": COUNT_SETTINGS}
        emit(requests, answer)
        with cache.open("a") as out:
            out.write(f"{key} {count}\n")
        with injection.open("a") as out:
            out.write(f"{key} {count}\n")
        known_counts[key] = answer
        answers[key] = count


def load_known_counts(path):
    known = {}
    if path.exists():
        with path.open() as records:
            for line in records:
                event = json.loads(line)
                if event["event"] != "answer":
                    continue
                key = event["key"]
                first = known.setdefault(key, event)
                if (hashlib.md5(event["sql"].encode()).hexdigest() != key
                        or first["sql"] != event["sql"] or first["count"] != event["count"]):
                    raise RuntimeError("Conflicting oracle evidence in the request log")
    return known


def replay_cost(args, sql, cache, requests, qid):
    settings = STANDALONE | {"cardinal_oracle.costs": str(cache.resolve())}
    cache.touch(exist_ok=True)
    answers = {line.split()[0] for line in cache.read_text().splitlines()}
    candidate = cache.with_suffix(".plan")
    planning_seconds = collection_seconds = 0.0
    while True:
        start = perf_counter()
        planning = run_sql(args, f"{EXPLAIN} {sql}", trace=True, extra=settings)
        planning_seconds += perf_counter() - start
        misses = COST_MISS.findall(planning.stderr)
        if not misses:
            final = json.loads(checked(planning))[0]
            hits = COST_HIT.findall(planning.stderr)
            if not hits or not set(hits).issubset(answers):
                raise RuntimeError("The final pass did not prove measured-cost coverage")
            emit(requests, {"query": qid, "event": "complete", "hits": hits})
            return final, len(answers), collection_seconds, planning_seconds
        if not planning.returncode or len(misses) != 1:
            raise RuntimeError("Strict cost replay must stop on the first missing value")
        key, payload = misses[0]
        serialized = json.loads(payload)
        if key in answers or hashlib.md5(serialized.encode()).hexdigest() != key:
            raise RuntimeError("Invalid physical plan identifier")
        candidate.write_text(serialized)
        forced = {"cardinal_oracle.captured": str(candidate.resolve())}
        start = perf_counter()
        plan = json.loads(checked(run_sql(args, f"{EXPLAIN} {sql}", extra=forced)))[0]
        samples = []
        rows = set()
        for trial in range(3):
            executed = json.loads(checked(run_sql(args, f"{MEASURE_PATH} {sql}", extra=forced)))[0]
            if shape(executed["Plan"]) != shape(plan["Plan"]):
                raise RuntimeError("Captured path changed during execution")
            rows.add(executed["Oracle Rows"])
            if trial:
                samples.append((executed["Oracle Startup"], executed["Oracle Total"]))
        if len(rows) != 1:
            raise RuntimeError("Captured path returned different row counts")
        elapsed = perf_counter() - start
        collection_seconds += elapsed
        startup = sum(sample[0] for sample in samples) / len(samples)
        total = sum(sample[1] for sample in samples) / len(samples)
        emit(requests, {"query": qid, "event": "answer", "key": key, "plan": plan,
                        "serialized_plan": serialized, "samples_ms": samples, "rows": rows.pop(),
                        "startup_ms": startup, "total_ms": total, "seconds": elapsed})
        with cache.open("a") as out:
            out.write(f"{key} {startup:.17g} {total:.17g}\n")
        answers.add(key)


def compare(args, qid, sql, expected, cache, stock, exact, cost=False):
    plans = {"stock": shape(stock["Plan"]), "exact": shape(exact["Plan"])}
    counts = {"stock": None, "exact": cache}
    values = {}
    timings = {role: [] for role in plans}
    settings = {role: {} for role in plans}
    if cost:
        settings = {role: STANDALONE.copy() for role in plans}
        settings["exact"]["cardinal_oracle.costs"] = str(cache.resolve())
        counts["exact"] = None
    for role, cache_path in counts.items():
        output = checked(run_sql(
            args, f"COPY ({sql.rstrip().removesuffix(';')}) TO STDOUT WITH (FORMAT CSV);",
            cache_path, extra=settings[role],
        ))
        values[role] = output
    if values["stock"] != values["exact"]:
        raise RuntimeError("Result changed under injected cardinalities")
    if expected is not None and list(csv.reader(values["stock"].splitlines())) != [[str(expected)]]:
        raise RuntimeError(f"Expected published STATS-CEB count {expected}")
    rng = random.Random(f"{args.seed}:{qid}")
    for trial in range(args.trials + 1):
        order = list(plans)
        rng.shuffle(order)
        for role in order:
            sample = json.loads(checked(run_sql(
                args, f"{ANALYZE} {sql}", counts[role], extra=settings[role]
            )))[0]
            if shape(sample["Plan"]) != plans[role]:
                raise RuntimeError(f"Plan changed while executing {role}")
            if trial:
                timings[role].append(sample)
    return values, timings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=["job", "stats"])
    parser.add_argument("database")
    parser.add_argument("workload", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--psql", required=True, type=Path)
    parser.add_argument("--trials", default=3, type=int)
    parser.add_argument("--seed", default=42, type=int)
    parser.add_argument("--treatment", choices=["cardinality", "cost"], default="cardinality")
    parser.add_argument("--data-manifest", type=Path)
    parser.add_argument("--build-id")
    parser.add_argument("--query", action="append")
    args = parser.parse_args()
    if args.trials < 1:
        parser.error("--trials must be positive")
    args.output.mkdir(parents=True, exist_ok=True)
    rows = queries(args)
    lock_manifest(args, rows)
    cost = args.treatment == "cost"
    request_path = args.output / f"{args.treatment}.requests.jsonl"
    result_path = args.output / f"{args.treatment}.results.jsonl"
    completed = set()
    if result_path.exists():
        completed = {row["query"] for row in map(json.loads, result_path.read_text().splitlines())
                     if row["status"] == "ok"}
    known_counts = {} if cost else load_known_counts(request_path)
    with request_path.open("a") as requests, result_path.open("a") as results:
        for qid, sql, expected in rows:
            if (args.query and qid not in args.query) or qid in completed:
                continue
            cache = args.output / f"{qid}.{args.treatment}"
            try:
                stock = json.loads(checked(run_sql(
                    args, f"{EXPLAIN} {sql}", extra=STANDALONE if cost else None
                )))[0]
                if cost:
                    outcome = replay_cost(args, sql, cache, requests, qid)
                else:
                    outcome = replay(args, sql, cache, requests, qid, known_counts)
                exact, count, collection, planning = outcome
                values, samples = compare(args, qid, sql, expected, cache, stock, exact, cost)
                emit(results, {"query": qid, "status": "ok", "requests": count,
                               "stock_plan": stock, "exact_plan": exact, "results": values,
                               "samples": samples, "collection_seconds_this_run": collection,
                               "planning_seconds_this_run": planning})
                print(qid, "ok", flush=True)
            except (RuntimeError, ValueError, OSError) as exc:
                emit(results, {"query": qid, "status": "error", "error": str(exc)})
                print(qid, "error", str(exc), flush=True)


if __name__ == "__main__":
    main()
