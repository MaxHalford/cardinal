#!/usr/bin/env python3
"""Find candidate pairs whose measured ordering changes with their parent tree."""

import argparse
from collections import defaultdict
from itertools import combinations
import json
from pathlib import Path
from statistics import median


def subtrees(tree):
    stack = []
    for end, token in enumerate(tree, 1):
        if token != "+":
            stack.append((end - 1, frozenset({token})))
            continue
        _, right = stack.pop()
        start, left = stack.pop()
        group = left | right
        stack.append((start, group))
        if end - start < len(tree):
            yield group, tree[start:end], tree[:start] + ("?",) + tree[end:]


def reversals(candidates, margin):
    observations = defaultdict(dict)
    for candidate in candidates:
        tree = tuple(candidate["tree"])
        elapsed = median(sample["seconds"] for sample in candidate["screen"])
        for group, child, context in subtrees(tree):
            observations[group, context][child] = (elapsed, candidate["plan_id"], tree)

    rankings = defaultdict(list)
    for (group, context), by_child in observations.items():
        for left, right in combinations(sorted(by_child), 2):
            a, b = by_child[left], by_child[right]
            if a[1] == b[1] or max(a[0], b[0]) < margin * min(a[0], b[0]):
                continue
            rankings[group, left, right].append((a[0] < b[0], context, a, b))

    for (_, left, right), cases in rankings.items():
        faster_left = next((case for case in cases if case[0]), None)
        faster_right = next((case for case in cases if not case[0]), None)
        if faster_left is not None and faster_right is not None:
            yield {"left": left, "right": right, "contexts": [faster_left, faster_right]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ranking", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--margin", type=float, default=1.2)
    args = parser.parse_args()
    with args.ranking.open() as ranking, args.output.open("x") as output:
        for line in ranking:
            row = json.loads(line)
            for reversal in reversals(row.get("candidates", []), args.margin):
                output.write(json.dumps({"query": row["query"], **reversal}) + "\n")


if __name__ == "__main__":
    main()
