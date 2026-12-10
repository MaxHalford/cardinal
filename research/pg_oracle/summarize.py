#!/usr/bin/env python3
"""Write a coverage-aware comparison of PostgreSQL oracle runs."""

import argparse
import csv
import json
from pathlib import Path
from statistics import median


def summarize(result_file, request_file, manifest):
    records = {}
    if result_file.exists():
        with result_file.open() as results:
            for line in results:
                record = json.loads(line)
                records[record["query"]] = record
    requested = {}
    coverage = {}
    if request_file.exists():
        with request_file.open() as requests:
            for line in requests:
                event = json.loads(line)
                qid = event["query"]
                if event["event"] == "answer":
                    requested.setdefault(qid, set()).add(event["key"])
                if event["event"] == "complete":
                    coverage[qid] = set(event["hits"])
    for qid in manifest["query_sha256"]:
        record = records.get(qid, {})
        output = {"suite": manifest["suite"], "treatment": manifest["treatment"],
                  "query": qid, "status": record.get("status", "pending")}
        if output["status"] == "ok":
            hits = coverage.get(qid, set())
            logged = requested.get(qid, set())
            if not hits or not hits <= logged or len(logged) != record["requests"]:
                raise RuntimeError(f"Incomplete oracle log for {manifest['suite']} {qid}")
            if any(len(record["samples"][role]) != manifest["trials"] for role in ("stock", "exact")):
                raise RuntimeError(f"Incomplete timing trials for {manifest['suite']} {qid}")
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
    parser.add_argument("--require-complete", action="store_true")
    args = parser.parse_args()
    fields = ("suite", "treatment", "query", "status", "requests",
              "stock_ms", "oracle_ms", "speedup", "error")
    manifests = sorted(args.directory.glob("*/*.manifest.json"))
    rows = []
    expected = {(suite, treatment) for suite in ("job", "stats")
                for treatment in ("cardinality", "cost")}
    seen = set()
    for manifest_path in manifests:
        manifest = json.loads(manifest_path.read_text())
        treatment = manifest["treatment"]
        seen.add((manifest["suite"], treatment))
        rows.extend(summarize(manifest_path.with_name(f"{treatment}.results.jsonl"),
                              manifest_path.with_name(f"{treatment}.requests.jsonl"), manifest))
    with args.output.open("w", newline="") as output:
        writer = csv.DictWriter(output, fields)
        writer.writeheader()
        writer.writerows(rows)
    if args.require_complete and (seen != expected or any(row["status"] != "ok" for row in rows)):
        parser.exit(1, "The benchmark has incomplete queries or treatments.\n")


if __name__ == "__main__":
    main()
