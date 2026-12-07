#!/bin/sh
set -eu

if [ "$#" -ne 9 ]; then
    echo "Usage: $0 python pg-bin build-id job-db job-queries job-manifest stats-db stats-queries stats-manifest" >&2
    exit 2
fi
: "${PGORACLE_OUTPUT:?Set PGORACLE_OUTPUT to the results directory}"

python=$1
pg_bin=$2
build_id=$3
job_db=$4
job_queries=$5
job_manifest=$6
stats_db=$7
stats_queries=$8
stats_manifest=$9
script_dir=$(dirname "$0")

run_suite() {
    "$python" "$script_dir/run.py" "$1" "$2" "$3" "$PGORACLE_OUTPUT/$1" \
        --psql "$pg_bin/psql" --build-id "$build_id" --data-manifest "$4" --treatment "$5"
}

for treatment in cardinality cost; do
    run_suite stats "$stats_db" "$stats_queries" "$stats_manifest" "$treatment"
    run_suite job "$job_db" "$job_queries" "$job_manifest" "$treatment"
done

"$python" "$script_dir/summarize.py" "$PGORACLE_OUTPUT" \
    "$PGORACLE_OUTPUT/coverage.csv" --require-complete
