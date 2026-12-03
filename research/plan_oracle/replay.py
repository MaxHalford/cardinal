#!/usr/bin/env python3
"""Replay DuckDB's join enumeration with measured costs for benchmark candidates."""

import argparse
import hashlib
import json
from pathlib import Path
import random
import re
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter

from run import Engine, check_count, fingerprint, leaves, load_queries, read_tree, resume_answers


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ceq import COLUMN, question_parts, table, where


OUTPUT_COLUMN = re.compile(r"([a-z_][a-z_0-9]*)\.([a-z_][a-z_0-9]*)", re.IGNORECASE)
BINDING = re.compile(r"([a-z_][a-z_0-9]*)\s+AS\s+([a-z_][a-z_0-9]*)", re.IGNORECASE)


def bound_columns(expression):
    return {(int(relation), column) for relation, column in COLUMN.findall(expression)}


class InnerJoinQuery:
    def __init__(self, sql, bindings, stock_tree, invocation):
        select, rest = re.split(r"\bFROM\b", sql, maxsplit=1, flags=re.IGNORECASE)
        source, _ = re.split(r"\bWHERE\b", rest, maxsplit=1, flags=re.IGNORECASE)
        relations = [BINDING.fullmatch(part.strip()) for part in source.split(",")]
        if not all(relations):
            raise ValueError("Unsupported FROM clause")
        if set(bindings) != set(range(len(relations))) or set(bindings.values()) != leaves(stock_tree):
            raise ValueError(f"Cannot map relation occurrences to the FROM clause: {bindings}")
        self.tables = {rel["id"]: rel for rel in invocation["relations"]}
        self.invocation = invocation
        if set(self.tables) != leaves(stock_tree):
            raise ValueError("The bound graph and cost trace have different relation occurrences")
        aliases = {match[2].lower(): bindings[index] for index, match in enumerate(relations)}
        self.output = {(aliases[alias.lower()], column)
                       for alias, column in OUTPUT_COLUMN.findall(select)}
        _, joins = self.parts(leaves(stock_tree))
        self.joins = [(term, bound_columns(term)) for term in joins]
        self.sql = sql

    def parts(self, relations):
        parts, status = question_parts(self.invocation, self.tables, sorted(relations))
        if status != "ok":
            raise ValueError(f"Cannot render the bound subtree ({status})")
        return parts

    def fragment(self, tree):
        scope = leaves(tree)
        local, joins = self.parts(scope)
        terms = [(sql, {index for index, _ in bound_columns(sql)}) for sql in joins]
        if any(len(ids) < 2 for _, ids in terms):
            raise ValueError("A bound join predicate has no renderable column bindings")
        stack = []
        for token in tree:
            if token != "+":
                index = int(token)
                stack.append((table(self.tables[index]), {index}))
                continue
            right, right_ids = stack.pop()
            left, left_ids = stack.pop()
            available = left_ids | right_ids
            predicates = [f"({sql})" for sql, ids in terms
                          if ids <= available and ids & left_ids and ids & right_ids]
            stack.append((f"({left} INNER JOIN {right} ON {' AND '.join(predicates) or 'TRUE'})",
                          available))

        required = set(self.output)
        for _, refs in self.joins:
            if any(index not in scope for index, _ in refs):
                required.update(refs)
        projected = [f"COUNT(r{index}.{name}) AS c{column}"
                     for column, (index, name) in enumerate(sorted(required))
                     if index in scope]
        local_filters = [predicate for terms in local.values() for predicate in terms]
        return f"SELECT {', '.join(projected) or 'COUNT(*)'} FROM {stack[0][0]}{where(local_filters)};"


def score(record):
    value = record["cost_seconds"]
    return sys.float_info.max if value is None else value


def measure_request(engine, query, tree, stock_tree, trials, trace, previous):
    if leaves(tree) == leaves(stock_tree):
        plan, _, _ = engine.explain(query.sql, trace, tree=tree)
        sql, forced, settings, consumer = query.sql, tree, "", "original query"
    else:
        sql, forced = query.fragment(tree), None
        settings = "SET disabled_optimizers='join_order';"
        process = engine.check(engine.run(settings + "\nEXPLAIN (FORMAT JSON) " + sql))
        plan = json.loads(process.stdout)
        consumer = "projected columns consumed by COUNT"

    plan_id = fingerprint(plan)
    if previous and previous["physical_plan"] == plan_id and previous["consumer"] == consumer:
        return plan_id, previous["samples"], consumer, sql, True, previous.get("infeasible")
    try:
        _, samples = engine.measure(sql, forced, trials, settings=settings)
    except RuntimeError as error:
        if "Out of Memory Error" not in str(error):
            raise
        return plan_id, [], consumer, sql, False, str(error)
    return plan_id, samples, consumer, sql, False, None


