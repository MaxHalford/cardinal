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
    parser.add_argument("ranking", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--replay", type=Path)
    args = parser.parse_args()
    ranking = load(args.ranking)
    replay = load(args.replay)
    with args.output.open("x", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(["query", "ranking_status", "stock_search", "candidate_trees",
                         "physical_plans", "native_score_ties", "stock_over_ranked",
                         "native_over_ranked", "replay_status", "replay_search", "requests",
                         "new_requests", "replay_in_ranking_set", "stock_over_replay",
                         "replay_over_ranked", "stock_over_expanded_winner",
                         "replay_seconds", "oracle_collection_seconds", "blocking_request"])
        for query, row in ranking.items():
            cost = replay.get(query, {})
            expanded = max((value for role in ("stock", "ranked", "replay")
                            if (value := ratio(cost, "stock", role)) != ""), default="")
            writer.writerow([query, row["status"], row.get("search_mode"), row.get("candidate_count"),
                             row.get("physical_count"), row.get("native_score_ties"),
                             row.get("stock_over_ranked"), row.get("native_over_ranked"),
                             cost.get("status"), cost.get("search_mode"), cost.get("requests"),
                             len(cost.get("new_requests", [])), cost.get("in_ranking_set"),
                             ratio(cost, "stock", "replay"), ratio(cost, "replay", "ranked"),
                             expanded, cost.get("replay_seconds"),
                             cost.get("oracle_collection_seconds"), cost.get("blocking_request")])


if __name__ == "__main__":
    main()
