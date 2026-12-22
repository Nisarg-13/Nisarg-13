"""Update the coding stats in the profile README.

The total coding time comes from WakaTime (all time, up to today) and needs
WAKATIME_TOKEN: your personal OAuth token from https://wakatime.com/oauth.
A WakaTime API key does not work, because API keys can only send activity.

The day-time and weekday charts count your commits on each branch of each
repository, then add all branches together. A commit that is on several branches
is counted once for each of them, so the counts are higher than the number of
separate commits. Only the commit history is downloaded (no files). Needs `git`
and the `gh` CLI, authenticated through GH_TOKEN or `gh auth login`.

Workflow logs in this repository are public, so this script never prints
repository names or API response bodies.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

TIME_ZONE = "Europe/Berlin"

WAKATIME_URL = "https://wakatime.com/api/v1/users/current/all_time_since_today"

REPO_FIELDS = "nodes { id nameWithOwner isFork } pageInfo { endCursor hasNextPage }"

OWNED_QUERY = """
query($cursor: String) {
  viewer {
    repositories(first: 100, after: $cursor, isFork: false, affiliations: [OWNER, COLLABORATOR]) {
      %s
    }
  }
}
""" % REPO_FIELDS

CONTRIBUTED_QUERY = """
query($cursor: String) {
  viewer {
    repositoriesContributedTo(first: 100, after: $cursor, includeUserRepositories: true) {
      %s
    }
  }
}
""" % REPO_FIELDS

DAY_TIMES = [("🌞", "Morning"), ("🌆", "Daytime"), ("🌃", "Evening"), ("🌙", "Night")]
WEEK_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def fetch_coding_time(token, opener=urllib.request.urlopen, sleep=time.sleep, attempts=5):
    """Return your all-time coding time from WakaTime as text, such as "1,234 hrs 5 mins"."""
    # The token goes in a header, never in the URL, so it cannot end up in a log.
    request = urllib.request.Request(WAKATIME_URL, headers={"Authorization": f"Bearer {token}"})
    reason = "no response"
    for attempt in range(1, attempts + 1):
        try:
            with opener(request, timeout=60) as response:
                data = json.load(response)["data"]
            # While WakaTime recalculates, it answers with an old or partial total.
            if data.get("is_up_to_date") and data.get("text"):
                return data["text"]
            reason = "the total is still being calculated"
        except urllib.error.HTTPError as error:
            reason = f"HTTP {error.code}"
            if error.code in (401, 403):  # a rejected token will not recover
                break
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            reason = type(error).__name__
        if attempt < attempts:
            sleep(10 * attempt)
    # Only the reason is reported: the response body is never printed.
    raise RuntimeError(f"WakaTime query failed ({reason})")


def gh_query(query, variables, runner=subprocess.run, sleep=time.sleep, attempts=3):
    """Run one GraphQL query. Any error fails the run, so partial counts are never published."""
    body = json.dumps({"query": query, "variables": variables})
    for attempt in range(1, attempts + 1):
        result = runner(["gh", "api", "graphql", "--input", "-"], input=body, capture_output=True, text=True)
        try:
            response = json.loads(result.stdout)
        except ValueError:
            response = {}
        if result.returncode == 0 and response.get("data") and not response.get("errors"):
            return response["data"]
        if attempt < attempts:
            sleep(5 * attempt)
    # Only error types are reported: error messages can name private repositories.
    types = sorted({str(error.get("type", "UNKNOWN")) for error in response.get("errors", [])})
    raise RuntimeError(
        f"GitHub query failed after {attempts} attempts "
        f"(gh exit code {result.returncode}, error types: {', '.join(types) or 'none reported'})"
    )


def list_repositories(query_fn):
    """Owned, collaborator and contributed-to repositories, without forks or duplicates."""
    repos = {}
    for query, field in ((OWNED_QUERY, "repositories"), (CONTRIBUTED_QUERY, "repositoriesContributedTo")):
        cursor = None
        while True:
            page = query_fn(query, {"cursor": cursor})["viewer"][field]
            for repo in page["nodes"]:
                if not repo["isFork"]:
                    repos[repo["id"]] = repo["nameWithOwner"]
            if not page["pageInfo"]["hasNextPage"]:
                break
            cursor = page["pageInfo"]["endCursor"]
    return list(repos.items())


def clone_history(name, path, runner=subprocess.run, sleep=time.sleep, attempts=3):
    """Clone every branch's commits, without any files."""
    for attempt in range(1, attempts + 1):
        # Run outside the checkout so that its stored credentials are never used here.
        result = runner(
            # A full HTTPS URL makes gh sign in with GH_TOKEN on any machine, whatever its git protocol setting.
            ["gh", "repo", "clone", f"https://github.com/{name}.git", str(path), "--", "--bare", "--filter=tree:0", "--quiet"],
            cwd=str(Path(path).parent),
            capture_output=True,
        )
        if result.returncode == 0:
            return
        if attempt < attempts:
            sleep(5 * attempt)
    # git's own message names the repository, so it is not shown.
    raise RuntimeError(f"Cloning a repository failed after {attempts} attempts (exit code {result.returncode})")


