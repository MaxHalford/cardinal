#!/usr/bin/env python3
"""Write a coverage-aware comparison of PostgreSQL oracle runs."""

import argparse
import csv
import json
from pathlib import Path
from statistics import median


def summarize(result_file, manifest):
    records = {}
    if result_file.exists():
        with result_file.open() as results:
            for line in results:
                record = json.loads(line)
                records[record["query"]] = record
    for qid in manifest["query_sha256"]:
        record = records.get(qid, {})
        output = {"suite": manifest["suite"], "treatment": manifest["treatment"],
                  "query": qid, "status": record.get("status", "pending")}
        if output["status"] == "ok":
            stock, oracle = (median(row["Execution Time"] for row in record["samples"][role])
                             for role in ("stock", "exact"))
            output.update(requests=record["requests"], stock_ms=stock, oracle_ms=oracle,
                          speedup=stock / oracle if oracle else None)
        elif output["status"] == "error":
            output["error"] = record["error"]
        yield output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    fields = ("suite", "treatment", "query", "status", "requests",
              "stock_ms", "oracle_ms", "speedup", "error")
    with args.output.open("w", newline="") as output:
        writer = csv.DictWriter(output, fields)
        writer.writeheader()
        for manifest_path in sorted(args.directory.glob("*/*.manifest.json")):
            manifest = json.loads(manifest_path.read_text())
            result_file = manifest_path.with_name(f'{manifest["treatment"]}.results.jsonl')
            writer.writerows(summarize(result_file, manifest))


if __name__ == "__main__":
    main()
