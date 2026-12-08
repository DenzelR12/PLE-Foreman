# Model benchmarking & routing — how Foreman picks its model

## The hard rule that shapes everything

Stage 2 runs **one** declared `model_api`. The evaluator proxy blocks every
other model endpoint and any custom key, and the local proxy key is scoped
to the declared model. So there is **no model switching inside a task** in
Stage 2. Routing happens in the two places the rules allow:

1. **Between dev runs (selection routing)** — benchmark candidate models on
   the dev set, compare score vs cost, then commit the winner as the single
   `model_api` in `submission.yaml`. This is what the advisor automates.
2. **Inside the model (effort routing)** — `serve.py` already sets reasoning
   effort by model family (max for Claude/GLM/GPT-class, high for Gemini,
   which refuses max), and the plan/work/verify time shares decide how much
   of the budget the expensive reasoning steps get.

## The benchmarking loop ("keep pushing the benchmarks")

After every dev run on your machine:

```bash
# 1. run a candidate on the dev set (subset first, it's cheaper)
uv run python eval/run.py ../foreman --env-file local.env --tasks <subset>

# 2. feed the results to the advisor and record them in the ledger
python3 ../foreman/tools/model_advisor.py \
  --run runs/<run>/results.json --model google-cloud/<candidate> \
  --dev-set eval/dev_set.yaml --record

# 3. read the recommendation, set model_api in submission.yaml, repeat
```

`benchmarks/ledger.csv` accumulates every recorded run, so the comparison
compounds across sessions instead of restarting from vibes — the same
compounding pattern as `lessons.md`, applied to models.

## What the advisor computes

- **Merged table**: published leaderboard baselines (`benchmarks/models.csv`,
  ple-bench, crawled 2026-12-08) next to your own runs.
- **Pareto frontier** on score vs cost per task ($ when the run records it,
  tokens otherwise — the competition's cost is token-price based, so tokens
  rank runs the same way).
- **Recommendation**: the highest-scoring frontier model for `model_api`.
- **Cheaper-model suggestion**: any frontier model within 0.02 score of the
  leader at ≥30% less cost gets flagged — prizes are awarded on the
  performance-cost Pareto frontier, so a near-tie at much lower cost can
  outrank the raw leader.
- **Per-discipline leaders** from your runs (task → discipline parsed from
  `dev_set.yaml`): which model is best at structural / civil / electrical /
  mechanical in *this* harness. The hidden set is 41% mechanical and 32%
  electrical (vs 24% / 31% in dev), so weight those two heaviest when the
  overall scores are close. This table is also exactly what Stage 1 rubric
  criterion 3 (Cross-Model Generalizability, 15 pts) asks for.

## What the published baselines already say (2026-12-08)

- **Gemini 4 Neon is the model to beat**: dev leader at 0.599 (hermes
  harness, $13.01/task), and near-leader pairings at $8.84 and $7.94/task.
- **Gemini 4 Carbon + agy at $5.10/task scores 0.538** — the cheapest strong
  pairing on the board, only 0.061 behind the leader.
- **Opus 5.5's best is 0.551 at $17.30/task**, and its codex pairing is
  strictly dominated (same score, $30.38). Opus leads civil in the published
  per-discipline table; Neon leads electrical and mechanical.
- Implication for Foreman: Opus 5.5 is the current `model_api` because the
  plan-verify lineage was built and tuned on it — but the first benchmarking
  loop should run the same dev subset on **Neon** and **Carbon** through
  Foreman itself. Harness × model interaction is real (the same model swings
  up to 0.27 across harnesses), so published numbers shortlist candidates;
  only Foreman's own runs pick the winner.

## Honesty note

The advisor was tested end-to-end on synthetic `results.json` fixtures
(built from the real 29 dev task ids/domains) — its parsing, Pareto,
cheaper-alternative, and per-discipline logic all verified. The synthetic
runs were **not** recorded in the ledger; the ledger starts empty and only
ever contains real runs.
