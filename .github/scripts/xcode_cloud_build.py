"""Build a commit with Xcode Cloud and wait until it reaches TestFlight.

A push to main already starts Xcode Cloud, so a run for the same commit is
reused instead of starting a second build. Exits 0 only when the run succeeded.
"""
import argparse
import datetime
import os
import sys
import time

import jwt
import requests

API = "https://api.appstoreconnect.apple.com"
POLL_SECONDS = 60


def call(method, path, body=None):
    """Call the API, retrying dropped connections and server errors on reads."""
    attempts = 5 if method == "GET" else 1
    for attempt in range(attempts):
        now = int(time.time())
        token = jwt.encode(
            {"iss": os.environ["ASC_ISSUER_ID"], "iat": now, "exp": now + 600, "aud": "appstoreconnect-v1"},
            os.environ["ASC_PRIVATE_KEY"].replace("\\n", "\n"),
            algorithm="ES256",
            headers={"kid": os.environ["ASC_KEY_ID"]},
        )
        last = attempt == attempts - 1
        try:
            response = requests.request(
                method, API + path, json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60
            )
        except requests.RequestException as error:
            if last:
                sys.exit(f"::error::App Store Connect could not be reached: {error}")
        else:
            if response.ok:
                return response.json()
            if last or response.status_code < 500 and response.status_code != 429:
                sys.exit(f"::error::App Store Connect answered HTTP {response.status_code}: "
                         + " ".join(response.text.split()))
        time.sleep(10 * (attempt + 1))


def find_workflow(bundle_id, branch):
    apps = call("GET", f"/v1/apps?filter[bundleId]={bundle_id}")["data"]
    apps = [a for a in apps if a["attributes"]["bundleId"] == bundle_id]
    if not apps:
        sys.exit(f"::error::No app with bundle ID {bundle_id} in App Store Connect.")
    product = call("GET", f"/v1/apps/{apps[0]['id']}/ciProduct")["data"]
    if not product:
        sys.exit("::error::Xcode Cloud is not set up for this app.")
    for workflow in call("GET", f"/v1/ciProducts/{product['id']}/workflows")["data"]:
        condition = workflow["attributes"].get("branchStartCondition") or {}
        patterns = (condition.get("source") or {}).get("patterns") or []
        if any(p["pattern"] == branch and not p["isPrefix"] for p in patterns):
            if not workflow["attributes"]["isEnabled"]:
                sys.exit(f"::error::Xcode Cloud workflow \"{workflow['attributes']['name']}\" is deactivated. "
                         "Reactivate it in App Store Connect.")
            return workflow["id"]
    sys.exit(f"::error::No Xcode Cloud workflow builds the branch {branch}.")


def find_run(workflow_id, sha, since):
    """The newest run for this commit that is unfinished or was created since `since`."""
    for run in call("GET", f"/v1/ciWorkflows/{workflow_id}/buildRuns?sort=-number&limit=10")["data"]:
        info = run["attributes"]
        created = datetime.datetime.fromisoformat(info["createdDate"].replace("Z", "+00:00"))
        if (info.get("sourceCommit") or {}).get("commitSha") == sha and (
            info["executionProgress"] != "COMPLETE" or created >= since
        ):
            return run
    return None


def start_run(workflow_id, branch):
    repository = call("GET", f"/v1/ciWorkflows/{workflow_id}/repository")["data"]["id"]
    path = f"/v1/scmRepositories/{repository}/gitReferences?limit=200"
    while path:
        page = call("GET", path)
        for ref in page["data"]:
            if ref["attributes"]["canonicalName"] == f"refs/heads/{branch}" and not ref["attributes"]["isDeleted"]:
                return call("POST", "/v1/ciBuildRuns", {"data": {"type": "ciBuildRuns", "relationships": {
                    "workflow": {"data": {"type": "ciWorkflows", "id": workflow_id}},
                    "sourceBranchOrTag": {"data": {"type": "scmGitReferences", "id": ref["id"]}},
                }}})["data"]
        path = page["links"].get("next", "").removeprefix(API)
    sys.exit(f"::error::Xcode Cloud does not see the branch {branch}.")


def wait_for(run):
    number, previous = run["attributes"]["number"], None
    while True:
        info = call("GET", f"/v1/ciBuildRuns/{run['id']}")["data"]["attributes"]
        if info["executionProgress"] != previous:
            previous = info["executionProgress"]
            print(f"Xcode Cloud build {number}: {previous}", flush=True)
        if previous == "COMPLETE":
            break
        time.sleep(POLL_SECONDS)
    if info["completionStatus"] == "SUCCEEDED":
        print(f"::notice::Xcode Cloud build {number} succeeded and is in TestFlight.")
        return
    for action in call("GET", f"/v1/ciBuildRuns/{run['id']}/actions")["data"]:
        for issue in call("GET", f"/v1/ciBuildActions/{action['id']}/issues?limit=100")["data"]:
            if issue["attributes"]["issueType"] == "ERROR":
                print(f"::error::{' '.join(issue['attributes']['message'].split())}")
    sys.exit(f"::error::Xcode Cloud build {number} ended as {info['completionStatus']}.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bundle-id", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--pushed", action="store_true", help="the commit was just pushed: wait for the run it starts")
    parser.add_argument("--dry-run", action="store_true", help="report what would happen without starting a build")
    args = parser.parse_args()

    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=10)
    workflow_id = find_workflow(args.bundle_id, args.branch)
    run = find_run(workflow_id, args.sha, since)
    for _ in range(6 if args.pushed else 0):
        if run:
            break
        time.sleep(20)
        run = find_run(workflow_id, args.sha, since)

    if args.dry_run:
        print(f"Would follow build {run['attributes']['number']}." if run else "Would start a new build.")
        return
    if run:
        print(f"Following Xcode Cloud build {run['attributes']['number']}, already started for this commit.")
    else:
        run = start_run(workflow_id, args.branch)
        print(f"Started Xcode Cloud build {run['attributes']['number']}.")
    wait_for(run)


if __name__ == "__main__":
    main()