def run_git(path, *args, runner=subprocess.run):
    result = runner(["git", "--git-dir", str(path), *args], capture_output=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise RuntimeError(f"Reading a repository's history failed (exit code {result.returncode})")
    return [line for line in result.stdout.split("\n") if line]


def read_history(path):
    """Return ([(oid, author email, commit date, parent oids)], [tip oid of every branch])."""
    # --no-mailmap: otherwise git tries to download the .mailmap file, which this clone does not have.
    lines = run_git(path, "log", "--branches", "--no-mailmap", "--format=%H%x09%ae%x09%cI%x09%P")
    commits = []
    for line in lines:
        oid, email, date, parents = line.split("\t")
        commits.append((oid, email, date, tuple(parents.split())))
    tips = run_git(path, "for-each-ref", "--format=%(objectname)", "refs/heads")
    return commits, tips


def count_branches_per_commit(commits, tips, wanted):
    """For each wanted commit, return how many branches contain it."""
    parents = {oid: commit_parents for oid, _, _, commit_parents in commits}
    counts = Counter()
    for tip, branches in Counter(tips).items():  # branches with the same tip share one walk
        seen = set()
        stack = [tip]
        while stack:
            oid = stack.pop()
            if oid not in seen and oid in parents:
                seen.add(oid)
                stack.extend(parents[oid])
        for oid in seen & wanted:
            counts[oid] += branches
    return counts


def fetch_histories(names, workers=4):
    """Clone into a temporary folder, read the histories, then remove the folder."""
    with tempfile.TemporaryDirectory() as folder:

        def fetch(item):
            index, name = item
            path = Path(folder) / f"repo{index}.git"
            clone_history(name, path)
            return read_history(path)

        with ThreadPoolExecutor(workers) as pool:
            return list(pool.map(fetch, enumerate(names)))


def resolve_emails(query_fn, repo_id, samples, author_id, known, batch=50):
    """Ask GitHub who wrote one sample commit for each new email; record whether it was you."""
    new = [(email, oid) for email, oid in samples.items() if email not in known]
    for start in range(0, len(new), batch):
        chunk = new[start : start + batch]
        params = ", ".join(f"$c{i}: GitObjectID!" for i in range(len(chunk)))
        fields = " ".join(f"c{i}: object(oid: $c{i}) {{ ... on Commit {{ author {{ user {{ id }} }} }} }}" for i in range(len(chunk)))
        query = f"query($repo: ID!, {params}) {{ node(id: $repo) {{ ... on Repository {{ {fields} }} }} }}"
        variables = {"repo": repo_id, **{f"c{i}": oid for i, (_, oid) in enumerate(chunk)}}
        found = query_fn(query, variables)["node"]
        for i, (email, _) in enumerate(chunk):
            user = found[f"c{i}"]["author"]["user"]
            known[email] = bool(user) and user["id"] == author_id


def collect_commits(query_fn, fetch=fetch_histories):
    """Return ({commit date: count, added up over all branches}, repository count)."""
    author = query_fn("query { viewer { id } }", {})["viewer"]["id"]
    repos = list_repositories(query_fn)
    histories = fetch([name for _, name in repos])
    known = {}  # lower-case email -> is it linked to your account?
    date_counts = Counter()
    for (repo_id, _), (commits, tips) in zip(repos, histories):
        samples = {}
        for oid, email, _, _ in commits:
            samples.setdefault(email.lower(), oid)
        resolve_emails(query_fn, repo_id, samples, author, known)
        yours = {oid: date for oid, email, date, _ in commits if known[email.lower()]}
        for oid, branches in count_branches_per_commit(commits, tips, set(yours)).items():
            date_counts[yours[oid]] += branches
    return date_counts, len(repos)


def count_by_time(date_counts, time_zone=TIME_ZONE):
    """Return counts for (Morning, Daytime, Evening, Night) and Monday to Sunday."""
    zone = ZoneInfo(time_zone)
    quarters = [0] * 4  # 0-6, 6-12, 12-18, 18-24
    week = [0] * 7
    for date, count in date_counts.items():
        local = datetime.fromisoformat(date.replace("Z", "+00:00")).astimezone(zone)
        quarters[local.hour // 6] += count
        week[local.weekday()] += count
    return quarters[1:] + quarters[:1], week


def make_rows(names, counts):
    total = sum(counts)
    rows = []
    for name, count in zip(names, counts):
        percent = round(count / total * 100, 2) if total else 0
        filled = round(percent / 4)
        text = f"{count} commits"
        rows.append(f"{name:<25}{text:<20}{'█' * filled}{'░' * (25 - filled)}   {percent:05.2f} % ")
    return "\n".join(rows)


def render_section(day_counts, week_counts, now, time_zone=TIME_ZONE):
    best_day = WEEK_DAYS[week_counts.index(max(week_counts))]
    day_rows = make_rows([f"{emoji} {name}" for emoji, name in DAY_TIMES], day_counts)
    return "\n".join(
        [
            "",
            "```text",
            day_rows,
            "```",
            f"📅 **I'm Most Productive on {best_day}** ",
            "",
            "```text",
            make_rows(WEEK_DAYS, week_counts),
            "```",
            "",
            "```text",
            f"🕑︎ Time Zone: {time_zone}",
            "```",
            "",
            f" Last Updated on {now.strftime('%d/%m/%Y %H:%M:%S')} UTC",
        ]
    )


def replace_between(text, start, end, content):
    if text.count(start) != 1 or text.count(end) != 1 or text.index(start) > text.index(end):
        raise ValueError(f"README must contain {start} followed by {end}, once each")
    pattern = re.compile(f"{re.escape(start)}.*?{re.escape(end)}", re.DOTALL)
    return pattern.sub(lambda _: f"{start}\n{content}\n{end}", text)


def update_readme(readme, date_counts, now, coding_time):
    if not sum(date_counts.values()):
        raise ValueError("No commits found, so the README was left unchanged")
    day_counts, week_counts = count_by_time(date_counts)
    readme = replace_between(
        readme, "<!--TOTAL_CODING_TIME_START-->", "<!--TOTAL_CODING_TIME_END-->", f"**Total Coding Time:** {coding_time}"
    )
    return replace_between(
        readme, "<!--START_SECTION:waka-->", "<!--END_SECTION:waka-->", render_section(day_counts, week_counts, now)
    )


def main(argv):
    path = Path(argv[1] if len(argv) > 1 else "README.md")
    token = os.environ.get("WAKATIME_TOKEN", "").strip()
    if not token:
        raise RuntimeError("WAKATIME_TOKEN is not set")
    coding_time = fetch_coding_time(token)  # first, because it is fast and fails early
    date_counts, repo_count = collect_commits(gh_query)
    updated = update_readme(path.read_text(encoding="utf-8"), date_counts, datetime.now(timezone.utc), coding_time)
    path.write_text(updated, encoding="utf-8")
    print(f"Total coding time: {coding_time}.")
    print(f"Counted {sum(date_counts.values())} commits (all branches added up) in {repo_count} repositories.")


if __name__ == "__main__":
    main(sys.argv)
