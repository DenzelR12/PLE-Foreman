# Foreman lessons — compounding file

Standing rules distilled from real failures. This file is loaded into every
role's system prompt at startup. After every dev-set run, add one line per
new failure mode observed (date, task type, what went wrong, the rule).
Never delete a rule without noting why it stopped applying.

## From the PLE benchmark's published failure modes

- Misreading a drawing callout fails the whole task: transcribe callouts,
  notes, and schedules verbatim into the plan before calculating anything.
- Picking the wrong code clause fails the whole task: name the clause and
  quote the file evidence for it; if two clauses could apply, state why the
  chosen one governs.
- Unit errors are the cheapest way to lose a task: every number carries
  units, every conversion happens in code, never in prose.
- Stopping early loses more than being slow: if a deliverable section is
  unaddressed, the task is not done, however good the finished parts are.
- A hard gate (limit, constraint, pass/fail criterion) checked last is
  checked too late: verify gates right after the first calculation pass,
  while there is still time to change the design.
- Never present an invented input as a found one: if the files do not
  contain a needed value, say so in the deliverable and state the
  assumption used instead.
