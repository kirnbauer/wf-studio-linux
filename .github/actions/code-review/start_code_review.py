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

# Keep in step with the workflow (apps/worker/src/worker/workflows/code_review.py): this script is
# copied into each reviewed repository, so it cannot import from there.
REVIEW_COMMAND = "/review"
REVIEW_COMMAND_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def is_review_command(comment: str) -> bool:
    """Whether a comment asks for a review: its first word is exactly ``/review``."""
    words = comment.split(maxsplit=1)
    return bool(words) and words[0] == REVIEW_COMMAND


def should_review(event_name: str, body: dict) -> bool:
    """Whether this event should start a review."""
    if event_name == "pull_request":
        return True
    if event_name == "issue_comment" and body.get("action") == "created":
        comment = body.get("comment", {})
        if not is_review_command(comment.get("body") or ""):
            return False
        if comment.get("author_association") not in REVIEW_COMMAND_ASSOCIATIONS:
            print("Only owners, members and collaborators can ask for a review.")
            return False
        return bool(body.get("issue", {}).get("pull_request"))
    return False


def main() -> None:
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    body = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    if not should_review(event_name, body):
        print("No review requested for this event.")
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
            "Authorization": f"Bearer {api_key}",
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
