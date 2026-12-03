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
import tempfile
from time import perf_counter

from run import Engine, check_count, fingerprint, leaves, load_queries, read_tree, resume_answers


SQL_TOKEN = re.compile(r"'(?:''|[^'])*'|[a-z_][a-z_0-9]*\.[a-z_][a-z_0-9]*|"
                       r"[a-z_][a-z_0-9]*|[()]", re.IGNORECASE)
COLUMN = re.compile(r"[a-z_][a-z_0-9]*\.[a-z_][a-z_0-9]*", re.IGNORECASE)
BINDING = re.compile(r"([a-z_][a-z_0-9]*)\s+AS\s+([a-z_][a-z_0-9]*)", re.IGNORECASE)


def conjuncts(expression):
    start = depth = 0
    between = False
    for match in SQL_TOKEN.finditer(expression):
        token = match[0].lower()
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
        elif depth == 0 and token == "between":
            between = True
        elif depth == 0 and token == "and":
            if between:
                between = False
                continue
            yield expression[start:match.start()].strip()
            start = match.end()
    yield expression[start:].strip()


def columns(expression):
    return {match[0] for match in SQL_TOKEN.finditer(expression) if COLUMN.fullmatch(match[0])}


class InnerJoinQuery:
    def __init__(self, sql, bindings, stock_tree):
        select, rest = re.split(r"\bFROM\b", sql, maxsplit=1, flags=re.IGNORECASE)
        source, where = re.split(r"\bWHERE\b", rest, maxsplit=1, flags=re.IGNORECASE)
        relations = [BINDING.fullmatch(part.strip()) for part in source.split(",")]
        if not all(relations):
            raise ValueError("Unsupported FROM clause")
        count = len(relations)
        if set(bindings) != set(range(count)) or set(bindings.values()) != leaves(stock_tree):
            raise ValueError(f"Cannot map relation occurrences to the FROM clause: {bindings}")
        self.relations = {bindings[index]: match.groups() for index, match in enumerate(relations)}
        self.predicates = [(term, columns(term)) for term in conjuncts(where.removesuffix(";"))]
        self.output = columns(select)
        self.sql = sql

    def fragment(self, tree):
        aliases = {self.relations[index][1] for index in leaves(tree)}
        stack = []
        applied = set()
        for token in tree:
            if token != "+":
                table, alias = self.relations[int(token)]
                stack.append((f"{table} AS {alias}", {alias}))
                continue
            right, right_aliases = stack.pop()
            left, left_aliases = stack.pop()
            scope = left_aliases | right_aliases
            conditions = []
            for index, (term, refs) in enumerate(self.predicates):
                if index in applied or not all(ref.split(".")[0] in scope for ref in refs):
                    continue
                conditions.append(f"({term})")
                applied.add(index)
            stack.append((f"({left} INNER JOIN {right} ON {' AND '.join(conditions) or 'TRUE'})", scope))

        required = self.output | set().union(*(refs for index, (_, refs) in enumerate(self.predicates)
                                              if index not in applied))
        projected = [f"COUNT({ref}) AS c{index}" for index, ref in enumerate(sorted(required))
                     if ref.split(".")[0] in aliases]
        return f"SELECT {', '.join(projected) or 'COUNT(*)'} FROM {stack[0][0]};"


def measure_request(engine, query, tree, stock_tree, trials, trace):
    if leaves(tree) == leaves(stock_tree):
        plan, _, _ = engine.explain(query.sql, trace, tree=tree)
        _, samples = engine.measure(query.sql, tree, trials)
        return fingerprint(plan), samples, "original query"

    sql = query.fragment(tree)
    settings = "SET disabled_optimizers='join_order';"
    explained = engine.check(engine.run(settings + "\nEXPLAIN (FORMAT JSON) " + sql))
    plan = json.loads(explained.stdout)
    _, samples = engine.measure(sql, None, trials, settings=settings)
    return fingerprint(plan), samples, "projected columns consumed by COUNT"


def replay_query(engine, sql, work, budget, trials, rng, request_output, ranking, seed_answers):
    query_id = ranking["query"]
    trace = work / "trace.tsv"
    measurement_trace = work / "measurement.tsv"
    cache = work / "costs.tsv"
    costs = {answer["key"]: answer["cost_seconds"] for answer in seed_answers}
    cache.write_text("".join(f"{key} {value:.17g}\n" for key, value in costs.items()))
    stock_plan, (_, stock_tree, _), events = engine.explain(sql, trace)
    bindings = {int(fields[0]): int(fields[1]) for event, *fields in events if event == "binding"}
    query = InnerJoinQuery(sql, bindings, stock_tree)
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
            for _ in range(trials):
                order = list(representatives)
                rng.shuffle(order)
                results = {}
                for role in order:
                    plan_id, candidate = representatives[role]
                    if plan_id not in results:
                        results[plan_id] = engine.measure(sql, candidate)
                    confirmation[role].extend(results[plan_id][1])
                check_count(results[stock_id][0], ranking.get("expected"))
                if any(result != results[stock_id][0] for result, _ in results.values()):
                    raise RuntimeError("Replay winner returned a different result")
            return {"status": "ok", "search_mode": mode, "tree": tree, "requests": len(costs),
                    "stock_plan": stock_id, "replay_plan": replay_id,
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
            plan, samples, consumer = measure_request(engine, query, tree, stock_tree, trials, measurement_trace)
        except (RuntimeError, subprocess.TimeoutExpired, ValueError) as error:
            return {"status": "incomplete", "requests": len(costs), "blocking_request": key,
                    "error": str(error), "new_requests": sorted(exposed),
                    "replay_seconds": replay_seconds,
                    "oracle_collection_seconds": measurement_seconds + perf_counter() - start}
        measurement_seconds += perf_counter() - start
        value = median(sample["seconds"] for sample in samples)
        costs[key] = value
        with cache.open("a") as output:
            output.write(f"{key} {value:.17g}\n")
        request_output.write(json.dumps({"query": query_id, "key": key, "samples": samples,
                                         "cost_seconds": value, "physical_plan": plan,
                                         "consumer": consumer}) + "\n")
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
                    result = replay_query(engine, sql, Path(work), args.budget, args.trials, rng, requests, record, seed_answers)
            except (RuntimeError, subprocess.TimeoutExpired, ValueError) as error:
                result = {"status": "error", "error": str(error)}
            output.write(json.dumps({"query": query_id, "budget": args.budget, "trials": args.trials,
                                     "sql_sha256": hashlib.sha256(sql.encode()).hexdigest(), **result}) + "\n")
            output.flush()
            print(query_id, result["status"], flush=True)


if __name__ == "__main__":
    main()
