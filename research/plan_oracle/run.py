#!/usr/bin/env python3
"""Rank forced DuckDB join trees on the original Join Order Benchmark."""

import argparse
from collections import defaultdict
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import random
import re
from statistics import median
import subprocess
import tempfile
from time import perf_counter


QUERY_ID = re.compile(r"[0-9]+[a-z]\.sql")
ORACLE_ENV = ("DUCKDB_JOB_TRACE", "DUCKDB_JOB_FORCE", "DUCKDB_JOB_COSTS",
              "DUCKDB_CE_TRACE", "DUCKDB_CE_INJECT", "DUCKDB_CE_STRICT")


def leaves(tree):
    return frozenset(int(token) for token in tree if token != "+")


def read_tree(postorder):
    stack = []
    for token in postorder.split(","):
        if token == "+":
            right = stack.pop()
            left = stack.pop()
            stack.append(left + right + ("+",))
        else:
            stack.append((token,))
    if len(stack) != 1:
        raise ValueError(f"Invalid tree {postorder}")
    return stack[0]


def tree_splits(postorder):
    stack = []
    for token in postorder:
        if token == "+":
            right = stack.pop()
            left = stack.pop()
            result = left | right
            yield result, (left, right)
            stack.append(result)
        else:
            stack.append(frozenset({int(token)}))


def candidates(stock, requests, budget, rng):
    """Enumerate or sample recombinations of compatible observed splits."""
    splits = defaultdict(set)
    for tree in [stock, *requests]:
        for parent, split in tree_splits(tree):
            splits[parent].add(split)

    def options(group):
        return sorted(splits[group], key=lambda pair: tuple(sorted(side) for side in pair))

    @lru_cache(maxsize=None)
    def count(group):
        if len(group) == 1:
            return 1
        return sum(count(left) * count(right) for left, right in options(group))

    def tree_at(group, index):
        if len(group) == 1:
            return (str(next(iter(group))),)
        for left, right in options(group):
            width = count(right)
            size = count(left) * width
            if index < size:
                left_index, right_index = divmod(index, width)
                return tree_at(left, left_index) + tree_at(right, right_index) + ("+",)
            index -= size
        raise IndexError(index)

    root = leaves(stock)
    total = count(root)
    if total <= budget:
        indexes = range(total)
    else:
        samples = set()
        while len(samples) < budget:
            samples.add(rng.randrange(total))
        indexes = sorted(samples)
    trees = dict.fromkeys([stock, *(tree_at(root, index) for index in indexes)])
    return list(trees)[:budget], total


def sql_string(value):
    return "'" + str(value).replace("'", "''") + "'"


def load_queries(path):
    if path.is_file():
        queries = {}
        lines = (line for line in path.read_text().splitlines() if line.strip())
        for index, line in enumerate(lines, 1):
            count, sql = line.split("||", 1)
            queries[f"{index:03d}"] = (sql.strip(), int(count))
        return queries
    files = sorted(source for source in path.iterdir() if QUERY_ID.fullmatch(source.name))
    if len(files) != 113:
        raise ValueError(f"Expected all 113 original JOB queries, found {len(files)}")
    return {source.stem: (re.sub(r"\bat(?=[.,])", "at_", source.read_text()).strip(), None)
            for source in files}


def check_count(result, expected):
    if expected is not None and (len(result) != 1 or list(result[0].values()) != [expected]):
        raise RuntimeError(f"Expected the published count {expected}, got {result}")


def resume_answers(path, field):
    if path is None:
        return {}, {}
    previous = {}
    with path.open() as records:
        for line in records:
            record = json.loads(line)
            previous[record["query"]] = record
    answers = defaultdict(list)
    with path.with_suffix(".requests.jsonl").open() as records:
        for line in records:
            record = json.loads(line)
            if field in record:
                answers[record["query"]].append(record)
    return previous, answers


