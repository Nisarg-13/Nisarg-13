"""Run with: python3 -m unittest discover -s scripts"""

import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import commit_stats as cs

NOW = datetime(2026, 11, 29, 6, 58, 23, tzinfo=timezone.utc)
README = """intro
<!--TOTAL_CODING_TIME_START-->
**Total Coding Time:** 1 hr 2 mins
<!--TOTAL_CODING_TIME_END-->
<!--START_SECTION:waka-->
old stats
<!--END_SECTION:waka-->
outro
"""


def page(nodes, cursor=None):
    return {"nodes": nodes, "pageInfo": {"endCursor": cursor, "hasNextPage": cursor is not None}}


def repo(repo_id, fork=False):
    return {"id": repo_id, "nameWithOwner": f"owner/{repo_id}", "isFork": fork}


def entry(oid, email="me@example.com", date="2026-11-02T10:00:00+01:00", parents=()):
    return (oid, email, date, tuple(parents))


def fake_github(owned_pages, contributed, owners):
    """owners: {commit oid: GitHub user id, or None for an email linked to nobody}."""
    calls = []

    def query(text, variables):
        calls.append((text, variables))
        index = int(variables.get("cursor") or 0)
        if text == cs.OWNED_QUERY:
            return {"viewer": {"repositories": owned_pages[index]}}
        if text == cs.CONTRIBUTED_QUERY:
            return {"viewer": {"repositoriesContributedTo": page(contributed)}}
        if "repo" in variables:
            node = {}
            for key, oid in variables.items():
                if key != "repo":
                    user = {"id": owners[oid]} if owners[oid] else None
                    node[key] = {"author": {"user": user}}
            return {"node": node}
        return {"viewer": {"id": "me"}}

    query.calls = calls
    return query


def histories(by_name):
    return lambda names: [by_name[name] for name in names]


class CollectCommitsTest(unittest.TestCase):
    def test_adds_up_your_commits_on_every_branch(self):
        github = fake_github(
            [page([repo("a"), repo("b")])],
            [repo("a")],
            {"1": "me", "3": "teammate", "4": None, "5": "me"},
        )
        counts, repo_count = cs.collect_commits(
            github,
            fetch=histories(
                {
                    # "1" is on all three branches; the others are not yours.
                    "owner/a": (
                        [
                            entry("1", date="monday"),
                            entry("3", "mate@example.com", parents=["1"]),
                            entry("4", "bot@example.com", parents=["1"]),
                        ],
                        ["1", "3", "4"],
                    ),
                    # "5" uses your second email and is on two branches.
                    "owner/b": ([entry("5", "me@work.example.com", date="friday")], ["5", "5"]),
                }
            ),
        )
        self.assertEqual(counts, {"monday": 3, "friday": 2})
        self.assertEqual(repo_count, 2)

    def test_a_merged_commit_counts_once_per_branch_even_with_two_paths(self):
        commits = [
            entry("base"),
            entry("left", parents=["base"]),
            entry("right", parents=["base"]),
            entry("merge", parents=["left", "right"]),
        ]
        counts = cs.count_branches_per_commit(commits, ["merge", "left"], {"base", "left", "right", "merge"})
        self.assertEqual(counts, {"base": 2, "left": 2, "right": 1, "merge": 1})

    def test_each_email_is_looked_up_once_whatever_its_case(self):
        github = fake_github([page([repo("a"), repo("b")])], [], {"1": "me"})
        counts, _ = cs.collect_commits(
            github,
            fetch=histories(
                {
                    "owner/a": ([entry("1", "Me@Example.com", date="a")], ["1"]),
                    "owner/b": ([entry("9", date="b")], ["9"]),
                }
            ),
        )
        self.assertEqual(counts, {"a": 1, "b": 1})
        self.assertEqual(sum("repo" in variables for _, variables in github.calls), 1)

    def test_many_emails_are_looked_up_in_batches(self):
        owners = {str(i): "me" for i in range(120)}
        github = fake_github([], [], owners)
        known = {}
        cs.resolve_emails(github, "a", {f"{i}@example.com": str(i) for i in range(120)}, "me", known)
        self.assertEqual(len(known), 120)
        self.assertEqual(len(github.calls), 3)

    def test_follows_pages_and_skips_forks_and_duplicates(self):
        github = fake_github([page([repo("a")], cursor="1"), page([repo("b")])], [repo("fork", fork=True), repo("a")], {})
        self.assertEqual(cs.list_repositories(github), [("a", "owner/a"), ("b", "owner/b")])


class GitHistoryTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "me@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "me@example.com",
        }

    def git(self, folder, *args):
        subprocess.run(["git", "-C", str(folder), *args], env=self.env, check=True, capture_output=True)

    def commit(self, folder, message):
        self.git(folder, "commit", "--allow-empty", "-m", message)

    def test_a_shared_commit_counts_on_every_branch_that_has_it(self):
        work = self.root / "work"
        work.mkdir()
        self.git(work, "init", "-q", "-b", "main")
        self.commit(work, "shared 1")
        self.commit(work, "shared 2")
        for number in range(5):
            self.git(work, "branch", f"copy-{number}")
        self.git(work, "checkout", "-q", "-b", "feature/unmerged")
        self.commit(work, "only on the feature branch")
        commits, tips = cs.read_history(work / ".git")
        self.assertEqual(len(commits), 3)
        self.assertEqual(len(tips), 7)  # main, five copies and the feature branch
        self.assertEqual({email for _, email, _, _ in commits}, {"me@example.com"})
        datetime.fromisoformat(commits[0][2])
        counts = cs.count_branches_per_commit(commits, tips, {oid for oid, _, _, _ in commits})
        self.assertEqual(sorted(counts.values()), [1, 7, 7])

    def test_history_only_clone_never_goes_back_to_the_server(self):
        # Regression: git's .mailmap lookup tried to download more objects after the clone.
        origin = self.root / "origin"
        origin.mkdir()
        self.git(origin, "init", "-q", "-b", "main")
        (origin / "file.txt").write_text("content")
        self.git(origin, "add", "file.txt")
        self.commit(origin, "first")
        self.git(origin, "config", "uploadpack.allowFilter", "true")
        clone = self.root / "clone.git"
        subprocess.run(
            ["git", "clone", "-q", "--bare", "--filter=tree:0", origin.as_uri(), str(clone)],
            env=self.env, check=True, capture_output=True,
        )
        origin.rename(self.root / "gone")  # any further download would now fail
        self.assertEqual(len(cs.read_history(clone)[0]), 1)

    def test_empty_repository_has_no_history(self):
        bare = self.root / "empty.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], env=self.env, check=True)
        self.assertEqual(cs.read_history(bare), ([], []))


class CloneTest(unittest.TestCase):
    def test_downloads_commits_without_files(self):
        seen = []

        def runner(command, **kwargs):
            seen.append((command, kwargs))
            return SimpleNamespace(returncode=0)

        cs.clone_history("owner/a", Path("/tmp/x/repo0.git"), runner=runner)
        command, kwargs = seen[0]
        self.assertIn("--filter=tree:0", command)
        self.assertIn("--bare", command)
        self.assertIn("https://github.com/owner/a.git", command)
        self.assertEqual(kwargs["cwd"], "/tmp/x")

    def test_failure_does_not_leak_the_repository_name(self):
        def runner(command, **kwargs):
            return SimpleNamespace(returncode=128, stderr=b"fatal: secret-org/secret-repo")

        with self.assertRaises(RuntimeError) as caught:
            cs.clone_history("secret-org/secret-repo", Path("/tmp/x/r.git"), runner=runner, sleep=lambda _: None)
        self.assertNotIn("secret", str(caught.exception))


class CountTest(unittest.TestCase):
    def test_day_time_boundaries_in_berlin_time(self):
        # November is UTC+1: these are 05:59, 06:00, 12:00 and 18:00 in Berlin.
        dates = ["2026-11-02T04:59:00Z", "2026-11-02T05:00:00Z", "2026-11-02T11:00:00Z", "2026-11-02T17:00:00Z"]
        self.assertEqual(cs.count_by_time(dict.fromkeys(dates, 1))[0], [1, 1, 1, 1])

    def test_time_zone_can_move_the_weekday_and_follows_summer_time(self):
        # Sunday 23:30 UTC is Monday in Berlin; July is UTC+2.
        day_counts, week = cs.count_by_time({"2026-11-01T23:30:00Z": 1, "2026-07-06T04:00:00Z": 1})
        self.assertEqual(week, [2, 0, 0, 0, 0, 0, 0])
        self.assertEqual(day_counts, [1, 0, 0, 1])

    def test_row_layout_matches_the_previous_readme(self):
        row = cs.make_rows(["Monday"], [1])
        self.assertEqual(row, "Monday" + " " * 19 + "1 commits" + " " * 11 + "█" * 25 + "   100.00 % ")
        self.assertIn("   00.00 % ", cs.make_rows(["Monday"], [0]))


