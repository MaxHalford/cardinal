#!/usr/bin/env python3
"""Load the pinned DuckDB experiment inputs into fresh PostgreSQL databases."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile


NULL = "__cardinal_oracle_null_b78291__"
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def psql(bin_dir, database, sql):
    return subprocess.run(
        [bin_dir / "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-d", database],
        input=sql, text=True, check=True, stdout=subprocess.PIPE,
    ).stdout


def job_projection(definition):
    columns = []
    for line in definition.strip().splitlines():
        name, kind, *_ = line.strip().split()
        if not IDENTIFIER.fullmatch(name):
            raise ValueError(f"Unexpected JOB column: {line}")
        if kind.rstrip(",") == "integer":
            columns.append(
                f"CASE WHEN {name} != CAST({name} AS INTEGER) "
                f"THEN error('Non-integer {name}') ELSE CAST({name} AS INTEGER) END AS {name}"
            )
        else:
            columns.append(name)
    return ", ".join(columns)


def load(args):
    job = args.suite == "job"
    schema = args.schema.resolve()
    data = args.data.resolve()
    pg = args.pg_bin.resolve()
    workload = args.workload.resolve()
    ddl = schema.read_text()
    definitions = dict(re.findall(r"^CREATE TABLE\s+(\w+)\s*\((.*?)^\);", ddl, re.I | re.M | re.S))
    tables = list(definitions)
    if not tables or len(tables) != len(set(t.lower() for t in tables)):
        raise ValueError("Expected distinct simple CREATE TABLE statements")
    subprocess.run([pg / "createdb", "--template=template0", args.database], check=True)

    files = []
    counts = {}
    with tempfile.TemporaryDirectory(prefix="cardinal-pg-load-") as directory:
        for table in tables:
            if not IDENTIFIER.fullmatch(table):
                raise ValueError(table)
            source = data / (table + (".parquet" if job else ".csv"))
            files.append(source)
            if job:
                target = Path(directory) / (table + ".csv")
                subprocess.run(
                    [args.duckdb.resolve(), "-batch", "-bail", "-no-agent", "-c",
                     f"COPY (SELECT {job_projection(definitions[table])} FROM read_parquet({literal(source)})) "
                     f"TO {literal(target)} (FORMAT CSV, HEADER, NULL {literal(NULL)});"],
                    check=True, stdout=subprocess.DEVNULL,
                )
            else:
                target = source
            options = f"FORMAT csv, HEADER true, NULL {literal(NULL)}" if job else "FORMAT csv, HEADER true"
            sql = f"COPY {table} FROM {literal(target)} WITH ({options});"
            counts[table] = sql
        statements = [ddl, *counts.values()]
        if args.indexes:
            statements.append(args.indexes.read_text())
        output = psql(pg, args.database, sql_transaction(statements))
    loaded = [int(line.split()[1]) for line in output.splitlines() if line.startswith("COPY ")]
    if len(loaded) != len(tables):
        raise RuntimeError(f"Expected COPY counts for every table: {output}")
    psql(pg, args.database, "VACUUM (FREEZE, ANALYZE);")
    return {
        "suite": args.suite,
        "database": args.database,
        "postgres": psql(pg, args.database, "SELECT version();").strip(),
        "schema_sha256": digest(schema),
        "index_sha256": digest(args.indexes) if args.indexes else None,
        "workload_sha256": {
            str(path.relative_to(workload)) if workload.is_dir() else path.name: digest(path)
            for path in (sorted(workload.glob("[0-9]*.sql")) if workload.is_dir() else [workload])
        },
        "input_sha256": {path.name: digest(path) for path in files},
        "rows": dict(zip(tables, loaded)),
    }


def sql_transaction(statements):
    return "\n".join(["BEGIN;", "SET LOCAL DateStyle TO 'ISO, MDY';", *statements, "COMMIT;"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=["job", "stats"])
    parser.add_argument("database")
    parser.add_argument("--pg-bin", required=True, type=Path)
    parser.add_argument("--schema", required=True, type=Path)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--workload", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--indexes", type=Path)
    parser.add_argument("--duckdb", type=Path)
    args = parser.parse_args()
    if args.suite == "job" and not args.duckdb:
        parser.error("--duckdb is required to export JOB parquet files")
    if args.manifest.exists():
        parser.error("manifest already exists")
    manifest = load(args)
    args.manifest.write_text(json.dumps(manifest, indent=2) + "\n")


if __name__ == "__main__":
    main()
