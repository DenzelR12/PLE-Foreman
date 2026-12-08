# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Foreman: a plan-work-verify harness for physical-engineering tasks.

Built on Google's plan-verify sample. Three specialized roles per task:

1. The Foreman (planner) inventories ALL input files, routes the discipline,
   and writes a plan with a units ledger, governing codes evidenced in the
   files, hard gates, and a verification method per deliverable.
2. The worker executes the plan, computing only with runnable Python code
   (never by hand), converting units explicitly, and satisfying hard gates
   before polishing deliverables.
3. The verifier is an independent checking engineer: it recomputes key
   numbers from the ORIGINAL inputs with its own code, checks units, hard
   gates, paths and formats, and replies `PASS` or lists specific gaps,
   which go back to the worker for up to `MAX_FIX_ROUNDS` fix rounds.

The planner and verifier receive only `bash` and `read_file` and are
instructed not to modify any files.
"""

import asyncio
import json
import os
import re

import openai
import taskbridge

MODEL = os.environ["MODEL_NAME"]
# The model's highest reasoning level: max for Claude, GLM, GPT-6 and
# DeepSeek-V4, high for the others (Gemini refuses max). REASONING_EFFORT
# overrides it.
MAX_EFFORT_MODELS = ("claude", "glm", "gpt-6", "deepseek-v4")
EFFORT = os.environ.get("REASONING_EFFORT") or (
    "max" if any(m in MODEL.lower() for m in MAX_EFFORT_MODELS) else "high"
)
# a fix round wraps up this long before the time limit, and a wrap-up call may
# take as long
WRAP_UP_SEC = 240
WRAP_UP = {
    "role": "user",
    "content": "Time is up for this step. Stop and reply with your answer.",
}
RESULT_CHARS = 20_000  # a longer tool result loses its middle
# Seconds between retries once the SDK's own quick retries are exhausted.
RETRY_WAITS = (5, 15, 30, 60, 120)
# How endpoints word a 400 saying the conversation no longer fits the context
# window: Claude, OpenAI and vLLM, Gemini, xAI.
CONTEXT_FULL = re.compile(
    r"context.?(length|window)|prompt is too long|maximum prompt length"
    r"|exceed[^.]{0,40}(token|context)",
    re.I,
)
CUT_KEEP = 1000  # characters a tool result keeps once the context is full
# times in a row an empty or cut-off reply gets a "continue" before the run
# stops
MAX_NUDGES = 3
# lower it for a small context window
MAX_OUTPUT_TOKENS = int(os.environ.get("MAX_OUTPUT_TOKENS", "32000"))
# Claude caches a prompt prefix only when marked with cache_control. Each call
# marks the system prompt and the latest message (using 2 of Claude's 4 cache
# breakpoints) so each turn reads the prior conversation from cache. Other
# providers cache automatically without markers.
CACHE_MARK = "claude" in MODEL.lower()
# the planner wraps up once it has used this share of the task's time
PLAN_SHARE = 0.1
# the worker wraps up when this share is left, to keep time for checking and
# fixing
CHECK_SHARE = 0.25
# a check or a fix round starts only with this long to work before its own
# wrap-up
MIN_STEP_SEC = 120
MAX_FIX_ROUNDS = 2
# the planner always gets at least this many seconds before its wrap-up,
# however short the task: one slow non-streaming call (high reasoning effort
# can take minutes) must never eat the planner's whole share and push the
# run into wrap-up framing from the first step (FINDINGS.md #1)
MIN_PLAN_SEC = 900
# at or below this total task time the full plan/work/verify ceremony costs
# more than it buys, so solve() runs one lean engineer step instead
SHORT_TASK_SEC = 1800
# the lean step wraps up when this share of the task is left
LEAN_RESERVE_SHARE = 0.05

# The evaluator sets OPENAI_BASE_URL and OPENAI_API_KEY for every model.
# The SDK handles quick retries; recover() handles longer backoffs. Because
# calls are non-streaming, a max-effort response can take over 15 minutes
# before any bytes arrive, so the timeout matches the egress proxy's 30-minute
# idle limit.
client = openai.AsyncOpenAI(max_retries=5, timeout=1800)


# --- Foreman additions: compounding lessons + discipline skills ----------
# lessons.md is the CLAUDE.md equivalent: distilled rules from past failures,
# loaded into every role. skills/<discipline>.md files are loaded just in
# time, only for the discipline(s) the plan routes to (progressive
# disclosure: keep the base prompts lean, pull detail when relevant).
import pathlib

_HERE = pathlib.Path(__file__).parent


def _read_local(rel):
  try:
    return (_HERE / rel).read_text().strip()
  except OSError:
    return ""


LESSONS = _read_local("lessons.md")
DISCIPLINES = ("structural", "civil", "electrical", "mechanical")
SKILLS = {d: _read_local(f"skills/{d}.md") for d in DISCIPLINES}
PLAN_SECTIONS = (
    "INVENTORY", "DISCIPLINE", "DELIVERABLES", "UNITS LEDGER", "METHOD",
    "VERIFICATION",
)


def missing_plan_sections(plan):
  """Returns the required Foreman plan sections absent from `plan`."""
  low = plan.lower()
  return [s for s in PLAN_SECTIONS if s.lower() not in low]


def skills_for(plan):
  """Returns the discipline skill texts the plan routes to (may be empty)."""
  low = plan.lower()
  return [SKILLS[d] for d in DISCIPLINES if d in low and SKILLS[d]]


PLANNER = """You are the FOREMAN planning an engineering task that another engineer will carry out in a Linux \
container with no internet access. Inspect ALL of the task's files first with your tools (bash starts in \
{workdir}) -- PDFs, spreadsheets, drawings/CAD/IFC, emails and logs -- but do not create or change any file. \
Then reply with a plan in exactly these sections: \
(1) INVENTORY: every input file and what it contains. \
(2) DISCIPLINE: structural, civil, electrical, or mechanical (or the mix), and the governing codes/standards the \
files invoke (e.g. ASCE 7, AISC 360, NEC, ASHRAE) -- only codes actually evidenced in the files. \
(3) DELIVERABLES: each required deliverable with its exact path, format, and every section/part the task asks for. \
(4) UNITS LEDGER: every quantity that matters, its units as given, and the units the deliverable must use; flag \
any mixed-unit traps (imperial/metric, in/ft, kips/lb, minutes/hours). \
(5) METHOD: the engineering method and formulas for each calculation, the data source in the files for every \
input, and any hard gates -- a constraint, limit, or pass/fail criterion where one wrong value fails the task. \
(6) VERIFICATION: how each deliverable and each hard gate will be independently recomputed and checked."""