class Engine:
    def __init__(self, binary, database, memory, timeout):
        self.command = [str(binary.resolve()), "-no-agent", "-bail", "-batch",
                        "-readonly", str(database.resolve())]
        self.settings = f"SET threads=1; SET memory_limit={sql_string(memory)};\n"
        self.timeout = timeout

    def run(self, sql, *, tree=None, trace=None, costs=None, counts=None, count_trace=None):
        env = {key: value for key, value in os.environ.items() if key not in ORACLE_ENV}
        if tree is not None:
            env["DUCKDB_JOB_FORCE"] = ",".join(tree)
        if trace is not None:
            trace.write_text("")
            env["DUCKDB_JOB_TRACE"] = str(trace)
        if costs is not None:
            env["DUCKDB_JOB_COSTS"] = str(costs)
        if count_trace is not None:
            count_trace.write_text("")
            env["DUCKDB_CE_TRACE"] = str(count_trace)
        if counts is not None:
            env["DUCKDB_CE_INJECT"] = str(counts)
            env["DUCKDB_CE_STRICT"] = "1"
        return subprocess.run(self.command, input=self.settings + ".mode json\n" + sql + "\n",
                              env=env, text=True, capture_output=True, timeout=self.timeout)

    @staticmethod
    def check(process):
        if process.returncode:
            raise RuntimeError(process.stderr.strip())
        return process

    def explain(self, sql, trace, *, tree=None, costs=None, count_trace=None):
        process = self.check(self.run("EXPLAIN (FORMAT JSON) " + sql, tree=tree, trace=trace, costs=costs, count_trace=count_trace))
        plan = json.loads(process.stdout)
        events = [line.split("\t") for line in trace.read_text().splitlines()]
        selected = [(mode, read_tree(tree), float(score))
                    for event, *fields in events if event == "selected"
                    for mode, tree, score in [fields]]
        if len(selected) != 1:
            raise RuntimeError(f"Expected one join optimizer result, got {len(selected)}")
        return plan, selected[0], events

    def measure(self, sql, tree, count=1, *, settings="", counts=None, count_trace=None):
        executions = "EXECUTE job_query;\n" * count
        process = self.check(self.run(
            f"{settings}\nPREPARE job_query AS {sql}\nEXECUTE job_query;\n"
            f"SET enable_profiling='json';\n{executions}", tree=tree, counts=counts, count_trace=count_trace,
        ))
        results = decode_json(process.stdout)
        profiles = decode_json(process.stderr)
        if len(results) != count + 1 or len(profiles) != count:
            raise RuntimeError("Unexpected result or profile count")
        samples = [{"seconds": p["query"]["total_time"],
                    "temp_bytes": p["system"]["peak_temp_dir_size"],
                    "operator_tree": fingerprint([profile_tree(node) for node in p["operator"]])}
                   for p in profiles]
        if any(result != results[0] for result in results):
            raise RuntimeError("Results changed between measured executions")
        return results[0], samples


def decode_json(text):
    decoder = json.JSONDecoder()
    values = []
    remainder = text.strip()
    while remainder:
        value, end = decoder.raw_decode(remainder)
        values.append(value)
        remainder = remainder[end:].strip()
    return values


def profile_tree(node):
    return [node["type"], node.get("extra_info", {}), [profile_tree(child) for child in node.get("children", [])]]


def fingerprint(plan):
    return hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()


