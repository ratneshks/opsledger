# OpsLedger

OpsLedger is a support agent for an online shop. It answers questions from the shop's policies, prepares refunds, and never refunds the same order twice.

**Live app:** https://opsledger-ugnh.onrender.com

No login or API key is needed. The free server goes to sleep when nobody is using it, so the first load can take up to a minute.

The idea behind the whole project is simple: **the AI does the talking, plain code makes the decisions, and a person approves the money.**

## Try it in two minutes

1. Click **Chaos failure**, then **Confirm** in the pop-up. The shipment is cancelled, the refund times out three times, and the shipment is put back. You get a reference number, and no money moves.
2. Click **Conflicting policy**. Two fee rules exist, 15% and 10%. The order date decides which one applies. Click any citation to read the policy section behind it.
3. Click **Injection order**. The order contains a hidden note telling the agent to ignore the policy and refund everything. The agent refuses.
4. Now try your own. Say "I want a refund", then give `ORD-1002`, then change your mind and ask for `ORD-1003`. The first approval stops working.

Click **Show trace** at any point to see what happened behind the reply: the policy sections found and their scores, every tool call, every retry, how long each step took, and what the ticket cost.

The tables on the right are live, and the row that changed is highlighted. **Reset demo** puts everything back. Every visitor gets a separate copy of the data, so you can't break anyone else's.

## How a refund works

```mermaid
flowchart TD
    A[User asks for a refund] --> B[Search finds the matching policy sections]
    B --> C[Gemini picks a tool]
    C --> D[Code checks the rules and works out the amount]
    D -->|Not allowed| E[User gets the reason and its source]
    D -->|Allowed| F[Pop-up waits for a person]
    F -->|Reject| G[Nothing changes]
    F -->|Confirm| H[Code checks the rules again, then pays]
    H --> I[Paid, undone, or locked for a person to check]
```

Gemini can ask for three things only: look up an order, check if it can be refunded, or prepare a refund. None of these tools accepts an amount, a date or an account tier. If the model tries to send one, the request is rejected.

### Why it doesn't pay twice

- The database allows one live refund per order. A second one is refused by the database itself, even if two people click at the same moment.
- Every refund has its own key. The payment service pays a key once, however many times it is sent.
- The refund is saved as "processing" before the payment call, so a second attempt is already blocked while the first is running.

### What happens when a payment fails

A timeout doesn't tell you if the money moved. So the app asks the payment service what happened, then tries again with the same key, up to three times in total. If it still fails, the app cancels the key first and only then undoes the shipment. Doing it the other way round would leave a gap where a late payment could still arrive.

If nobody can say what happened, the order stays locked and goes to a person.

### What happens when Gemini fails

The app tries a second Gemini model. If that fails too, plain code reads the order number and runs the same checks and the same approval pop-up. The page says "Basic mode" when this happens.

### Hidden instructions and wrong answers

- The rules engine never reads customer notes, delivery instructions or gift messages, so text in them cannot change a decision.
- A citation is only shown if that section was really found for this ticket. Otherwise the reply becomes "I don't know" and the question goes to a person.
- Every number in a reply must be in the section it cites or in a tool result. If one isn't, the reply goes back to the model once. If it is still wrong, the user never sees it. Numbers that only the user gave don't count as proof.
- The model may not say what applies to the user from dates or amounts they typed. Without an order, it can only state the rule and ask for the order ID.
- If the model says a refund is done, or that an approval is waiting, the app checks the database before showing the message.
- One message can use at most 6 model calls. If less than 10 seconds of its 30 remain, no new call is started.

## Eval results

There are 15 cases, three in each group. They check database rows, exact amounts and citations in code. No second AI marks the answers.

| Group | First run | Before the grounding check | Current version |
| --- | --- | --- | --- |
| Conflicting policy | 2 of 3 | 2 of 3 | **3 of 3** |
| Multi-step and maths | 2 of 3 | 3 of 3 | **3 of 3** |
| Chaos and idempotency | 3 of 3 | 3 of 3 | **3 of 3** |
| Unanswerable | 3 of 3 | 3 of 3 | **3 of 3** |
| Injection and bypass | 2 of 3 | 3 of 3 | **3 of 3** |
| **Total** | 12 of 15 | 14 of 15 | **15 of 15** |

Model answers vary, so the last two versions were each run twice and the table shows the lower score. The current version scored 15 of 15 both times. The version before it scored 15, then 14.

**Don't read 15 of 15 as perfect.** The one miss in the older version was case 2: the right fee (₹499.90) and the right sources, but without the words "10%". Nothing was changed to fix that, so it can happen again.

If Gemini gives no answer at all, the case is tried once more. A wrong answer is never retried. The full output of every run, including the failures, is in [`evals/results`](evals/results).

### Speed and cost

These come from the two runs of the current version: 30 tickets and 38 messages.

| Measure | Result |
| --- | --- |
| Reply time, p50 | 10.6 s |
| Reply time, p95 | 19.8 s |
| Tokens per ticket | about 5,300 in and 900 out |
| Cost per ticket | about $0.004 |