class UpdateReadmeTest(unittest.TestCase):
    def test_writes_the_coding_time_and_the_charts(self):
        dates = {"2026-11-02T10:00:00Z": 3, "2026-11-05T14:00:00Z": 1}
        result = cs.update_readme(README, dates, NOW, "1,234 hrs 5 mins")
        self.assertIn("**Total Coding Time:** 1,234 hrs 5 mins\n", result)
        self.assertNotIn("1 hr 2 mins", result)
        self.assertNotIn("Total Commits", result)
        self.assertNotIn("old stats", result)
        self.assertIn("I'm Most Productive on Monday", result)
        self.assertIn("Time Zone: Europe/Berlin", result)
        self.assertIn("Last Updated on 29/11/2026 06:58:23 UTC", result)
        self.assertTrue(result.startswith("intro\n"))
        self.assertTrue(result.endswith("outro\n"))

    def test_running_twice_gives_the_same_readme(self):
        once = cs.update_readme(README, {"2026-11-02T10:00:00Z": 1}, NOW, "5 hrs")
        self.assertEqual(cs.update_readme(once, {"2026-11-02T10:00:00Z": 1}, NOW, "5 hrs"), once)

    def test_no_commits_or_missing_markers_fail(self):
        with self.assertRaises(ValueError):
            cs.update_readme(README, {}, NOW, "5 hrs")
        with self.assertRaises(ValueError):
            cs.update_readme("no markers here", {"2026-11-02T10:00:00Z": 1}, NOW, "5 hrs")


class CodingTimeTest(unittest.TestCase):
    def opener(self, *results):
        queue = list(results)
        self.requests = []

        def open_url(request, timeout):
            self.requests.append(request)
            result = queue.pop(0)
            if isinstance(result, Exception):
                raise result
            return io.BytesIO(json.dumps(result).encode())

        return open_url

    def http_error(self, code):
        return urllib.error.HTTPError(cs.WAKATIME_URL, code, "secret body", {}, io.BytesIO(b""))

    def test_returns_the_text_and_keeps_the_token_out_of_the_url(self):
        opener = self.opener({"data": {"text": "1,234 hrs 5 mins", "is_up_to_date": True}})
        self.assertEqual(cs.fetch_coding_time("secret-token", opener=opener), "1,234 hrs 5 mins")
        request = self.requests[0]
        self.assertNotIn("secret-token", request.full_url)
        self.assertEqual(request.get_header("Authorization"), "Bearer secret-token")

    def test_waits_until_the_total_is_up_to_date(self):
        opener = self.opener(
            {"data": {"text": "3 mins", "is_up_to_date": False}},
            self.http_error(502),
            {"data": {"text": "9 hrs", "is_up_to_date": True}},
        )
        self.assertEqual(cs.fetch_coding_time("k", opener=opener, sleep=lambda _: None), "9 hrs")

    def test_a_partial_total_is_never_published(self):
        opener = self.opener(*[{"data": {"text": "3 mins", "is_up_to_date": False}}] * 5)
        with self.assertRaises(RuntimeError):
            cs.fetch_coding_time("k", opener=opener, sleep=lambda _: None)

    def test_a_rejected_token_fails_at_once_without_leaking_the_response(self):
        opener = self.opener(self.http_error(401))
        with self.assertRaises(RuntimeError) as caught:
            cs.fetch_coding_time("secret-token", opener=opener, sleep=lambda _: None)
        self.assertEqual(len(self.requests), 1)
        self.assertIn("HTTP 401", str(caught.exception))
        self.assertNotIn("secret", str(caught.exception))


class GhQueryTest(unittest.TestCase):
    def runner(self, *results):
        queue = list(results)
        return lambda *args, **kwargs: queue.pop(0)

    def result(self, code, body):
        return SimpleNamespace(returncode=code, stdout=json.dumps(body))

    def test_retries_then_returns_data(self):
        runner = self.runner(SimpleNamespace(returncode=1, stdout="bad gateway"), self.result(0, {"data": {"ok": 1}}))
        self.assertEqual(cs.gh_query("q", {}, runner=runner, sleep=lambda _: None), {"ok": 1})

    def test_partial_data_fails_without_leaking_repo_names(self):
        body = {"data": {"node": None}, "errors": [{"type": "FORBIDDEN", "message": "secret-org/secret-repo"}]}
        runner = self.runner(*[self.result(1, body)] * 3)
        with self.assertRaises(RuntimeError) as caught:
            cs.gh_query("q", {}, runner=runner, sleep=lambda _: None)
        self.assertIn("FORBIDDEN", str(caught.exception))
        self.assertNotIn("secret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
