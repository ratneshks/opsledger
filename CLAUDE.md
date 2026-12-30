# OpsLedger: rules for Claude Code

OpsLedger is a multi-turn support agent. It answers from policy documents, issues
refunds against a SQLite database, and never refunds the same order twice.
Full spec: PLAN.md. If anything there is unclear or conflicts, stop and ask me.

## Write beginner-friendly code

I am a student. I must explain every file in an interview and change the code live.
Easy to explain beats short or clever.

- Start each file with a short docstring: what it does, and which file calls it.
- One file, one job. One function, one job, usually under 30 lines.
- Use full, plain names: `restocking_fee_paise`, not `rf` or `calc`.
- Give each function a one-line docstring in plain English.
- Comment why a line is there, not what it does. Do not comment every line.
- Use simple if/else steps with early returns. No nested one-liners.
- Use plain functions and small Pydantic models. No inheritance, metaclasses,
  custom decorators, event systems or design patterns.
- Use normal `def` functions, not `async`.
- Use the built-in `sqlite3` module with readable SQL. No ORM.
- Name every fixed number once, such as `RESTOCKING_FEE_AFTER_DAYS = 14`.
- Page code is plain JavaScript with small named functions. No framework.
- Use as few packages as possible, and tell me why each one is needed.
- Simple code must still follow every safety rule below. Never drop one to save lines.

## How we work

- Build one stage at a time. Show a plan and the files you will touch first.
- After I approve: build, run the tests, show the output, commit, explain, stop.
- Do not add features, files or packages that PLAN.md does not mention. Ask first.
- Make one commit per bug fix.

## Explain each stage to me

At the end of each stage, add to `EXPLAIN.md` (kept out of git):
- What each new file does, in two or three plain sentences.
- One request followed step by step through the functions it touches.
- What would break if the trickiest part were removed.
- Five questions an interviewer could ask, with short answers.
- One small change I can make by myself to practise.

## Never do these

- Never write or edit the post-mortem in README.md. I write that section myself.
- Never read, print or commit `.env` or any API key.
- Never edit an eval case or a test to make it pass. If one looks wrong, tell me.
- Never special-case test order IDs in `app/`, except the seed data in `db.py`
  and the two chaos orders in `payments.py`.
- Never say something works unless you ran it. Show the command and its output.

## Safety rules

- Dates, tiers, fees and refund amounts are computed only in `app/eligibility.py`.
  It has no model calls and never reads free-text fields.
- Money is whole paise in integers. No floats.
- "Today" is always DEMO_DATE (2026-12-31), read from one place.
- Exactly 3 tools: `lookup_order`, `check_eligibility`, `execute_refund`.
- No tool accepts an amount, tier, date or defect status from the model.
- `execute_refund` only creates a pending action. Only the Confirm endpoint moves money.
- Save the refund row as PROCESSING and commit before calling the payment service.
- One live refund per order, enforced by the database, plus a unique idempotency key.
- After a timeout: check status, retry with the same key, then void the key
  before undoing anything. If the outcome is unknown, keep the order locked.
- Every failure ends with a message to the user and an escalation number.
- Show model replies and record text as plain text, never as HTML.

## Evals

- Save and commit the first full run, then stop. Fix nothing until I say so.
- Ask before every full run, because it uses limited or paid quota.

## BUILD_LOG.md (kept out of git)

After each stage, add plain facts: commands, test counts, eval scores, failures with
expected and actual results, and commit hashes. No README text, no post-mortem text.
