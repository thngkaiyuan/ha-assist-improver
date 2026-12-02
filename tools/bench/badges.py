"""The README's badges: shields.io endpoint files on the repository's badges branch, read by shields' endpoint badge.

  python3 tools/bench/badges.py verdict DIR  tests.yml's verdict job: NEEDS=its toJSON(needs), RUN=the run's ID
  python3 tools/bench/badges.py publish DIR  tests.yml's badges job: the verdict's files to the badges branch (gh,
                                             GH_TOKEN allowed to write contents, GH_REPO)

A run writes the files of what it tested: a channel whose job skipped didn't run, and keeps its file. Each file names
its run, so a run that finishes late never covers a newer one's. The badges branch is made once, by hand.
"""

import base64
import json
import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path

BRANCH = "badges"
TRIES = 5  # Writes to one branch at once can clash, and GitHub can fail to answer: each file is read and written
# again, up to this many times.


def endpoint(label, message, color, run):
    return {"schemaVersion": 1, "label": label, "message": message, "color": color, "run": run}


def said(result):
    return ("passing", "brightgreen") if result == "success" else ("failing", "red")


def month(version):  # 2026.12.0.dev202611070215: 2026.12
    return ".".join(version.split(".")[:2])


def coverage_color(percent):  # Shields' endpoint badge is grey unless told.
    return "brightgreen" if percent >= 80 else "yellow" if percent >= 60 else "red"


def verdict(needs, run):
    """The endpoint files for a test run's results ({job: {"result", "outputs"}}, as toJSON(needs) gives them):
    {file name: its JSON}. Stable is the Stable check's verdict over every supported release, named by their months;
    dev names the release its build leads to (its run names the build)."""
    files = {}
    tested = needs["versions"]["outputs"]
    if needs["gate"]["result"] != "skipped":
        state, color = said(needs["gate"]["result"])
        try:
            months = [month(version) for version in json.loads(tested["stable"])]
            span = months[0] if months[0] == months[-1] else f"{months[0]} – {months[-1]}"
        except (KeyError, ValueError, IndexError):  # No list: the versions job failed, and so did the check.
            span = ""
        files["stable.json"] = endpoint("Home Assistant", f"{span} {state}".strip(), color, run)
    for channel in ("beta", "dev"):
        if needs[channel]["result"] != "skipped":
            state, color = said(needs[channel]["result"])
            version = month(tested[channel]) if channel == "dev" else tested[channel]
            files[f"{channel}.json"] = endpoint(f"Home Assistant {channel}", f"{version} {state}", color, run)
    if needs["coverage"]["result"] == "success":
        totals = json.loads(needs["coverage"]["outputs"]["totals"])
        percent = (totals["python"][0] + totals["js"][0]) * 100 // (totals["python"][1] + totals["js"][1])
        files["coverage.json"] = endpoint("coverage", f"{percent}%", coverage_color(percent), run)
    return files


def kept(stored, ours):
    """Whether the stored file stays: a newer run's, or ours already (a run tried again keeps its ID, and its new
    verdict replaces the old)."""
    return stored is not None and (stored.get("run", 0) > ours["run"] or stored == ours)


def api(method, path, body=None):
    """gh api: (200, its JSON answer) on success, else (its HTTP status, gh's words), the status None when gh gives
    none (GitHub's answer was empty or cut off)."""
    done = subprocess.run(["gh", "api", "-X", method, path, *(["--input", "-"] if body else [])],
                          input=json.dumps(body) if body else None, capture_output=True, text=True)
    if done.returncode == 0:
        return 200, json.loads(done.stdout or "null")
    status = re.search(r"\(HTTP (\d{3})\)", done.stderr)
    return int(status.group(1)) if status else None, done.stderr.strip()


def transient(status):
    """Whether a failure may not happen again: GitHub's answer was empty or cut off (no status), or a 5xx."""
    return status is None or status >= 500


def publish(name, ours):
    """Our file, unless the stored one is kept. A clash with another write (409, 422) or a transient failure is read
    again and tried again, up to TRIES times: reading again shows a write that did land as kept. Anything else fails
    at once, with gh's words."""
    path = f"repos/{{owner}}/{{repo}}/contents/{name}"
    for attempt in range(TRIES):
        status, answer = api("GET", f"{path}?ref={BRANCH}")
        doing, again = "reading", transient(status)
        if status in (200, 404):
            file = answer if status == 200 else None
            stored = json.loads(base64.b64decode(file["content"])) if file else None
            if kept(stored, ours):
                return print(f"{name}: kept (run {stored.get('run')})")
            content = base64.b64encode(json.dumps(ours).encode() + b"\n").decode()
            status, answer = api("PUT", path, {"message": f"{name} from run {ours['run']}", "content": content,
                                               "branch": BRANCH, **({"sha": file["sha"]} if file else {})})
            if status == 200:
                return print(f"{name}: {ours['message']}")
            doing, again = "writing", status in (409, 422) or transient(status)
        if not again or attempt == TRIES - 1:
            sys.exit(f"badges.py: {doing} {name} on {BRANCH}: {answer or f'HTTP {status}'}")
        time.sleep(2 ** attempt + random.random())  # Another write moved the branch, or GitHub failed: read it again.


def main():
    command, where = (sys.argv[1:] + ["", ""])[:2]
    if command == "verdict" and where:
        folder = Path(where)
        folder.mkdir(parents=True, exist_ok=True)
        for name, content in verdict(json.loads(os.environ["NEEDS"]), int(os.environ["RUN"])).items():
            (folder / name).write_text(json.dumps(content) + "\n")
            print(f"{name}: {content['message']}")
    elif command == "publish" and where:
        if api("GET", f"repos/{{owner}}/{{repo}}/branches/{BRANCH}")[0] == 404:
            sys.exit(f"badges.py: no {BRANCH} branch: make it once (tools/bench/README.md)")
        for file in sorted(Path(where).glob("*.json")):
            publish(file.name, json.loads(file.read_text()))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    sys.exit(main())
