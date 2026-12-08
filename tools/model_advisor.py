#!/usr/bin/env python3
"""Foreman model advisor: keep benchmarking the sponsored models, and say
which one should be the submission's single `model_api`.

Why this exists: Stage 2 runs exactly ONE declared model -- the evaluator
proxy blocks every other model endpoint -- so model routing cannot happen
inside a task. It happens here, between dev runs:

  1. Run the dev set (or a subset) on a candidate model.
  2. Feed its results.json to this advisor (with --record to keep the ledger).
  3. The advisor merges your runs with the published leaderboard baselines,
     computes the score-vs-cost Pareto frontier, per-discipline leaders,
     and a cheaper-model suggestion when one is nearly as good for much less.
  4. Set `model_api` in submission.yaml to the recommendation and re-run.

Usage:
  python3 tools/model_advisor.py
  python3 tools/model_advisor.py --run runs/neon/results.json --model google-cloud/gemini-4-neon --record
  python3 tools/model_advisor.py --run a.json --model M1 --run b.json --model M2 --dev-set ../ple/eval/dev_set.yaml

Cost basis: a run's $ cost is used when results.json carries one; otherwise
token totals are the cost proxy (the competition's Pareto cost is computed
from sponsored-model token prices, so tokens rank runs the same way).
"""

import argparse
import csv
import json
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).parent.parent
BASELINES = HERE / "benchmarks" / "models.csv"
LEDGER = HERE / "benchmarks" / "ledger.csv"

SCORE_KEYS = ("score", "reward", "normalized_score")
COST_KEYS = ("cost_usd", "cost", "total_cost_usd")
TOKEN_KEYS = ("n_input_tokens", "n_output_tokens", "input_tokens",
              "output_tokens", "total_tokens", "tokens")


def load_baselines():
  rows = []
  if BASELINES.exists():
    for r in csv.DictReader(BASELINES.open()):
      rows.append({
          "model": r["model_api"], "score": float(r["best_dev_score"]),
          "cost": float(r["cost_per_task_usd"]), "cost_kind": "usd",
          "label": f"published ({r['best_harness']})",
          "per_task": True,
      })
  return rows


def walk_tasks(node, out):
  """Collect per-task dicts from a results.json of unknown exact shape."""
  if isinstance(node, dict):
    score = next((node[k] for k in SCORE_KEYS
                  if isinstance(node.get(k), (int, float))), None)
    tid = node.get("task_id") or node.get("task") or node.get("id")
    if score is not None and isinstance(tid, str):
      tokens = 0
      for k in TOKEN_KEYS:
        if isinstance(node.get(k), (int, float)):
          tokens += node[k]
      cost = next((node[k] for k in COST_KEYS
                   if isinstance(node.get(k), (int, float))), None)
      out.append({"id": tid, "score": float(score),
                  "tokens": tokens, "cost": cost})
    for v in node.values():
      walk_tasks(v, out)
  elif isinstance(node, list):
    for v in node:
      walk_tasks(v, out)


def load_run(path, model):
  data = json.loads(pathlib.Path(path).read_text())
  tasks = []
  walk_tasks(data, tasks)
  if not tasks:
    raise SystemExit(f"no per-task scores found in {path}")
  n = len(tasks)
  mean = sum(t["score"] for t in tasks) / n
  tokens = sum(t["tokens"] for t in tasks)
  costs = [t["cost"] for t in tasks if t["cost"] is not None]
  if costs:
    cost, kind = sum(costs) / n, "usd"
  elif tokens:
    cost, kind = tokens / n, "tokens"
  else:
    cost, kind = None, "unknown"
  return {"model": model, "score": mean, "cost": cost, "cost_kind": kind,
          "label": f"local run {pathlib.Path(path).name}", "per_task": True,
          "tasks": tasks}


def load_domains(dev_set):
  """task id -> discipline, parsed from dev_set.yaml without a YAML lib."""
  domains, current = {}, None
  for line in pathlib.Path(dev_set).read_text().splitlines():
    m = re.match(r"- id:\s*(\S+)", line)
    if m:
      current = m.group(1)
    m = re.match(r"\s+domain:\s*(.+?)\s*$", line)
    if m and current:
      domains[current] = m.group(1).replace(" engineering", "")
  return domains


