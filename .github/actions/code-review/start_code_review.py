"""Start the Mistral code-review workflow for the GitHub event this Action run received.

Reads the run's event payload, skips events that need no review, and asks the Mistral
Workflows API to execute the ``code-review`` workflow on the managed deployment. The
workflow fetches the diff, runs the three reviewers, and posts the report itself.
"""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REVIEW_COMMAND = "/review"
REPORT_MARKER = "## \U0001f916 Code review"


def should_review(event_name: str, body: dict) -> bool:
    """Whether this event should start a review."""
    if event_name == "pull_request":
        return True
    if event_name == "issue_comment" and body.get("action") == "created":
        comment = (body.get("comment", {}).get("body") or "").lstrip()
        if comment.startswith(REPORT_MARKER):
            return False
        if not comment.startswith(REVIEW_COMMAND):
            return False
        return bool(body.get("issue", {}).get("pull_request"))
    return False


def main() -> None:
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    body = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    if not should_review(event_name, body):
        print("No review requested for this event.")
        return
    payload = {
        "method": "POST",
        "path": "/",
        "headers": {"x-github-event": event_name},
        "body": body,
    }
    workflow = os.environ.get("CODE_REVIEW_WORKFLOW", "code-review")
    deployment = os.environ.get("CODE_REVIEW_DEPLOYMENT", "code-review-agent")
    url = (
        "https://api.mistral.ai/v1/workflows/"
        + urllib.parse.quote(workflow, safe="")
        + "/execute"
    )
    request = urllib.request.Request(
        url,
        data=json.dumps({"input": payload, "deployment_name": deployment}).encode(
            "utf-8"
        ),
        headers={
            "Authorization": f"Bearer {os.environ['MISTRAL_API_KEY']}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            execution = json.load(response)
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"Mistral API returned {error.code}: {detail}") from error
    print(f"Review started: {execution.get('execution_id')}")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:  # noqa: BLE001 - the job summary is the error report
        print(f"Failed to start the review: {error}", file=sys.stderr)
        sys.exit(1)