def rank_query(engine, sql, trace, budget, trials, rng):
    start = perf_counter()
    stock_plan, (mode, stock_tree, _), events = engine.explain(sql, trace)
    stock_explain_seconds = perf_counter() - start
    stock_result, stock_samples = engine.measure(sql, None, trials)
    stock_check, _, _ = engine.explain(sql, trace, tree=stock_tree)
    if stock_check != stock_plan:
        raise RuntimeError("Forced stock tree did not reproduce stock physical plan")
    forced_result, forced_samples = engine.measure(sql, stock_tree)
    if forced_result != stock_result or forced_samples[0]["operator_tree"] != stock_samples[0]["operator_tree"]:
        raise RuntimeError("Forced stock execution differed from stock")

    requests = [read_tree(fields[0].split(":")[0]) for event, *fields in events if event == "request"]
    trees, search_space = candidates(stock_tree, requests, budget, rng)
    plans = []
    rejected = []
    stock_id = fingerprint(stock_plan)
    samples_by_plan = {stock_id: stock_samples}
    for tree in trees:
        try:
            start = perf_counter()
            physical, (_, selected, score), _ = engine.explain(sql, trace, tree=tree)
            explain_seconds = perf_counter() - start
            if selected != tree:
                raise RuntimeError("Forced tree was not selected")
            plan_id = fingerprint(physical)
            if plan_id not in samples_by_plan:
                result, samples = engine.measure(sql, tree, trials)
                if result != stock_result:
                    raise RuntimeError("Forced plan returned a different result")
                samples_by_plan[plan_id] = samples
            plans.append({"tree": tree, "plan_id": plan_id, "native_score": score,
                          "screen": samples_by_plan[plan_id], "physical": physical,
                          "explain_seconds": explain_seconds})
        except (RuntimeError, subprocess.TimeoutExpired, ValueError) as error:
            rejected.append({"tree": tree, "error": str(error)})

    def screen_seconds(candidate):
        return median(sample["seconds"] for sample in candidate["screen"])

    winner = min(plans, key=lambda plan: (screen_seconds(plan), plan["plan_id"]))
    best_score = min(plan["native_score"] for plan in plans)
    native_ties = [plan for plan in plans if plan["native_score"] == best_score]
    native = min(native_ties, key=lambda plan: (plan["plan_id"] != stock_id, plan["tree"]))
    confirmation = {"stock": [], "ranked": [], "native": []}
    representatives = {"stock": (stock_id, None), "ranked": (winner["plan_id"], winner["tree"]),
                       "native": (native["plan_id"], native["tree"])}
    for _ in range(trials):
        order = list(representatives)
        rng.shuffle(order)
        measured = {}
        for role in order:
            plan_id, tree = representatives[role]
            if plan_id not in measured:
                result, samples = engine.measure(sql, tree)
                if result != stock_result:
                    raise RuntimeError("Confirmation returned a different result")
                measured[plan_id] = samples[0]
            confirmation[role].append(measured[plan_id])

    medians = {role: median(s["seconds"] for s in samples)
               for role, samples in confirmation.items()}
    return {"status": "partial" if rejected else "ok", "search_mode": mode,
            "stock_tree": stock_tree, "stock_plan": stock_id,
            "stock_explain_seconds": stock_explain_seconds,
            "stock_memo_mismatch": any(event[0] == "memo_mismatch" for event in events),
            "generator": "recombine observed ordered splits",
            "search_space": search_space, "candidate_count": len(plans),
            "physical_count": len(samples_by_plan), "candidates": plans, "rejected": rejected,
            "ranked_tree": winner["tree"], "native_tree": native["tree"],
            "native_score_ties": len(native_ties),
            "native_tree_seen": native["tree"] in requests, "confirmation": confirmation,
            "stock_over_ranked": medians["stock"] / medians["ranked"],
            "native_over_ranked": medians["native"] / medians["ranked"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("database", type=Path)
    parser.add_argument("queries", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--budget", type=int, default=16)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--timeout", type=float, default=90)
    parser.add_argument("--memory", default="8GB")
    parser.add_argument("--query", action="append", help="Run selected IDs for a pilot")
    args = parser.parse_args()
    if args.budget < 1 or args.trials < 1:
        parser.error("Budget and trials must be positive")
    queries = sorted(path for path in args.queries.iterdir() if QUERY_ID.fullmatch(path.name))
    if len(queries) != 113:
        parser.error(f"Expected all 113 original JOB queries, found {len(queries)}")
    if args.query:
        queries = [path for path in queries if path.stem in args.query]
        if len(queries) != len(set(args.query)):
            parser.error("Unknown query ID")
    engine = Engine(args.binary, args.database, args.memory, args.timeout)
    with args.output.open("x") as output, tempfile.TemporaryDirectory() as work:
        for path in queries:
            sql = re.sub(r"\bat(?=[.,])", "at_", path.read_text()).strip()
            trace = Path(work) / "trace.tsv"
            rng = random.Random(f"{args.seed}/{path.stem}")
            try:
                result = rank_query(engine, sql, trace, args.budget, args.trials, rng)
            except (RuntimeError, subprocess.TimeoutExpired, ValueError) as error:
                result = {"status": "error", "error": str(error)}
            record = {"query": path.stem, "seed": args.seed, "budget": args.budget,
                      "trials": args.trials, "memory": args.memory, **result}
            output.write(json.dumps(record) + "\n")
            output.flush()
            print(path.stem, result["status"], flush=True)


if __name__ == "__main__":
    main()