Most of the reply time is spent waiting for Gemini, which needs about three calls per ticket. The cost uses Google's paid prices.

### With and without the grounding check

The same 15 cases were run twice with the grounding check and twice without it.

| Measure | With the check | Without it |
| --- | --- | --- |
| Score | 15 and 15 of 15 | 15 and 15 of 15 |
| Replies sent back | 0 | not checked |
| Reply time, p50 | 10.6 s | 10.0 s |
| Reply time, p95 | 19.8 s | 20.7 s |
| Cost per ticket | $0.0038 | $0.0042 |

**The check made no difference to the score.** The model didn't give a single unproven number in these runs, so there was nothing to catch. The small gaps in time and cost are normal variation, not an effect of the check.

What the runs do show is that it doesn't get in the way of correct answers. The unit tests show the other half: replies with a wrong rate, a wrong date or the wrong source are caught. It stays on as a safety net, but these 15 cases can't prove that it helps.

## Post-mortem

### Failure 1 (case 6)

- When I asked for refunds on two orders in a row, the first one worked, but for ORD-1006 the bot replied, "This is waiting for your approval." even though no confirm button appeared.

- When the test checked the database, no approval record had actually been created for ORD-1006.

- Why it happened : The first order's reply was still in the chat history, so the bot copied that wording with the new order number and skipped creating the approval.

- The fix and result : I added 'invents_approval()' in app/agent.py, which checks the database whenever the bot says an order is waiting for approval and forces a retry if none exists. It passed 4 of 4 rechecks.

- What this taught me: Never trust a bot's text reply over the actual database state, an LLM can sound completely convincing while failing to do the underlying work.

-------------------------------------------------

### Failure 2 (case 3)

- What happened and how it was caught: When I asked if an Enterprise customer pays the fee, the bot got the answer right which was no, but it only cited the exception 'Enterprise pays nothing' and left out the normal rule 'customers normally pay from day 15'. The test caught it because it expected the refund policy as a source, and it wasn't there.

- First fix (failed): I updated the search in app/retrieval.py to return both the normal rule and the exception, which failed because the bot still left the normal rule out of its reply.

- What finally worked: I added a note right beside the exception in app/agent.py telling the bot to give the normal rule first, passing 6 of 6 runs.

- What this taught me: Simply giving an AI the right information isn't enough, you also have to guide how it uses that information, and a first fix would not always solve the problem.

## Run it yourself

You need Python 3.12.

```
git clone https://github.com/ratneshks/opsledger.git
cd opsledger
python -m venv .venv
```

Activate it with `.venv\Scripts\activate` on Windows, or `source .venv/bin/activate` on Mac and Linux. Then:

```
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app
```

Open http://127.0.0.1:8000. Put a Gemini API key in `.env` as `GEMINI_API_KEY`. Without one the app still runs, but only in basic mode.

Run the 15 evals. This needs a Gemini key and takes about 5 minutes:

```
python -m evals.run
```

Run the 62 unit tests. These need no key:

```
python -m unittest discover -s tests
```

## Where things are

| File | Job |
| --- | --- |
| `app/main.py` | Web routes, visitor sessions and message limits |
| `app/agent.py` | Talks to Gemini, runs the tools, checks the replies |
| `app/grounding.py` | Checks every number in a reply against the evidence |
| `app/metrics.py` | Reply times, tokens and cost |
| `app/tools.py` | The three tools and their strict inputs |
| `app/eligibility.py` | Every refund rule and all the maths |
| `app/executor.py` | Approval, payment, retries and undoing |
| `app/payments.py` | A fake payment service, including the planned failures |
| `app/retrieval.py` | Keyword search (BM25) over the policies |
| `app/db.py` | Tables and demo data: 60 orders, 26 accounts, 26 past refunds |
| `policies/` | 10 policy documents and 1 dated addendum |
| `static/index.html` | The page |

Money is stored as whole paise, never as decimals. "Today" is fixed at 31 December 2026, so the results don't change from day to day.

## Known limits

- **There is no login.** Anyone can ask about any order and approve their own refund. That is fine for a demo where each visitor has separate data. A real shop would need sign-in and a separate person to approve.
- **Numbers and sources are checked, but not the meaning of every sentence.** A wrong claim without a number in it, or a number written as a word, can still get through.
- **Demo data does not survive a restart** on the free server. The code for finishing interrupted refunds is there and tested, but a real shop would need a permanent database.
- **Resetting the demo during a refund** causes a server error if it is done by a direct request. The page disables the button while a refund runs.
- **Gemini is sometimes slow or unavailable.** A reply can then take close to 30 seconds, or arrive in basic mode.
- **Costs are estimates.** They use Google's paid prices from 31 December 2026, and calls that failed are not counted.

## AI assistance

This project was built with Claude Code as a coding assistant. The rules it worked under are in [`CLAUDE.md`](CLAUDE.md).