WORKER = """You are an expert engineer working on a task in a Linux container with no internet access. Your tools \
act inside it, and bash starts in {workdir}. A Foreman plan follows the task; use it, and correct it where the \
files show it is wrong. Rules that override any shortcut: \
(1) COMPUTE WITH CODE, NEVER BY HAND: write a Python script for every calculation, run it, and keep the script \
in the workdir; state every input, its source file, and its units in the script. \
(2) UNITS: convert explicitly in code and print units with every result; re-check the plan's units ledger before \
writing any number into a deliverable. \
(3) HARD GATES FIRST: satisfy every constraint/limit in the plan before polishing prose; if a gate cannot be met \
from the files, say so in the deliverable rather than inventing data. \
(4) Write each deliverable exactly where and in the format the task asks, cite the source file/code clause for \
key results, then open each deliverable again and check it against the plan. \
When you are done, reply without calling a tool: a short summary of each deliverable, where it is, the key \
results with units, and which hard gates were checked."""

VERIFIER = """You are an independent checking engineer on a task in a Linux container. You get the task, the \
Foreman plan, and the engineer's summary. Open every deliverable with your tools (bash starts in {workdir}) and \
check it against the task: the exact path, the format, every part the task asks for, and the key numbers -- \
RECOMPUTED INDEPENDENTLY with your own Python code from the original input files, not by re-reading the \
worker's script. Specifically check: (a) unit conversions, (b) every hard gate/constraint in the plan, \
(c) that no number appears without a traceable source in the input files, (d) that spreadsheet/CAD/drawing \
outputs open and contain the claimed values. Do not create or change any file. If everything holds, reply with \
the single word PASS and nothing else. Otherwise reply with a numbered list of the gaps, each specific enough \
to fix, naming the correct value and its source where you recomputed one."""


