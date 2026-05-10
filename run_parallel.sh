#!/usr/bin/env bash
# Usage: ./run_parallel.sh <workers> <count_per_worker>
# Example: ./run_parallel.sh 3 5   # 3 workers * 5 accounts = 15 accounts total
set -u

workers="${1:-2}"
count="${2:-1}"

cd "$(dirname "$0")"

PY="./venv/bin/python"
[ -x "$PY" ] || PY="python3"

mkdir -p logs

ts="$(date +%Y%m%d_%H%M%S)"
pids=()

cleanup() {
  echo "[*] Stopping workers..."
  for pid in "${pids[@]}"; do
    kill "$pid" 2>/dev/null || true
  done
  wait 2>/dev/null || true
}
trap cleanup INT TERM

for i in $(seq 1 "$workers"); do
  log="logs/parallel_${ts}_w${i}.log"
  echo "[*] Worker $i -> $log"
  "$PY" DrissionPage_example.py --count "$count" > "$log" 2>&1 &
  pids+=($!)
  sleep 3
done

echo "[*] $workers workers launched, each running $count rounds"
echo "[*] tail -f logs/parallel_${ts}_w*.log"
wait
echo "[*] All workers done"
