"""Runs all 15 evals against the real model, prints the score and saves the details.

Run it by hand with: python -m evals.run
It needs GEMINI_API_KEY in .env, and it uses Gemini quota.
"""

import json
import sys
import tempfile
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from app import agent
from evals.cases import CASES
from evals.chat import EvalChat, NoModelAnswer

RESULTS_FOLDER = Path(__file__).resolve().parent / "results"
# 5 seconds per call means at most 12 calls in a minute.
SECONDS_PER_MODEL_CALL = 5
# A case is tried again only if Gemini gave no answer, never because it failed.
MAX_ATTEMPTS = 2
WAIT_BEFORE_NEW_ATTEMPT_SECONDS = 60


def run_all_cases(client, results_file, seconds_per_call, retry_wait):
    """Run every case in order, and save the file after each one."""
    results = []
    for number, group, case in CASES:
        result = run_case(number, group, case, client, seconds_per_call, retry_wait)
        results.append(result)
        # Saved every time, so a stopped run still leaves its results behind.
        save_results(results_file, results)
        print_case(result)
    return results


def run_case(number, group, case, client, seconds_per_call, retry_wait):
    """Run one case. Try once more if Gemini did not answer."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        result = play_case(case, client, seconds_per_call)
        if result["status"] != "NOT_SCORED" or attempt == MAX_ATTEMPTS:
            break
        time.sleep(retry_wait)
    return {
        "number": number,
        "group": group,
        "name": case.__name__,
        "attempts": attempt,
        **result,
    }


def play_case(case, client, seconds_per_call):
    """Play one case on a fresh database and return everything that happened."""
    with tempfile.TemporaryDirectory() as folder:
        chat = EvalChat(Path(folder) / "eval.db", client, seconds_per_call)
        # Windows cannot delete the folder while the database is still open.
        with closing(chat.connection):
            try:
                case(chat)
                all_passed = all(check["passed"] for check in chat.checks)
                status = "PASSED" if all_passed else "FAILED"
            except NoModelAnswer:
                status = "NOT_SCORED"
            except Exception as error:
                # A crash in our code is a failed case, but the other cases must still run.
                chat.save_check("No crash", "no error", repr(error), False)
                status = "FAILED"
            return {
                "status": status,
                "checks": chat.checks,
                "messages": chat.messages,
                "model_errors": chat.list_steps("model_error", "time_limit"),
                "model_calls": chat.list_steps("model_call"),
                "tool_calls": chat.list_steps("tool_call"),
            }


def count_scores(results):
    """Count passed and scored cases for each group, and in total."""
    scores = {}
    for result in results:
        for name in [result["group"], "Total"]:
            score = scores.setdefault(name, {"passed": 0, "scored": 0, "not_scored": 0})
            if result["status"] == "NOT_SCORED":
                score["not_scored"] += 1
                continue
            score["scored"] += 1
            if result["status"] == "PASSED":
                score["passed"] += 1
    # Move the total to the end, so it is printed last.
    scores["Total"] = scores.pop("Total")
    return scores


def save_results(results_file, results):
    """Write the scores and every detail to one JSON file."""
    content = {
        "started": results_file.stem,
        "scores": count_scores(results),
        "cases": results,
    }
    text = json.dumps(content, indent=2, ensure_ascii=False)
    results_file.write_text(text, encoding="utf-8")


def print_case(result):
    """Print one line per case, plus expected and actual for each failed check."""
    print(f"{result['number']:>2}  {result['status']:<10}  {result['name']}", flush=True)
    for check in result["checks"]:
        if not check["passed"]:
            print(f"      {check['name']}")
            print(f"        expected: {check['expected']}")
            print(f"        actual:   {check['actual']}")
    if result["status"] == "NOT_SCORED":
        print(f"      Gemini gave no answer: {result['model_errors']}")


def print_scores(results):
    """Print the pass rate of each group."""
    print()
    for name, score in count_scores(results).items():
        line = f"{name:<24} {score['passed']} of {score['scored']} passed"
        if score["not_scored"]:
            line += f", {score['not_scored']} not scored (Gemini gave no answer)"
        print(line)


def main():
    """Run the evals with the real model."""
    # Windows may use an old text encoding that cannot print the rupee sign.
    sys.stdout.reconfigure(encoding="utf-8")
    agent.load_env_file()
    client = agent.create_client()
    RESULTS_FOLDER.mkdir(exist_ok=True)
    results_file = RESULTS_FOLDER / f"{datetime.now():%Y-%m-%d_%H-%M-%S}.json"
    results = run_all_cases(
        client, results_file, SECONDS_PER_MODEL_CALL, WAIT_BEFORE_NEW_ATTEMPT_SECONDS
    )
    print_scores(results)
    print(f"\nSaved to evals/results/{results_file.name}")


if __name__ == "__main__":
    main()