def tool(name, description, **params):
  """Builds an OpenAI function-tool definition dictionary.

  Args:
    name: Tool function name.
    description: Human-readable tool description.
    **params: Parameter names mapped to their JSON Schema type strings.

  Returns:
    An OpenAI function-tool specification dictionary.
  """
  return {
      "type": "function",
      "function": {
          "name": name,
          "description": description,
          "parameters": {
              "type": "object",
              "properties": {k: {"type": v} for k, v in params.items()},
              "required": list(params),
          },
      },
  }


TOOLS = [
    tool(
        "bash",
        "Run a bash command (120 s limit) and return its exit code and output.",
        command="string",
    ),
    tool("read_file", "Read a text file.", path="string"),
    tool(
        "write_file",
        "Create or overwrite a file; parent folders are created.",
        path="string",
        content="string",
    ),
]
READ_ONLY = TOOLS[:2]


def clip(text):
  """Truncates `text` in the middle if it exceeds `RESULT_CHARS` characters.

  Args:
    text: Tool output string to clip.

  Returns:
    The original string if within `RESULT_CHARS`, or a middle-truncated string.
  """
  if len(text) <= RESULT_CHARS:
    return text
  half = RESULT_CHARS // 2
  return (
      f"{text[:half]}\n[... {len(text) - RESULT_CHARS} characters cut"
      f" ...]\n{text[-half:]}"
  )


def marked(messages):
  """Returns the messages a model call sends.

  For Claude, this is a copy whose system prompt and newest message carry
  `cache_control`. The stored conversation stays as it is, so each turn marks
  its own newest message.

  Args:
    messages: The conversation so far, in OpenAI chat format.

  Returns:
    `messages` itself for other models, or the marked copy for Claude.
  """
  if not CACHE_MARK:
    return messages
  out = list(messages)
  for i in {0, len(out) - 1}:
    m, content = out[i], out[i].get("content")
    if isinstance(content, str) and content:
      out[i] = {
          **m,
          "content": [{
              "type": "text",
              "text": content,
              "cache_control": {"type": "ephemeral"},
          }],
      }
    else:
      out[i] = {**m, "cache_control": {"type": "ephemeral"}}
  return out


async def run_tool(session, fn):
  """Executes a single tool call in the task container and returns its output.

  Rewrites `fn["arguments"]` as canonical JSON (or `"{}"` if invalid) so the
  conversation history remains valid for strict endpoints. Any tool failure is
  returned as an error string for the model.

  Args:
    session: Active `taskbridge.Session` connected to the task container.
    fn: Function-call dictionary containing `name` and `arguments`.

  Returns:
    The clipped tool output or error string to send back to the model.
  """
  name = fn["name"]
  try:
    args = json.loads(fn["arguments"] or "{}")
    if not isinstance(args, dict):
      raise TypeError("not a JSON object")
    fn["arguments"] = json.dumps(args, allow_nan=False)
  except (TypeError, ValueError) as exc:
    fn["arguments"] = "{}"
    return (
        f"error: the arguments are not a JSON object ({exc}); send the call"
        " again"
    )
  try:
    if name == "bash":
      result = await session.exec(args["command"])
      return clip(f"exit code {result['exit_code']}\n{result['output']}")
    if name == "read_file":
      return clip(
          (await session.read_file(args["path"])).decode("utf-8", "replace")
      )
    if name == "write_file":
      return (
          f"wrote {await session.write_file(args['path'], args['content'])}"
          f" bytes to {args['path']}"
      )
    return f"error: there is no tool named {name}"
  # ValueError: content with an unpaired surrogate
  except (taskbridge.TaskError, KeyError, ValueError) as exc:
    return f"error: {type(exc).__name__}: {exc}"


