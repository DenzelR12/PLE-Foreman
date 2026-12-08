# Foreman findings log

Evidence collected while building and validating Foreman, kept for the
Kaggle Writeup (its rubric scores Insight & Failure Analysis and
Engineering Reasoning directly). Every entry: what we observed, the
evidence, why it matters, what we changed. Newest last.

## 1. Time budgets must floor, not only scale (2026-12-08)

**Observation.** `kit check`'s smoke task (write `HELLO` to
`/app/hello.txt`, 599 s budget) failed: the run ended after exactly one
executed command (`pwd && ls -la /app`) with no file created.

**Evidence.** `smoke.json` from the check: `requests: 1`,
`kinds: {exec: 1}`, usage 5,680 in / 2,292 out tokens, and the harness's
own final message — "Time expired after inspecting `/app` … none of the
completion gates were met." The logged plan itself says time expired
*during planning*. The planner's wrap-up threshold was
`total × (1 − PLAN_SHARE)` = 539 s, leaving ~60 s for its first call;
Gemini 4 Neon, non-streaming at high reasoning effort, took 49.5 s to
answer a one-word ping in the model stage, so one real planner call
exceeded the share, the call timed out, and the harness injected its
"Time is up for this step" wrap-up. Every later step inherited that
framing; the worker spent its calls slowly, hit its own wrap-up, and
summarized instead of executing. The verifier never ran — its start
guard (`time_for`) silently skipped it.

**Why it matters.** Share-of-task budgeting is sound at 6 hours (10% =
36 min) and broken at 10 minutes. Latency of a single model call is a
budget input, not an implementation detail: at high reasoning effort a
non-streaming call can take minutes (the code already knew this — its
client timeout is 30 min — but the step budgets did not). A second,
subtler lesson: the wrap-up reply *contained all required plan
sections*, so the deterministic plan gate passed a plan that was really
a wrap-up artifact. Textual gates check content, not provenance.

**Change.** (a) Planner usable time floored at `MIN_PLAN_SEC` = 900 s
on any task where that fits. (b) Tasks ≤ `SHORT_TASK_SEC` = 1800 s run
a lean single-engineer path (plan inline, execute immediately) instead
of the plan/work/verify ceremony. (c) An execution gate in `solve()`:
a worker (or lean) step that executed zero tools is sent back once
with an explicit execute-now instruction — prose is not a deliverable.
(d) The failure and rule were added to `lessons.md`, which every role
loads.

## 2. New GCP projects start with zero Anthropic quota on Vertex AI

**Observation.** The check's model stage failed with HTTP 429 for
`google-cloud/claude-opus-5-5` while every other stage passed.

**Evidence.** Vertex error: "Quota exceeded for
aiplatform.googleapis.com/global_online_prediction_requests_per_base_model
with base model: anthropic-claude-opus." The console showed the quota
for that base model at limit **0** in the brand-new project
(`foreman-ai-517118`, created the same day). A quota-increase request
(60/min, competition justification) was answered within minutes by
cloudquota@google.com: declined for now — "if this is a new project
please wait 48h until you resubmit the request or until your Billing
account has additional history" (case #c59215a3b67d4bb6b7).

**Why it matters.** Quota is per base model, not per platform: Gemini
base models answered immediately in the same project (a one-word Neon
request returned HTTP 200), so the harness could be validated end to
end the same day on a different lane. For competitors, the practical
sequence is: create the GCP project on day one, request Anthropic
quota immediately, and expect a 48-hour cooling-off on a fresh
billing account. Note this wall exists only in self-run development —
Stage 2 finalists run on the evaluator's own proxy and quota.

