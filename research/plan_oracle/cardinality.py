#!/usr/bin/env python3
"""Replay benchmark planning with exact output cardinalities and native costs."""

import argparse
import json
from pathlib import Path
import random
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter

from run import Engine, check_count, fingerprint, load_queries, resume_answers

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ceq import fast_sql, plain_sql, question_parts


def plan(engine, sql, trace, cache=None):
    # Use the same entry point as the timed run so invocation IDs match.
    prepare = f"PREPARE job_query AS {sql}\nEXPLAIN (FORMAT JSON) EXECUTE job_query;"
    process = engine.run(prepare, counts=cache, count_trace=trace)
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    return process, events


def graph(events):
    return {event["inv"]: event for event in events if event["ev"] == "invocation"
            and event["reorderable"]}


def key(event):
    return event["inv"], tuple(event["set"])


def count_expression(invocation, relations):
    tables = {relation["id"]: relation for relation in invocation["relations"]}
    parts, status = question_parts(invocation, tables, relations)
    if status != "ok":
        raise RuntimeError(f"Cannot count this logical expression ({status})")
    return plain_sql(tables, *parts), f"SELECT ({fast_sql(tables, *parts)}) AS n;"


def exact_count(engine, count_sql):
    output = engine.check(engine.run(count_sql))
    count = int(json.loads(output.stdout)[0]["n"])
    if int(float(count)) != count:
        raise RuntimeError("The exact count exceeds the estimator's numeric precision")
    return count


def matching_scopes(scopes, relations, expression):
    matches = set()
    for index, scope in scopes:
        if max(relations) >= len(scope["relations"]):
            continue
        try:
            candidate, _ = count_expression(scope, relations)
        except RuntimeError:
            continue
        if candidate == expression:
            matches.add(index)
    return sorted(matches)


def stock_runtime(engine, sql, trace, expected):
    try:
        result, _ = engine.measure(sql, None, count_trace=trace)
        check_count(result, expected)
        error = None
    except RuntimeError as failure:
        if "Out of Memory Error" not in str(failure):
            raise
        # The prepared plan can still be rebound without executing it.
        explanation = "EXPLAIN (FORMAT JSON) EXECUTE job_query;\n"
        prepare = f"PREPARE job_query AS {sql}\n"
        engine.check(engine.run(prepare + explanation + explanation, count_trace=trace))
        error = str(failure)
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    return graph(events), error


def run_query(engine, sql, work, budget, trials, rng, log, seed_answers, expected):
    trace = work / "cardinality.jsonl"
    process, events = plan(engine, sql, trace)
    stock_plan = json.loads(engine.check(process).stdout)
    stock_graph = graph(events)
    stock_requests = {key(event) for event in events if event["ev"] == "question"}
    runtime_graph, stock_error = stock_runtime(engine, sql, trace, expected)
    possible_scopes = list(stock_graph.items()) + list(runtime_graph.items())
    if not stock_requests:
        raise RuntimeError("The stock query made no traced cardinality requests")

    answers = work / "cardinality.tsv"
    entries = {}
    for answer in seed_answers:
        _, relations = answer["request"]
        for index in answer["scopes"]:
            entries[index, tuple(relations)] = answer["exact"]
    answers.write_text("".join(
        f"{index} [{','.join(map(str, relations))}] {value}\n"
        for (index, relations), value in entries.items()
    ))
    replay_seconds = count_seconds = 0
    seeded_requests = {(record["request"][0], tuple(record["request"][1]))
                       for record in seed_answers}
    exposed = sorted(seeded_requests - stock_requests)
    attempt = len(seed_answers)
    while True:
        start = perf_counter()
        process, events = plan(engine, sql, trace, answers)
        replay_seconds += perf_counter() - start
        current_graph = graph(events)
        if any(stock_graph.get(index) != scope for index, scope in current_graph.items()):
            raise RuntimeError("The bound join graph changed between planning passes")
        misses = [key(event) for event in events if event["ev"] == "miss"]
        log({"pass": attempt, "events": events if not misses else [event for event in events if event["ev"] == "miss"]})

        if not misses:
            final = json.loads(engine.check(process).stdout)
            requests = [event for event in events if event["ev"] == "question"]
            if not requests or any(not event.get("injected") for event in requests):
                raise RuntimeError("The final pass consumed an estimate without an exact answer")
            checked_result, _ = engine.measure(sql, None, counts=answers, count_trace=trace)
            check_count(checked_result, expected)
            measured_events = [json.loads(line) for line in trace.read_text().splitlines()]
            measured_requests = [event for event in measured_events if event["ev"] == "question"]
            if not measured_requests or any(not event.get("injected") for event in measured_requests):
                raise RuntimeError("An execution replan consumed a native estimate")
            if graph(measured_events) != runtime_graph:
                raise RuntimeError("The bound join graph changed during execution")
            if stock_error:
                samples = []
                for _ in range(trials):
                    result, timing = engine.measure(sql, None, counts=answers)
                    check_count(result, expected)
                    samples.extend(timing)
                comparison = {"stock_error": stock_error, "stock_plan": fingerprint(stock_plan),
                              "exact_plan": fingerprint(final), "confirmation": {"exact": samples},
                              "plan_shape_changed": plan_shape(stock_plan) != plan_shape(final)}
            else:
                comparison = compare(engine, sql, answers, trials, rng, stock_plan, final)
            return comparison | {
                "status": "ok", "requests": attempt, "new_requests": exposed,
                "replay_seconds": replay_seconds, "count_seconds": count_seconds,
            }
        if len(misses) != 1 or process.returncode == 0:
            raise RuntimeError("Strict cardinality replay did not stop at one miss")

        invocation, relations = misses[0]
        if misses[0] not in stock_requests:
            exposed.append(misses[0])
        incomplete = {"status": "incomplete", "requests": attempt, "new_requests": exposed,
                      "blocking_request": misses[0], "replay_seconds": replay_seconds}
        if attempt == budget:
            return incomplete | {"count_seconds": count_seconds}
        start = perf_counter()
        try:
            expression, count_sql = count_expression(stock_graph[invocation], relations)
            count = exact_count(engine, count_sql)
        except (RuntimeError, subprocess.TimeoutExpired, ValueError) as error:
            return incomplete | {"error": str(error),
                                 "count_seconds": count_seconds + perf_counter() - start}
        count_seconds += perf_counter() - start
        scopes = matching_scopes(possible_scopes, relations, expression)
        if invocation not in scopes:
            raise RuntimeError("The requested relation set has no matching bound expression")
        with answers.open("a") as output:
            for index in scopes:
                output.write(f"{index} [{','.join(map(str, relations))}] {count}\n")
        log({"request": misses[0], "scopes": scopes, "exact": count,
             "expression": expression, "count_sql": count_sql})
        attempt += 1