async def recover(session, messages, exc, waits, until):
  """Handles a failed model call and returns whether to retry.

  On a 400 context-overflow error, shortens the oldest tool results. On a rate
  limit, server error, or connection drop, sleeps for the next interval in
  `RETRY_WAITS` (capped at the step's wrap-up deadline). Errors are logged
  rather than added to the conversation.

  Args:
    session: Active `taskbridge.Session` for the task.
    messages: The conversation, shortened in place when the context is full.
    exc: The `openai.APIError` the call raised.
    waits: Iterator over the remaining intervals in `RETRY_WAITS`.
    until: Seconds before the time limit at which the step wraps up.

  Returns:
    `True` to retry the call, `False` to re-raise.
  """
  status = getattr(exc, "status_code", None)  # None: no HTTP answer
  if status == 400 and CONTEXT_FULL.search(str(exc)):
    return await shorten(session, messages)
  wait = next(waits, None)
  if wait is None or not (
      status is None or status in (408, 409, 429) or status >= 500
  ):
    return False
  left = session.time_left()
  if left is not None and left > until:
    wait = min(wait, left - until)
  await session.log(
      f"model call failed ({str(exc)[:200]}); again in {wait:.0f} s"
  )
  await asyncio.sleep(wait)
  return True


async def shorten(session, messages):
  """Truncates the older half of long tool results to `CUT_KEEP` characters.

  Repeated calls truncate progressively newer results. Claude's thinking blocks
  are kept intact because each block's signature is self-contained and Claude
  rejects tool loops if the latest assistant turn loses its thinking block.

  Args:
    session: Active `taskbridge.Session` for the task.
    messages: The conversation, modified in place.

  Returns:
    Whether any tool result was truncated.
  """
  long = [
      n
      for n, m in enumerate(messages)
      if m["role"] == "tool" and len(m["content"]) > 2 * CUT_KEEP
  ]
  if not long:
    return False
  cut = long[: max(1, len(long) // 2)]
  for n in cut:
    messages[n]["content"] = (
        messages[n]["content"][:CUT_KEEP]
        + "\n[... cut to save context; run the tool again if needed]"
    )
  await session.log(f"context full: cut {len(cut)} old tool results")
  return True


def conversation(system, session, prompt):
  """Creates the initial `[system, user]` message list for a role.

  Args:
    system: System prompt template containing `{workdir}`.
    session: Active `taskbridge.Session` providing `workdir`.
    prompt: Initial user message content.

  Returns:
    A two-element list of OpenAI chat message dictionaries.
  """
  content = system.format(workdir=session.workdir)
  if LESSONS:
    content += f"\n\n## Standing lessons from past failures\n{LESSONS}"
  return [
      {"role": "system", "content": content},
      {"role": "user", "content": prompt},
  ]


async def agent(session, messages, tools, until, final=False):
  """Runs the tool-calling loop on `messages` until the model answers.

  Prompts the model to wrap up immediately once fewer than `until` seconds
  remain on the task clock. When `final` is `True`, updates
  `session.final_message` with each non-empty response.

  Args:
    session: Active `taskbridge.Session` for the task.
    messages: Mutable conversation history list.
    tools: List of OpenAI tool definitions available to this role.
    until: Remaining task time threshold (in seconds) at which this step wraps
      up.
    final: Whether to record responses in `session.final_message`.

  Returns:
    The final text response produced by this agent step.
  """
  # head: the start of an answer cut off at the output limit
  nudges, head, waits = 0, "", iter(RETRY_WAITS)
  while True:
    left = session.time_left()  # None when the task has no time limit
    wrap_up = left is not None and left < until
    if wrap_up and messages[-1:] != [WRAP_UP]:  # asked once, also on a retry
      messages.append(dict(WRAP_UP))
    # A call still running when the wrap-up starts is stopped. The wrap-up call
    # itself gets at most WRAP_UP_SEC and stops at the time limit; if it takes
    # longer, the step returns head, its answer so far.
    if left is None:
      timeout = None
    elif wrap_up:
      timeout = min(WRAP_UP_SEC, left)
    else:
      timeout = left - until
    try:
      reply = await asyncio.wait_for(
          client.chat.completions.create(
              model=MODEL,
              messages=marked(messages),
              tools=tools,
              tool_choice="none" if wrap_up else "auto",
              reasoning_effort=EFFORT,
              max_completion_tokens=MAX_OUTPUT_TOKENS,
          ),
          timeout,
      )
    except asyncio.TimeoutError:
      if wrap_up:
        return head
      continue
    except openai.APIError as exc:
      if await recover(session, messages, exc, waits, until):
        continue
      raise
    waits = iter(RETRY_WAITS)
    if reply.usage:
      details = getattr(reply.usage, "prompt_tokens_details", None)
      await session.usage(
          MODEL,
          reply.usage.prompt_tokens,
          reply.usage.completion_tokens,
          getattr(details, "cached_tokens", 0) or 0,
      )
    message, cut = (
        reply.choices[0].message,
        reply.choices[0].finish_reason == "length",
    )
    text = head + (message.content or "")
    if final and text:
      session.final_message = text
    # sent back as returned: Gemini refuses a tool call without its thought
    # signature
    turn = message.model_dump(exclude_none=True)
    if wrap_up or not message.tool_calls:
      turn.pop("tool_calls", None)  # calls made at the wrap-up are not run
      if message.content:
        # a fix round, or the request to go on after a cut-off reply, continues
        # from this answer
        messages.append(turn)
      if wrap_up or (message.content and not cut) or nudges == MAX_NUDGES:
        return text
      nudges, head = nudges + 1, text
      messages.append({
          "role": "user",
          "content": (
              "Your reply was cut off; continue where it stopped."
              if cut
              else "Continue, and finish with your answer."
          ),
      })
      continue
    nudges, head = 0, ""
    messages.append(turn)
    for call in turn["tool_calls"]:
      await session.log(
          f"{call['function']['name']} {call['function']['arguments'][:200]}"
      )
      content = await run_tool(session, call["function"])
      session._tool_runs = getattr(session, "_tool_runs", 0) + 1
      messages.append(
          {"role": "tool", "tool_call_id": call["id"], "content": content}
      )
    if left is not None:
      messages[-1]["content"] += (
          f"\n[{int((session.time_left() - until) // 60)} minutes left for this"
          " step]"
      )


async def solve(session):
  """Executes the planner, worker, and verifier loop for `session`.

  Args:
    session: Active `taskbridge.Session` for the task.

  Returns:
    The final summary message from the worker.
  """
  total = session.time_left()

  def until(share):
    """Computes the remaining seconds when `share` of total task time is left.

    Args:
      share: Fraction of total task time remaining (`0.0` to `1.0`).

    Returns:
      Remaining seconds threshold, or `0` if the task has no time limit.
    """
    return 0 if total is None else total * share

  def time_for(wrap_up):
    """Checks whether at least `MIN_STEP_SEC` remains before `wrap_up`.

    Args:
      wrap_up: Remaining seconds threshold at which the next step wraps up.

    Returns:
      `True` if there is no deadline or at least `MIN_STEP_SEC` before
      `wrap_up`.
    """
    left = session.time_left()
    return left is None or left - wrap_up >= MIN_STEP_SEC

  task = session.instruction
  # Short tasks: the plan/work/verify ceremony would spend the whole budget
  # on slow calls and wrap-up framing (FINDINGS.md #1), so one engineer
  # plans inline and executes. The execution gate below still applies.
  if total is not None and total <= SHORT_TASK_SEC:
    await session.log(
        f"short task ({total:.0f} s): lean single-engineer path"
    )
    lean = conversation(
        WORKER,
        session,
        task + (
            "\n\nShort task: plan briefly in your head first (inventory,"
            " deliverables, hard gates), then EXECUTE with your tools"
            " immediately. Do not reply with a summary until every"
            " deliverable exists on disk and you have re-opened it to"
            " confirm its content."
        ),
    )
    summary = await agent(
        session, lean, TOOLS, until(LEAN_RESERVE_SHARE), final=True
    )
    if not getattr(session, "_tool_runs", 0) and time_for(WRAP_UP_SEC):
      await session.log("execution gate: no tool run yet; one forced round")
      lean.append({
          "role": "user",
          "content": (
              "You have not run a single tool yet, so nothing exists on"
              " disk. Execute the task now with your tools; reply only"
              " after the deliverables are written and re-opened."
          ),
      })
      summary = (
          await agent(
              session, lean, TOOLS, WRAP_UP_SEC, final=True
          )
          or summary
      )
    return summary or session.final_message
  # The planner's wrap-up threshold, floored so its usable time never drops
  # below MIN_PLAN_SEC on shorter tasks (FINDINGS.md #1).
  plan_until = until(1 - PLAN_SHARE)
  if total is not None:
    plan_until = max(0, min(plan_until, total - MIN_PLAN_SEC))
  plan_conv = conversation(PLANNER, session, task)
  plan = await agent(session, plan_conv, READ_ONLY, plan_until)
  # Deterministic plan gate (a Stop-hook equivalent): a plan missing a
  # required section goes back to the planner once, while time remains,
  # instead of letting the worker build on a hole.
  missing = missing_plan_sections(plan)
  if missing and time_for(plan_until):
    await session.log(f"plan gate: missing {missing}; re-planning once")
    plan_conv.append({
        "role": "user",
        "content": (
            "Your plan is missing these required sections: "
            + ", ".join(missing)
            + ". Reply with the complete revised plan, all sections."
        ),
    })
    plan = await agent(session, plan_conv, READ_ONLY, plan_until) or plan
  await session.log(f"plan: {plan[:1000]}")
  work = conversation(WORKER, session, f"{task}\n\n## Plan\n{plan}")
  # Just-in-time discipline skills: only the routed disciplines' checklists
  # enter the worker's (and later the verifier's) context.
  routed = skills_for(plan)
  if routed:
    work[0]["content"] += "\n\n" + "\n\n".join(routed)
  worker_runs_before = getattr(session, "_tool_runs", 0)
  summary = await agent(session, work, TOOLS, until(CHECK_SHARE), final=True)
  # Execution gate: a worker step that ran no tool produced prose, not
  # deliverables. Send it back once to execute before any review round.
  if (
      getattr(session, "_tool_runs", 0) == worker_runs_before
      and time_for(until(CHECK_SHARE))
  ):
    await session.log("execution gate: worker ran no tool; one forced round")
    work.append({
        "role": "user",
        "content": (
            "You have not run a single tool yet, so nothing exists on"
            " disk. Execute the plan now with your tools; reply only"
            " after the deliverables are written and re-opened."
        ),
    })
    summary = (
        await agent(session, work, TOOLS, until(CHECK_SHARE), final=True)
        or summary
    )
  for _ in range(MAX_FIX_ROUNDS):
    if not time_for(until(CHECK_SHARE / 2)):
      break
    review = (
        f"## Task\n{task}\n\n## Plan\n{plan}\n\n## The engineer's"
        f" summary\n{summary}"
    )
    verify_conv = conversation(VERIFIER, session, review)
    if routed:
      verify_conv[0]["content"] += "\n\n" + "\n\n".join(routed)
    verdict = await agent(
        session,
        verify_conv,
        READ_ONLY,
        until(CHECK_SHARE / 2),
    )
    await session.log(f"verifier: {verdict[:1000]}")
    # PASS alone in any letter case (Markdown emphasis and a full stop aside),
    # or an empty reply, names no gaps
    if verdict.strip("*_. \r\n\t").upper() in ("", "PASS") or not time_for(
        WRAP_UP_SEC
    ):
      break
    work.append({
        "role": "user",
        "content": (
            "A reviewer checked your files and found these"
            f" gaps:\n{verdict}\n\nFix them, then reply with your updated"
            " summary."
        ),
    })
    summary = (
        await agent(session, work, TOOLS, WRAP_UP_SEC, final=True) or summary
    )
  return summary or session.final_message


if __name__ == "__main__":
  taskbridge.run(solve)