def pareto(rows):
  """Rows not dominated on (score up, cost down), same cost_kind only."""
  out = []
  for r in rows:
    if r["cost"] is None:
      continue
    dominated = any(
        o is not r and o["cost_kind"] == r["cost_kind"]
        and o["score"] >= r["score"] and o["cost"] <= r["cost"]
        and (o["score"] > r["score"] or o["cost"] < r["cost"])
        for o in rows if o["cost"] is not None)
    if not dominated:
      out.append(r)
  return sorted(out, key=lambda r: -r["score"])


def main():
  ap = argparse.ArgumentParser(description=__doc__)
  ap.add_argument("--run", action="append", default=[],
                  help="results.json from eval/run.py (repeatable)")
  ap.add_argument("--model", action="append", default=[],
                  help="model_api for each --run, in the same order")
  ap.add_argument("--dev-set", default=None,
                  help="dev_set.yaml for per-discipline breakdown")
  ap.add_argument("--record", action="store_true",
                  help="append local runs to benchmarks/ledger.csv")
  args = ap.parse_args()
  if len(args.run) != len(args.model):
    raise SystemExit("--run and --model must be given in pairs")

  rows = load_baselines()
  local = [load_run(p, m) for p, m in zip(args.run, args.model)]
  rows += [{k: v for k, v in r.items() if k != "tasks"} for r in local]

  if args.record:
    new = not LEDGER.exists()
    with LEDGER.open("a", newline="") as f:
      w = csv.writer(f)
      if new:
        w.writerow(["model", "mean_score", "cost_per_task", "cost_kind",
                    "source"])
      for r in local:
        w.writerow([r["model"], f"{r['score']:.4f}",
                    "" if r["cost"] is None else f"{r['cost']:.2f}",
                    r["cost_kind"], r["label"]])
    print(f"recorded {len(local)} run(s) in {LEDGER}\n")

  print("== All known pairings (published baselines + your runs) ==")
  for r in sorted(rows, key=lambda r: -r["score"]):
    c = "n/a" if r["cost"] is None else (
        f"${r['cost']:.2f}/task" if r["cost_kind"] == "usd"
        else f"{r['cost']:,.0f} tok/task")
    print(f"  {r['score']:.3f}  {c:>16}  {r['model']:<38} {r['label']}")

  front = pareto(rows)
  print("\n== Pareto frontier (score vs cost, per cost basis) ==")
  for r in front:
    c = (f"${r['cost']:.2f}" if r["cost_kind"] == "usd"
         else f"{r['cost']:,.0f} tok")
    print(f"  {r['score']:.3f} @ {c}/task  {r['model']}  [{r['label']}]")

  if front:
    best = front[0]
    print(f"\nRECOMMENDATION for submission.yaml model_api: {best['model']}")
    print(f"  highest frontier score {best['score']:.3f} "
          f"({best['label']})")
    # cheaper-model suggestion: within 0.02 score, >=30% cheaper, same basis
    for r in front[1:]:
      if (r["cost_kind"] == best["cost_kind"] and best["cost"]
          and r["score"] >= best["score"] - 0.02
          and r["cost"] <= 0.7 * best["cost"]):
        saving = 100 * (1 - r["cost"] / best["cost"])
        print(f"  CHEAPER ALTERNATIVE: {r['model']} scores "
              f"{r['score']:.3f} (within 0.02) at {saving:.0f}% less cost "
              f"-- on a cost-Pareto tiebreak this can outrank the leader.")

  if args.dev_set and local:
    domains = load_domains(args.dev_set)
    print("\n== Per-discipline leaders (your runs; hidden set is "
          "41% mechanical, 32% electrical, 16% civil, 11% structural) ==")
    discs = sorted(set(domains.values()))
    for d in discs:
      best = None
      for r in local:
        ts = [t for t in r["tasks"] if domains.get(t["id"]) == d]
        if ts:
          mean = sum(t["score"] for t in ts) / len(ts)
          if best is None or mean > best[1]:
            best = (r["model"], mean, len(ts))
      if best:
        print(f"  {d:<12} {best[0]:<38} {best[1]:.3f} over {best[2]} tasks")
    print("  Note: Stage 2 takes ONE model for all disciplines -- use this "
          "to weight the overall pick toward mechanical/electrical, and to "
          "fill the writeup's cross-model table.")
  return 0


if __name__ == "__main__":
  sys.exit(main())