def plan_shape(value):
    if isinstance(value, dict):
        return {key: plan_shape(item) for key, item in value.items()
                if key != "Estimated Cardinality"}
    if isinstance(value, list):
        return [plan_shape(item) for item in value]
    return value


def compare(engine, sql, answers, trials, rng, stock_plan, exact_plan):
    stock_id, exact_id = fingerprint(stock_plan), fingerprint(exact_plan)
    samples = {"stock": [], "exact": []}
    choices = {"stock": (stock_id, None), "exact": (exact_id, answers)}
    for _ in range(trials):
        roles = list(choices)
        rng.shuffle(roles)
        trial = {}
        for role in roles:
            plan_id, cache = choices[role]
            if plan_id not in trial:
                trial[plan_id] = engine.measure(sql, None, counts=cache)
            samples[role].extend(trial[plan_id][1])
        if trial[stock_id][0] != trial[exact_id][0]:
            raise RuntimeError("Cardinality injection changed the query result")
    stock = median(sample["seconds"] for sample in samples["stock"])
    exact = median(sample["seconds"] for sample in samples["exact"])
    return {"stock_plan": stock_id, "exact_plan": exact_id,
            "plan_shape_changed": plan_shape(stock_plan) != plan_shape(exact_plan),
            "confirmation": samples,
            "stock_over_exact": stock / exact}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("database", type=Path)
    parser.add_argument("queries", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--budget", type=int)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--resume", type=Path, help="Reuse answers and completed queries from the previous result file")
    parser.add_argument("--memory", default="8GB")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--query", action="append")
    args = parser.parse_args()
    if (args.budget is not None and args.budget < 1) or args.trials < 1:
        parser.error("Budget and trials must be positive")
    try:
        queries = load_queries(args.queries)
    except ValueError as error:
        parser.error(str(error))
    engine = Engine(args.binary, args.database, args.memory, args.timeout)
    previous, seeds = resume_answers(args.resume, "exact")
    with args.output.open("x") as output, args.output.with_suffix(".requests.jsonl").open("x") as log:
        for query_id, (sql, expected) in queries.items():
            if args.query and query_id not in args.query:
                continue
            seed_answers = seeds.get(query_id, [])
            for answer in seed_answers:
                log.write(json.dumps(answer) + "\n")
            log.flush()
            if previous.get(query_id, {}).get("status") == "ok":
                output.write(json.dumps(previous[query_id]) + "\n")
                output.flush()
                print(query_id, "reused", flush=True)
                continue
            rng = random.Random(f"cardinality/{args.seed}/{query_id}")

            def log_request(event):
                log.write(json.dumps({"query": query_id, **event}) + "\n")
                log.flush()

            try:
                with tempfile.TemporaryDirectory() as work:
                    result = run_query(engine, sql, Path(work), args.budget, args.trials, rng, log_request, seed_answers, expected)
            except (RuntimeError, subprocess.TimeoutExpired, ValueError) as error:
                result = {"status": "error", "error": str(error)}
            record = {"query": query_id, "budget": args.budget, "trials": args.trials,
                      "memory": args.memory, "seed": args.seed, **result}
            output.write(json.dumps(record) + "\n")
            output.flush()
            print(query_id, result["status"], flush=True)


if __name__ == "__main__":
    main()