def replay_query(engine, sql, work, budget, trials, rng, request_output, ranking, seed_answers, old_measurements):
    query_id = ranking["query"]
    trace = work / "trace.tsv"
    measurement_trace = work / "measurement.tsv"
    cache = work / "costs.tsv"
    costs = {answer["key"]: score(answer) for answer in seed_answers}
    infeasible = {answer["key"] for answer in seed_answers if answer.get("infeasible")}
    cache.write_text("".join(f"{key} {value:.17g}\n" for key, value in costs.items()))
    bound_trace = work / "bound.jsonl"
    stock_plan, (_, stock_tree, _), events = engine.explain(sql, trace, count_trace=bound_trace)
    invocations = [record for line in bound_trace.read_text().splitlines()
                   if (record := json.loads(line))["ev"] == "invocation"
                   and record["reorderable"]]
    if len(invocations) != 1:
        raise RuntimeError(f"Expected one bound join graph, got {len(invocations)}")
    bindings = {int(fields[0]): int(fields[1]) for event, *fields in events if event == "binding"}
    query = InnerJoinQuery(sql, bindings, stock_tree, invocations[0])
    replay_seconds = measurement_seconds = 0
    stock_keys = {fields[0] for event, *fields in events if event == "request"}
    exposed = set(costs) - stock_keys
    while True:
        start = perf_counter()
        process = engine.run("EXPLAIN (FORMAT JSON) " + sql, trace=trace, costs=cache)
        replay_seconds += perf_counter() - start
        attempt = [line.split("\t") for line in trace.read_text().splitlines()]
        misses = [key for event, *fields in attempt if event == "miss" for key in fields]
        request_output.write(json.dumps({"query": query_id, "pass": len(costs), "events": attempt if not misses else [event for event in attempt if event[0] == "miss"]}) + "\n")
        request_output.flush()
        if not misses:
            engine.check(process)
            selected = [fields for event, *fields in attempt if event == "selected"]
            if len(selected) != 1:
                raise RuntimeError("Replay did not select a single join tree")
            mode, tree, _ = selected[0]
            tree = read_tree(tree)
            replay_plan = json.loads(process.stdout)
            forced_plan, _, _ = engine.explain(sql, measurement_trace, tree=tree)
            if replay_plan != forced_plan:
                raise RuntimeError("Forced replay winner differs from the selected physical plan")
            stock_id, replay_id = fingerprint(stock_plan), fingerprint(replay_plan)
            representatives = {"stock": (stock_id, None), "replay": (replay_id, tree)}
            if ranked := ranking.get("ranked_tree"):
                ranked = tuple(ranked)
                ranked_id = next(candidate["plan_id"] for candidate in ranking["candidates"]
                                 if tuple(candidate["tree"]) == ranked)
                representatives["ranked"] = (ranked_id, ranked)
            confirmation = {role: [] for role in representatives}
            stock_error = None
            for _ in range(trials):
                order = list(representatives)
                rng.shuffle(order)
                results = {}
                for role in order:
                    plan_id, candidate = representatives[role]
                    if role == "stock" and stock_error:
                        continue
                    if plan_id not in results:
                        try:
                            results[plan_id] = engine.measure(sql, candidate)
                        except RuntimeError as error:
                            if role != "stock" or "Out of Memory Error" not in str(error):
                                raise
                            stock_error = str(error)
                            confirmation.pop("stock", None)
                            continue
                    confirmation[role].extend(results[plan_id][1])
                replay_result = results[replay_id][0]
                check_count(replay_result, ranking.get("expected"))
                if any(result != replay_result for result, _ in results.values()):
                    raise RuntimeError("Replay winner returned a different result")
            return {"status": "ok", "search_mode": mode, "tree": tree, "requests": len(costs),
                    "stock_plan": stock_id, "replay_plan": replay_id,
                    "stock_error": stock_error, "infeasible_candidates": len(infeasible),
                    "in_ranking_set": any(candidate["plan_id"] == replay_id
                                          for candidate in ranking.get("candidates", [])),
                    "confirmation": confirmation, "replay_seconds": replay_seconds,
                    "memo_mismatch": any(event[0] == "memo_mismatch" for event in attempt),
                    "oracle_collection_seconds": measurement_seconds, "new_requests": sorted(exposed)}
        if process.returncode == 0 or len(misses) != 1:
            raise RuntimeError("Strict replay did not stop at one cache miss")
        key = misses[0]
        if key not in stock_keys:
            exposed.add(key)
        if len(costs) == budget:
            return {"status": "incomplete", "requests": len(costs), "blocking_request": key,
                    "replay_seconds": replay_seconds, "oracle_collection_seconds": measurement_seconds,
                    "new_requests": sorted(exposed)}
        tree = read_tree(key.split(":")[0])
        start = perf_counter()
        try:
            plan, samples, consumer, fragment, reused, failure = measure_request(
                engine, query, tree, stock_tree, trials, measurement_trace, old_measurements.get(key)
            )
        except (RuntimeError, subprocess.TimeoutExpired, ValueError) as error:
            return {"status": "incomplete", "requests": len(costs), "blocking_request": key,
                    "error": str(error), "new_requests": sorted(exposed),
                    "replay_seconds": replay_seconds,
                    "oracle_collection_seconds": measurement_seconds + perf_counter() - start}
        measurement_seconds += perf_counter() - start
        value = median(sample["seconds"] for sample in samples) if not failure else None
        if failure:
            infeasible.add(key)
        costs[key] = score({"cost_seconds": value})
        with cache.open("a") as output:
            output.write(f"{key} {costs[key]:.17g}\n")
        request_output.write(json.dumps({"query": query_id, "key": key, "samples": samples,
                                         "cost_seconds": value, "physical_plan": plan,
                                         "consumer": consumer, "fragment_sql": fragment, "verified_reuse": reused,
                                         "infeasible": failure}) + "\n")
        request_output.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("database", type=Path)
    parser.add_argument("queries", type=Path)
    parser.add_argument("ranking", type=Path, nargs="?", help="Optional ranking results for diagnostic comparison")
    parser.add_argument("output", type=Path)
    parser.add_argument("--budget", type=int)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--memory", default="8GB")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--verify-measurements", type=Path, action="append", default=[],
                        help="Reuse earlier measurements only if the reconstructed physical plan matches")
    parser.add_argument("--resume", type=Path, help="Reuse answers and completed queries from the previous result file")
    parser.add_argument("--query", action="append")
    args = parser.parse_args()
    if (args.budget is not None and args.budget < 1) or args.trials < 1:
        parser.error("Budget and trials must be positive")
    try:
        queries = load_queries(args.queries)
    except ValueError as error:
        parser.error(str(error))
    ranking = {}
    if args.ranking is not None:
        ranking = {row["query"]: row for line in args.ranking.read_text().splitlines()
                   if (row := json.loads(line))}
    previous, seeds = resume_answers(args.resume, "cost_seconds")
    if any("fragment_sql" not in record for records in seeds.values() for record in records):
        parser.error("Use --verify-measurements for files from the original SQL fragment runner")
    measured = {}
    for path in args.verify_measurements:
        _, answers = resume_answers(path, "cost_seconds")
        for query_id, records in answers.items():
            measured.setdefault(query_id, {}).update((record["key"], record) for record in records)
    with args.output.open("x") as output, args.output.with_suffix(".requests.jsonl").open("x") as requests:
        for query_id, (sql, expected) in queries.items():
            if args.query and query_id not in args.query:
                continue
            seed_answers = seeds.get(query_id, [])
            for answer in seed_answers:
                requests.write(json.dumps(answer) + "\n")
            requests.flush()
            if previous.get(query_id, {}).get("status") == "ok":
                output.write(json.dumps(previous[query_id]) + "\n")
                output.flush()
                print(query_id, "reused", flush=True)
                continue
            record = {"query": query_id, "memory": args.memory, "seed": args.seed,
                      **ranking.get(query_id, {}), "expected": expected}
            engine = Engine(args.binary, args.database, record["memory"], args.timeout)
            rng = random.Random(f"replay/{record['seed']}/{query_id}")
            try:
                with tempfile.TemporaryDirectory() as work:
                    result = replay_query(engine, sql, Path(work), args.budget, args.trials, rng, requests, record, seed_answers, measured.get(query_id, {}))
            except (RuntimeError, subprocess.TimeoutExpired, ValueError) as error:
                result = {"status": "error", "error": str(error)}
            output.write(json.dumps({"query": query_id, "budget": args.budget, "trials": args.trials,
                                     "sql_sha256": hashlib.sha256(sql.encode()).hexdigest(), **result}) + "\n")
            output.flush()
            print(query_id, result["status"], flush=True)


if __name__ == "__main__":
    main()
