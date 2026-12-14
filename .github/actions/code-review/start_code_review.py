"""Start the Mistral code-review workflow for the GitHub event this Action run received.

Reads the run's event payload, skips events that need no work, and asks the Mistral Workflows
API to execute the ``code-review`` workflow on the managed deployment. The workflow reviews the
pull request (or answers an ``/ask`` question) and posts the result itself.

A review runs under one execution ID per pull request: a new push or ``/review`` first cancels
the review still running for an older head, so only the newest head gets reviewed.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# Keep in step with the workflow (apps/worker/src/worker/workflows/code_review.py): this script is
# copied into each reviewed repository, so it cannot import from there.
REVIEW_COMMAND = "/review"
ASK_COMMAND = "/ask"
COMMAND_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
COMMENT_MARKER = "<!-- mistral-code-review -->"
PULL_REQUEST_ACTIONS = frozenset(
    {"opened", "reopened", "synchronize", "ready_for_review"}
)

API = "https://api.mistral.ai/v1/workflows"
START_RETRIES = 6
START_RETRY_SECONDS = 5


def command_args(comment: str, command: str) -> str | None:
    """The text after ``command`` when the comment's first word is exactly it, else None."""
    words = comment.strip().split(maxsplit=1)
    if not words or words[0] != command:
        return None
    return words[1] if len(words) > 1 else ""


def is_review_command(comment: str) -> bool:
    return command_args(comment, REVIEW_COMMAND) is not None


def requested_work(event_name: str, body: dict) -> str | None:
    """What this event asks for: "review", "ask", or None."""
    if event_name == "pull_request":
        return (
            "review" if body.get("action", "opened") in PULL_REQUEST_ACTIONS else None
        )
    if body.get("action") != "created":
        return None
    comment = body.get("comment") or {}
    text = comment.get("body") or ""
    if COMMENT_MARKER in text:
        return None
    if event_name == "issue_comment":
        if not (body.get("issue") or {}).get("pull_request"):
            return None
        if is_review_command(text):
            work = "review"
        elif command_args(text, ASK_COMMAND):
            work = "ask"
        else:
            return None
    elif event_name == "pull_request_review_comment":
        if not command_args(text, ASK_COMMAND):
            return None
        work = "ask"
    else:
        return None
    if comment.get("author_association") not in COMMAND_ASSOCIATIONS:
        print("Only owners, members and collaborators can use the review commands.")
        return None
    return work


def should_review(event_name: str, body: dict) -> bool:
    """Whether this event should start the workflow (a review or an answer)."""
    return requested_work(event_name, body) is not None


def pull_request_number(body: dict) -> int | None:
    number = (body.get("pull_request") or {}).get("number") or body.get("number")
    if number is None:
        number = (body.get("issue") or {}).get("number")
    return number if isinstance(number, int) else None


def execution_id(body: dict) -> str | None:
    """One execution ID per pull request, so a newer review can cancel an older one."""
    repo = (body.get("repository") or {}).get("full_name") or ""
    number = pull_request_number(body)
    if not repo or number is None:
        return None
    return "code-review-" + re.sub(r"[^A-Za-z0-9_.-]", "-", repo) + f"-{number}"


def call(api_key: str, method: str, url: str, payload: dict | None = None) -> dict:
    request = urllib.request.Request(
        url,
        data=None if payload is None else json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method=method,
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        raw = response.read()
    return json.loads(raw) if raw else {}


def cancel_running(api_key: str, run_id: str) -> None:
    """Cancel the review still running under ``run_id``, if any. Best effort."""
    url = f"{API}/executions/{urllib.parse.quote(run_id, safe='')}/cancel"
    try:
        call(api_key, "POST", url)
        print(f"Cancelled the previous review {run_id}.")
    except urllib.error.HTTPError as error:
        if error.code not in (404, 409, 400):
            print(f"Could not cancel the previous review: HTTP {error.code}")
    except urllib.error.URLError as error:
        print(f"Could not cancel the previous review: {error.reason}")


def start(api_key: str, workflow: str, request: dict, run_id: str | None) -> dict:
    """Execute the workflow, under ``run_id`` when given.

    While a cancelled run with the same ID is still winding down, the API refuses the ID: retry
    for a while, then start under a fresh ID rather than not at all.
    """
    url = f"{API}/{urllib.parse.quote(workflow, safe='')}/execute"
    if run_id:
        for attempt in range(START_RETRIES):
            try:
                return call(api_key, "POST", url, request | {"execution_id": run_id})
            except urllib.error.HTTPError as error:
                if error.code not in (400, 409, 422):
                    raise
                detail = error.read().decode("utf-8", "replace")[:200]
                print(
                    f"Execution ID {run_id} not available yet ({error.code}: {detail})"
                )
                if attempt < START_RETRIES - 1:
                    time.sleep(START_RETRY_SECONDS)
        print("Starting under a fresh execution ID.")
    return call(api_key, "POST", url, request)


def main() -> None:
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    body = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    work = requested_work(event_name, body)
    if work is None:
        print("Nothing requested by this event.")
        return
    api_key = os.environ.get("MISTRAL_API_KEY", "").strip()
    if not api_key:
        # GitHub withholds secrets from pull requests opened from forks and by Dependabot. Failing
        # would mark every such PR red for something its author cannot fix.
        print(
            "::warning::MISTRAL_API_KEY is not available to this run (a fork or Dependabot pull "
            "request, or the secret is not set), so no review was started."
        )
        return
    payload = {
        "method": "POST",
        "path": "/",
        "headers": {"x-github-event": event_name},
        "body": body,
    }
    workflow = os.environ.get("CODE_REVIEW_WORKFLOW", "code-review")
    deployment = os.environ.get("CODE_REVIEW_DEPLOYMENT", "code-review-agent")
    run_id = execution_id(body) if work == "review" else None
    if run_id:
        cancel_running(api_key, run_id)
    try:
        execution = start(
            api_key, workflow, {"input": payload, "deployment_name": deployment}, run_id
        )
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"Mistral API returned {error.code}: {detail}") from error
    print(f"Started ({work}): {execution.get('execution_id')}")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:  # noqa: BLE001 - the job summary is the error report
        print(f"Failed to start the review: {error}", file=sys.stderr)
        sys.exit(1)
