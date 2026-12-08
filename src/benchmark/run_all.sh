###!!!!!!!!!!! not working!!!
#!/usr/bin/env bash
set -e

rm -f results_scaling.csv

for impl in sql orm; do
  for scenario in write_only read_only mixed; do
    for count in 100 500 1000; do
      echo "=== Running: impl=$impl | scenario=$scenario | count=$count ==="
      docker compose run --rm bench_runner python benchmark/run_bench.py --impl "$impl" --scenario "$scenario" --count "$count"
    done
  done
done