**Change.** Declared-model validation proceeded on Gemini 4 Neon (the
model advisor's top-ranked lane, see #5); the Opus quota resubmission
is calendared for after the 48-hour window (Dec 10, 2026).

## 3. The model proxy's /health endpoint lies (in the safe direction)

**Observation.** During setup, the LiteLLM proxy's `/health` returned
HTTP 500 ("Internal server error") while the same proxy was
successfully serving chat completions.

**Evidence.** Proxy log: `ModuleNotFoundError: No module named
'prisma'` raised inside the health handler; data-plane requests in the
same log completed normally, and the check's model stage later passed
through this proxy.

**Why it matters.** Health endpoints and data planes fail
independently. Setup runbooks that gate on `/health` would have
declared a working system broken; we verified with a real completion
request instead — the only check that proves the path the harness
actually uses.

**Change.** None to the proxy (upstream kit component); the runbook
now treats a one-word completion through the proxy as the readiness
test.

## 4. The run environment is part of the harness problem

**Observation.** The development VM could run `kit validate` but not
`kit check`: its Docker daemon works with `--bridge=none`, yet image
pulls from docker.io / ghcr.io / public.ecr.aws TLS-time-out, and the
model stage needs a local GCP-authenticated proxy.

**Evidence.** `kit check` in a Docker Agentic Platform sandbox
(4 vCPU / 8 GB, $0.28/hr) on the same day: submission PASS, build PASS
(bundle 115 MiB, built in ~25 s), model PASS on the Gemini lane,
listen PASS. Google Colab (2 CPU / 12 GB) was ruled out by inspection:
no Docker daemon exists there, so it can never run the check.

**Why it matters.** "Does the harness work?" is inseparable from
"where can the official check run at all?" A reproducible, disposable
sandbox with working registry access turned a blocked validation into
a same-day result for about a dollar of compute.

**Change.** The sandbox is the designated check environment; setup is
scripted (clone both repos, install uv + gcloud, ADC login, start
proxy, run check) so a fresh sandbox reproduces it in minutes.

## 5. Published baselines: the harness is worth up to ~0.27 on a model

**Observation.** On the public dev leaderboard (ple-bench), the same
model scores very differently under different harnesses, and the
cheapest strong pairing is not the most expensive model.

**Evidence.** `benchmarks/models.csv` / `MODELS.md` (model advisor):
best overall 0.599 = Gemini 4 Neon + hermes at $13.01/task; a 0.591
Neon pairing costs 32% less; Gemini 4 Carbon + agy reaches 0.538 at
$5.10/task; Claude Opus 5.5's best is 0.551 at $17.30/task and one Opus
pairing is strictly dominated ($30.38 for the same 0.551). Per
discipline, Opus leads only civil; Neon leads electrical and
mechanical — and the hidden set is 41% mechanical / 32% electrical.

**Why it matters.** Stage 2 prizes go only to the performance-cost
Pareto frontier, and only one `model_api` may be declared. Model
choice is therefore an empirical, per-discipline, cost-aware decision
— which is why Foreman ships a model advisor that merges our own dev
runs with published baselines and flags dominated pairings, instead of
a model picked by reputation.

**Change.** First benchmarking loop queued in `MODELS.md`: the same
dev subset through Foreman on Opus 5.5 vs Gemini 4 Neon vs Gemini 4
Carbon; the advisor's recommendation sets the final declared model.

## 6. Small print that cost real time

- A shallow git clone makes the kit's files stage under-measure the
  repository against the 1 GiB limit and warn; `git fetch --unshallow`
  fixes it. The check measures what the *server* will clone, not the
  working tree.
- The files stage also warns on uncommitted changes ("the server
  builds a commit"): the check evaluates a commit, so the working
  state you tested is only the submission once it is committed.
- The check's stages are separable signals — submission / files /
  build / model / listen / smoke / MCP / cancel — and reading them
  individually (rather than the final "not ready") is what localized
  every failure above to exactly one cause.

## 7. The smoke fix, verified — and two warnings left (2026-12-08)

**Observation.** With the Finding #1 fix pushed (commit `da3cb57`),
the full `kit check` on the Gemini 4 Neon lane passed every stage:
submission, files (16 files, clean tree), build, model (Neon answered
in 25.0 s), listen, and smoke — `hello.txt` written, done in 247 s
with 3 requests and the final message `done`, against 1 request and
no file before the fix.

**Why it matters.** The before/after pair (1 request / no file /
"time expired" summary vs 3 requests / file written / `done`) is the
cleanest evidence in this log that the failure was budget structure,
not model capability — the same model, the same task, a different
time architecture.

**Still open (warnings, not failures).**
- MCP stage: the harness produced the right `/app/mcp.txt` content
  but made no HTTP request doing it — it found the answer another
  way. Held-out tasks can expose real MCP servers whose answers exist
  nowhere on disk, so the harness must learn to call MCP tools
  properly rather than route around them.
- Artifacts: a submission must also carry `artifacts/` from a full
  dev-set run (`eval/run.py`); that run is the next step.
- Runbook gotcha: `~/proxy.env` in the sandbox holds plain
  assignments, so a fresh shell must `set -a; source ~/proxy.env;
  set +a` — sourcing alone does not export the variables and the
  model stage fails with a misleading "not set" error.
