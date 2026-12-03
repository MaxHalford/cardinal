#!/usr/bin/env python3
"""Write a per-query table from the ranking and replay logs."""

import argparse
import csv
import json
from pathlib import Path
from statistics import median


def load(path):
    if path is None:
        return {}
    return {row["query"]: row for line in path.read_text().splitlines()
            for row in [json.loads(line)]}


def ratio(row, numerator, denominator):
    samples = row.get("confirmation", {})
    if numerator not in samples or denominator not in samples:
        return ""
    return median(v["seconds"] for v in samples[numerator]) / median(
        v["seconds"] for v in samples[denominator]
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ranking", type=Path, nargs="?")
    parser.add_argument("output", type=Path)
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--cardinality", type=Path)
    args = parser.parse_args()
    ranking = load(args.ranking)
    replay = load(args.replay)
    cardinality = load(args.cardinality)
    with args.output.open("x", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(["query", "ranking_status", "stock_search", "candidate_trees",
                         "physical_plans", "native_score_ties", "stock_over_ranked",
                         "native_over_ranked", "replay_status", "replay_search", "requests",
                         "new_requests", "replay_in_ranking_set", "stock_over_replay",
                         "replay_over_ranked", "stock_over_expanded_winner",
                         "replay_seconds", "oracle_collection_seconds", "blocking_request",
                         "infeasible_candidates", "replay_stock_error",
                         "cardinality_status", "cardinality_requests", "cardinality_plan_shape_changed",
                         "stock_over_exact_cardinality",
                         "cardinality_replay_seconds", "count_seconds", "cardinality_blocking_request",
                         "cardinality_stock_error"])
        for query in dict.fromkeys([*ranking, *replay, *cardinality]):
            row = ranking.get(query, {})
            cost = replay.get(query, {})
            cards = cardinality.get(query, {})
            expanded = max((value for role in ("stock", "ranked", "replay")
                            if (value := ratio(cost, "stock", role)) != ""), default="")
            writer.writerow([query, row.get("status"), row.get("search_mode"), row.get("candidate_count"),
                             row.get("physical_count"), row.get("native_score_ties"),
                             row.get("stock_over_ranked"), row.get("native_over_ranked"),
                             cost.get("status"), cost.get("search_mode"), cost.get("requests"),
                             len(cost.get("new_requests", [])), cost.get("in_ranking_set"),
                             ratio(cost, "stock", "replay"), ratio(cost, "replay", "ranked"),
                             expanded, cost.get("replay_seconds"),
                             cost.get("oracle_collection_seconds"), cost.get("blocking_request"),
                             cards.get("status"), cards.get("requests"), cards.get("plan_shape_changed"),
                             cards.get("stock_over_exact"),
                             cards.get("replay_seconds"), cards.get("count_seconds"),
                             cards.get("blocking_request"), cards.get("stock_error")])


if __name__ == "__main__":
    main()
