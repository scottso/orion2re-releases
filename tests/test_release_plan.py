"""Tests for tools/release_plan.py: numbering, detection and the notes. No network."""

import importlib.util
import io
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location(
    "release_plan", Path(__file__).resolve().parents[1] / "tools/release_plan.py")
plan = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(plan)

A, B, C, D = "a" * 40, "b" * 40, "c" * 40, "d" * 40
APP = "1" * 40


def release(tag, draft=False, prerelease=False, body=""):
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease, "body": body}


def build(tag, upstream, app=APP):
    return release(tag, prerelease=True, body=plan.marker(upstream, app))


def ancestry(*chain):
    """is_ancestor over one linear history, oldest first (unknown commits are not in it)."""
    order = {sha: i for i, sha in enumerate(chain)}
    return lambda a, b: a in order and b in order and order[a] <= order[b]


class Tags(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(plan.parse_tag("v2.0.3-mac"), ("release", "2.0.3"))
        self.assertEqual(plan.parse_tag("v2.0.3-pre-release.12"), ("main", "2.0.3", 12))
        for bad in ("v2.0.3", "2.0.3-mac", "v2.0-mac", "v02.0.3-mac", "v2.0.3-pre-release.01", "v2.0.3-pre-release.",
                    "v2.0.3-pre-release.0x", "v2.0.3-mac\n", "v2.0.3-pre-release.0-rc", "signing-test-1"):
            self.assertIsNone(plan.parse_tag(bad), bad)

    def test_latest_stable_ignores_drafts_prereleases_and_odd_tags(self):
        releases = [release("v2.0.3"), release("v2.0.10"), release("v2.0.9"), release("v2.1.0", draft=True),
                    release("v3.0.0", prerelease=True), release("v2.9.9-beta"), release("nightly"),
                    release("v2.0.4-mac")]
        self.assertEqual(plan.latest_stable(releases), ("2.0.10", "v2.0.10"))
        self.assertIsNone(plan.latest_stable([release("v1.0.0", draft=True)]))

    def test_first_number_is_zero_then_next_unused(self):
        self.assertEqual(plan.next_main_number("2.0.3", []), 0)
        self.assertEqual(plan.next_main_number("2.0.3", ["v2.0.3-pre-release.0", "v2.0.3-pre-release.1"]), 2)
        # A gap is never reused.
        self.assertEqual(plan.next_main_number("2.0.3", ["v2.0.3-pre-release.0", "v2.0.3-pre-release.4"]), 5)

    def test_number_restarts_for_a_new_upstream_release(self):
        tags = ["v2.0.3-pre-release.0", "v2.0.3-pre-release.1"]
        self.assertEqual(plan.next_main_number("2.0.4", tags), 0)

    def test_release_builds_do_not_confuse_main_numbering(self):
        tags = ["v2.0.4-mac", "v2.0.3-mac", "v2.0.3", "v2.0.3-pre-release.2", "v2.0.3-main", "v2.0.3-pre-release.x"]
        self.assertEqual(plan.next_main_number("2.0.4", tags), 0)
        self.assertEqual(plan.next_main_number("2.0.3", tags), 3)

    def test_latest_flag_only_when_no_newer_release_build(self):
        self.assertTrue(plan.release_is_latest("2.0.3", []))
        self.assertTrue(plan.release_is_latest("2.0.4", ["v2.0.3-mac"]))
        self.assertFalse(plan.release_is_latest("2.0.3", ["v2.0.4-mac"]))
        self.assertTrue(plan.release_is_latest("2.0.3", ["v2.0.4-pre-release.0"]))


class MainBuilds(unittest.TestCase):
    def test_only_published_marked_main_builds_count(self):
        releases = [build("v2.0.3-pre-release.1", B), build("v2.0.3-pre-release.0", A),
                    release("v2.0.3-pre-release.2", draft=True, body=plan.marker(C, APP)),
                    release("v2.0.3-pre-release.3", prerelease=True, body="no marker"),
                    release("v2.0.4-mac", body=plan.marker(D, APP)),
                    release("v2.0.3-pre-release.4", prerelease=True, body="<!-- orion2re-main-build upstream=abc app=def -->")]
        self.assertEqual([b["tag"] for b in plan.main_builds(releases)], ["v2.0.3-pre-release.0", "v2.0.3-pre-release.1"])


def runs(run_id, status, names, conclusion=None):
    return {"id": run_id, "status": status, "jobs": [{"name": n, "conclusion": conclusion} for n in names]}


class History(unittest.TestCase):
    def test_pending_waiting_and_blocked(self):
        states = plan.run_states([
            runs(1, "waiting", plan.job_names("main", False, A, "2.0.4").values()),
            runs(2, "in_progress", [f"Build main {B}"]),
            runs(3, "completed", [f"Sign main {C}"], "failure"),
            runs(4, "completed", plan.job_names("release", False, D, "2.0.4").values(), "cancelled"),
            runs(5, "completed", plan.job_names("main", True, APP, "2.0.4").values(), "failure"),
            runs(6, "completed", ["${{ needs.plan.outputs.name_sign }}"], "skipped")])
        self.assertEqual(states, {("main", A): {"state": "pending", "waiting": [1]},
                                  ("main", B): {"state": "pending", "waiting": []},
                                  ("main", C): {"state": "blocked", "waiting": []},
                                  ("release", "v2.0.4", D): {"state": "blocked", "waiting": []}})

    def test_own_run_is_ignored(self):
        self.assertEqual(plan.run_states([runs(7, "in_progress", [f"Build main {A}"])], exclude_run_id=7), {})


OLD = "0" * 40


def decide(event="schedule", dry=False, main=B, builds=(), states=None, release_commit=OLD, version="2.0.4"):
    return plan.decide_main(event, dry, main, version, "2.0.3", list(builds), states or {}, ancestry(OLD, A, B, C), release_commit)


class DecideMain(unittest.TestCase):
    BUILT_B = {"tag": "v2.0.3-pre-release.0", "base": "2.0.3", "number": 0, "upstream": B, "app": APP}

    def test_only_commits_without_a_release_or_pre_release_are_built(self):
        self.assertTrue(decide()["todo"])
        self.assertTrue(decide(main=C, builds=[self.BUILT_B])["todo"])
        for event in ("schedule", "workflow_dispatch"):
            self.assertFalse(decide(event, builds=[self.BUILT_B])["todo"])
            self.assertFalse(decide(event, main=A, builds=[self.BUILT_B])["todo"])
            self.assertFalse(decide(event, release_commit=B)["todo"])

    def test_no_pre_release_until_the_version_is_newer_than_the_release(self):
        for event in ("schedule", "workflow_dispatch"):
            for version, todo in (("2.0.2", False), ("2.0.3", False), ("2.0.4", True), ("2.0.10", True), ("2.1.0", True)):
                self.assertEqual(decide(event, main=C, version=version)["todo"], todo, version)
        self.assertTrue(decide("workflow_dispatch", True, version="2.0.3")["todo"])

    def test_a_failed_commit_is_only_retried_by_hand(self):
        states = {("main", C): {"state": "blocked", "waiting": []}}
        self.assertFalse(decide(main=C, states=states)["todo"])
        self.assertTrue(decide("workflow_dispatch", main=C, states=states)["todo"])
        self.assertTrue(decide(main=B, states=states)["todo"])

    def test_a_pending_commit_is_not_requested_twice(self):
        states = {("main", C): {"state": "pending", "waiting": [9]}}
        for event in ("schedule", "workflow_dispatch"):
            self.assertFalse(decide(event, main=C, states=states)["todo"])

    def test_a_newer_commit_replaces_only_waiting_main_runs(self):
        states = {("main", B): {"state": "pending", "waiting": [9]}, ("main", A): {"state": "pending", "waiting": []},
                  ("release", "v2.0.4", A): {"state": "pending", "waiting": [4]}}
        self.assertEqual(decide(main=C, states=states)["cancel"], [9])

    def test_a_dry_run_always_builds_and_cancels_nothing(self):
        states = {("main", B): {"state": "pending", "waiting": [9]}}
        for main in (B, C):
            self.assertEqual(decide("workflow_dispatch", True, main, [self.BUILT_B], states)["cancel"], [])
            self.assertTrue(decide("workflow_dispatch", True, main, [self.BUILT_B], states)["todo"])


class DecideRelease(unittest.TestCase):
    def decide(self, tags=("v2.0.3-mac",), states=None):
        return plan.decide_release(("2.0.4", "v2.0.4"), list(tags), B, states or {})

    def test_only_a_release_newer_than_every_release_build(self):
        self.assertTrue(self.decide()["todo"])
        self.assertTrue(self.decide(tags=())["todo"])
        self.assertTrue(self.decide(tags=("v2.0.3-mac", "v2.0.9-pre-release.3", "v2.0.4", "junk"))["todo"])
        self.assertFalse(self.decide(tags=("v2.0.4-mac", "v2.0.3-mac"))["todo"])
        self.assertFalse(self.decide(tags=("v2.0.5-mac",))["todo"])

    def test_pending_and_blocked_requests_are_not_repeated(self):
        for state in ("pending", "blocked"):
            self.assertFalse(self.decide(states={("release", "v2.0.4", B): {"state": state, "waiting": []}})["todo"])
            # The same tag on another commit is a new request.
            self.assertTrue(self.decide(states={("release", "v2.0.4", C): {"state": state, "waiting": []}})["todo"])

    def test_only_waiting_release_runs_are_replaced(self):
        states = {("release", "v2.0.3", A): {"state": "pending", "waiting": [4]},
                  ("main", D): {"state": "pending", "waiting": [5]}}
        self.assertEqual(self.decide(states=states)["cancel"], [4])


class Environment(unittest.TestCase):
    GOOD = {"protection_rules": [{"type": "required_reviewers", "reviewers": [{"type": "User"}]}],
            "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}}

    def test_the_approval_must_be_set_up(self):
        self.assertEqual(plan.environment_problems(self.GOOD, ["main"]), [])
        self.assertEqual(len(plan.environment_problems(None, [])), 1)
        self.assertEqual(len(plan.environment_problems({"protection_rules": [], "deployment_branch_policy": None}, [])), 2)
        self.assertEqual(len(plan.environment_problems(self.GOOD, ["main", "other"])), 1)


class Earlier(unittest.TestCase):
    def test_the_forks_releases_count_too(self):
        def api(path, paginate=False):
            fork = plan.EARLIER_REPO in path
            if "matching-refs" in path:
                return [{"ref": "refs/tags/v2.0.4-pre-release.1"}] if fork else []
            return [build("v2.0.4-pre-release.1", B)] if fork else [release("v2.0.4-mac")]

        with mock.patch.object(plan, "gh_json", api):
            releases, tags = plan.release_state("me/releases")
        self.assertEqual(tags, ["v2.0.4-mac", "v2.0.4-pre-release.1"])
        self.assertEqual(plan.next_main_number("2.0.4", tags), 2)
        self.assertEqual(plan.notes_context("o/r", "main", "2.0.4", releases, tags, []), {"previous": B})


class Notes(unittest.TestCase):
    def notes(self, kind, **extra):
        return plan.build_notes(**{**dict(
            kind=kind, repo="me/releases", upstream_repo="orion2re/orion2re", version="2.0.4", upstream_sha=B, app_sha=APP,
            min_os_intel="10.15", min_os_arm="11.0", whats_new="## What's new\n\n- x\n", upstream_tag="v2.0.3"), **extra})

    def test_order_and_the_exact_source(self):
        for kind in ("main", "release"):
            text = self.notes(kind)
            order = [text.index(part) for part in ("nofficial", "## Install", "drag Orion2 Redone", "You need your own",
                                                   "Requires macOS 10.15 or later on Intel Macs, or macOS 11.0",
                                                   "docs/moving-saves.md", "## What's new", "- x", "## About this build",
                                                   f"https://github.com/orion2re/orion2re/tree/{B}",
                                                   f"https://github.com/me/releases/tree/{APP}")]
            self.assertEqual(order, sorted(order))
            self.assertEqual(bool(plan.MARKER.search(text)), kind == "main")

    def test_pre_release_comparison(self):
        self.assertIn(f"compare/v2.0.3...{B}", self.notes("main"))
        self.assertIn(f"compare/{A}...{B}", self.notes("main", previous=A))
        self.assertIn("and still says 2.0.3.", self.notes("main", version="2.0.3"))
        self.assertEqual(plan.MARKER.search(self.notes("main")).groups(), (B, APP))

    def test_only_whats_new_is_shortened_to_fit_the_body_limit(self):
        news = "\n".join(["## What's new", ""] + [f"- change {n} " + "x" * 200 for n in range(1000)])
        text = self.notes("main", whats_new=news)
        self.assertLessEqual(len(text), plan.BODY_LIMIT)
        for part in ("The rest of the list was left out", "- change 0 ", "## About this build", "<!-- orion2re-main-build"):
            self.assertIn(part, text)
        self.assertNotIn("- change 999 ", text)


def git(cwd, *args, env=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout.strip()


class WhatsNewRepo(unittest.TestCase):
    """Base: a throwaway repository, the current directory for the code under test."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "repo"
        self.dir.mkdir()
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
                    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        self.g("init", "-q", "-b", "main")
        previous = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, previous)
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Nothing may reach the network: the commits and tags are all local.
        real = plan.git

        def offline(*args, check=True):
            if args[:1] == ("fetch",):
                return subprocess.CompletedProcess(args, 1, "", "offline")
            return real(*args, check=check)

        patcher = mock.patch.object(plan, "git", offline)
        patcher.start()
        self.addCleanup(patcher.stop)

    def g(self, *args):
        return git(self.dir, *args, env=self.env)

    def commit(self, message, files=None):
        for name, text in (files or {"f.txt": message}).items():
            path = self.dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.g("add", "-A")
        self.g("commit", "-q", "-m", message)
        return self.g("rev-parse", "HEAD")

    def tag(self, name, sha=None):
        self.g("update-ref", f"refs/upstream/tags/{name}", sha or self.g("rev-parse", "HEAD"))


class Escaping(unittest.TestCase):
    def test_hostile_subjects_render_as_plain_text(self):
        hostile = ["@everyone and @octocat please see #123 and org/repo#9 and GH-5",
                   "<script>alert(1)</script> <img src=x onerror=y>",
                   "[click](http://evil.example) ![x](http://evil.example/a.png) https://evil.example www.evil.example",
                   "**bold** _it_ `code` ~~s~~ | table | \\ back",
                   "::set-output name=x::y\n::add-mask::z",
                   "fixes deadbeef1234 and a@b.example"]
        for text in hostile:
            out = plan.escape_markdown(text)
            self.assertNotIn("\n", out)
            self.assertFalse(re.search(r"(?<!\\)[<>`*_\[\]]", out), out)
            self.assertNotRegex(out, r"@[A-Za-z]")
            self.assertNotRegex(out, r"#\d")
            self.assertNotRegex(out, r"(?i)https?://|www\.")
            self.assertNotRegex(out, r"[0-9a-f]{7}")

    def test_control_characters_and_length(self):
        out = plan.escape_markdown("a\r\nb\x00c\u202ed" + "x" * 500)
        self.assertNotRegex(out, r"[\r\n\x00\u202e]")
        self.assertLessEqual(len(out), 205)
        self.assertTrue(out.endswith("\u2026"))

    def test_summary_log_lines_are_prefixed(self):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}):
            plan.write_summary("a\n::error::boom")
        self.assertEqual(out.getvalue().splitlines(), ["summary| a", "summary| ::error::boom"])


class Changelog(unittest.TestCase):
    TEXT = ("# Changelog\n\n## 2.0.10\n\nten\n\n## 2.0.3\n\n### Fixes\n\n- three\n\n### macOS\n\n- mac three\n\n"
            "### Other\n\n- other three\n\n```\n## 9.9.9\n```\n\n## 2.0.1\n\none\n\n## Notes\n\nnot a version\n")

    def sections(self):
        return dict((v, trim) for v, trim in plan.changelog_sections(self.TEXT))

    def test_exact_versions_first_middle_last(self):
        found = self.sections()
        self.assertEqual(list(found), ["2.0.10", "2.0.3", "2.0.1"])
        self.assertEqual(plan.trim_blank(found["2.0.10"]), ["ten"])
        self.assertEqual(plan.trim_blank(found["2.0.1"]), ["one"])
        self.assertIn("- three", found["2.0.3"])
        self.assertIn("## 9.9.9", found["2.0.3"])  # inside a code block
        self.assertNotIn("not a version", "\n".join(found["2.0.1"]))

    def test_missing_version_and_empty_text(self):
        self.assertNotIn("2.0.2", self.sections())
        self.assertEqual(plan.changelog_sections(""), [])


class RenderLinks(unittest.TestCase):
    def render(self, line, kind_of=None, shift=1, repo="orion2re/orion2re", ref="v2.0.3"):
        links = plan.LinkContext(repo, ref, kind_of)
        return plan.render_changelog([line], links, f"https://github.com/{repo}/issues", shift)[0]

    def test_relative_links_become_absolute_at_the_tag(self):
        out = self.render("See [Interface](manual/user-facing-changes/interface.md#auto-backup).")
        self.assertIn("(https://github.com/orion2re/orion2re/blob/v2.0.3/docs/content/manual/user-facing-changes/interface.md#auto-backup)", out)
        self.assertIn("(https://github.com/orion2re/orion2re/blob/v2.0.3/docs/content/x.md)", self.render("[x](./a/../x.md)"))
        self.assertIn("(https://github.com/orion2re/orion2re/blob/v2.0.3/README.md)", self.render("[x](/README.md)"))

    def test_images_use_raw_urls_and_own_anchors_the_changelog(self):
        self.assertIn("![shot](https://raw.githubusercontent.com/orion2re/orion2re/v2.0.3/docs/content/img/a.png)",
                      self.render("![shot](img/a.png)"))
        self.assertIn("(https://github.com/orion2re/orion2re/blob/v2.0.3/docs/content/changelog.md#fixes)", self.render("[f](#fixes)"))

    def test_unresolvable_links_become_plain_text(self):
        for dest in ("../../../outside.md", "javascript:alert(1)", "weird$name.md", "page.md?x=1"):
            self.assertEqual(self.render(f"see [the text]({dest}) now"), "see the text now", dest)
        gone = self.render("[x](missing.md) ![y](missing.png)", kind_of=lambda path: None)
        self.assertEqual(gone, "x y")
        self.assertIn("https://github.com/o/r/blob/v2.0.3/docs/content/a.md", self.render("[x](a.md)", kind_of=lambda p: "?", repo="o/r"))
        self.assertIn("/tree/", self.render("[x](dir)", kind_of=lambda p: "tree"))

    def test_absolute_links_stay(self):
        self.assertEqual(self.render("[x](https://example.com/a?b=1 \"t\")"), '[x](https://example.com/a?b=1 "t")')

    def test_mentions_and_issue_references_are_neutralized(self):
        out = self.render("Thanks @octocat, fixes #123 and other/repo#4, GH-7. Code `@keep #1` stays.")
        self.assertNotRegex(out.replace("`@keep #1`", ""), r"@[A-Za-z]")
        self.assertIn("[#123](https://github.com/orion2re/orion2re/issues/123)", out)
        self.assertNotRegex(out, r"repo#\d")
        self.assertNotRegex(out, r"GH-\d")
        self.assertIn("`@keep #1`", out)
        self.assertIn("(https://github.com/me/fork/issues/5)", self.render("fix #5", repo="me/fork"))

    def test_html_is_escaped_but_autolinks_stay(self):
        out = self.render("<b>x</b> <script>y</script> <https://example.com/a>")
        self.assertNotIn("<b>", out)
        self.assertNotIn("<script>", out)
        self.assertIn("<https://example.com/a>", out)

    def test_headings_move_down_and_code_blocks_are_left_alone(self):
        links = plan.LinkContext("o/r", "v1")
        out = plan.render_changelog(["### Fixes", "```", "### not a heading", "@x #1 [a](b.md)", "```", "#### Deep"], links, "u", 1)
        self.assertEqual(out, ["#### Fixes", "```", "### not a heading", "@x #1 [a](b.md)", "```", "##### Deep"])
        self.assertEqual(plan.render_changelog(["##### Deep"], links, "u", 3), ["###### Deep"])

    def test_the_rest_of_upstream_wording_is_unchanged(self):
        line = "- Fixed a bug (it was bad), \"quoted\" & more -- really."
        self.assertEqual(self.render(line), line)

    def test_limit_cuts_at_a_bullet_boundary(self):
        lines = [f"- item {i} " + "x" * 50 for i in range(100)]
        out = plan.limit_lines(lines, 500, "MORE")
        self.assertEqual(out[-1], "MORE")
        self.assertTrue(all(line.startswith("- item") for line in out[:-2]))
        self.assertLess(len(out), 20)
        self.assertEqual(plan.limit_lines(lines[:3], 500, "MORE"), lines[:3])
        fenced = ["- a", "```", "x" * 100, "", "- inside", "```", "- b", "- c"]
        cut = plan.limit_lines(fenced, 10, "MORE")
        self.assertEqual(cut, ["- a", "```", "x" * 100, "", "- inside", "```", "", "MORE"])


class WhatsNewMain(WhatsNewRepo):
    URL = "https://github.com/orion2re/orion2re"

    def make(self, count=3):
        """release R, then upstream commits u1.. on main."""
        self.release = self.commit("release")
        self.tag("v2.0.3", self.release)
        self.ups = [self.commit(f"upstream {i}") for i in range(count)]
        return self.ups[-1] if self.ups else self.release

    def text(self, upstream, previous=""):
        return plan.whats_new_text("main", "orion2re/orion2re", "2.0.4", upstream, "v2.0.3", previous=previous)

    def test_first_pre_release_counts_from_the_release_newest_first(self):
        tip = self.make()
        text = self.text(tip)
        self.assertTrue(text.startswith("## What's new\n"))
        bullets = [line for line in text.splitlines() if line.startswith("- ")]
        self.assertEqual([b.split(" (")[0] for b in bullets], ["- upstream 2", "- upstream 1", "- upstream 0"])
        self.assertIn(f"([`{self.ups[2][:7]}`]({self.URL}/commit/{self.ups[2]}))", bullets[0])
        self.assertIn(f"since upstream release v2.0.3 ([compare]({self.URL}/compare/v2.0.3...{tip}))", text)

    def test_counts_from_the_newest_earlier_pre_release_whatever_its_version(self):
        tip = self.make()
        text = self.text(tip, previous=self.ups[0])
        bullets = [line for line in text.splitlines() if line.startswith("- ")]
        self.assertEqual(len(bullets), 2)
        self.assertIn("since the previous pre-release", text)
        self.assertIn(f"compare/{self.ups[0]}...{tip}", text)

    def test_a_previous_build_older_than_the_release_is_ignored(self):
        old = self.commit("old")
        tip = self.make()
        text = self.text(tip, previous=old)
        self.assertIn("since upstream release v2.0.3", text)
        self.assertEqual(len([line for line in text.splitlines() if line.startswith("- ")]), 3)

    def test_nothing_new_and_unknown_previous(self):
        tip = self.make()
        self.assertIn("No new upstream commits.", self.text(tip, previous=tip))
        self.assertIn("could not be made here", self.text(tip, previous="9" * 40))

    def test_cap_and_the_more_line(self):
        tip = self.make(count=0)
        for i in range(60):
            tip = self.commit(f"c{i}")
        text = self.text(tip)
        bullets = [line for line in text.splitlines() if line.startswith("- ")]
        self.assertEqual(len(bullets), 51)
        self.assertTrue(bullets[0].startswith("- c59"))
        self.assertEqual(bullets[-1], f"- \u2026and 10 more: [all changes]({self.URL}/compare/v2.0.3...{tip})")
        self.assertLess(len(text), plan.WHATS_NEW_BUDGET)

    def test_hostile_subjects_cannot_notify_or_link(self):
        self.make(count=0)
        tip = self.commit("@everyone fix #12 <script>x</script> [a](http://evil) deadbeef123")
        text = self.text(tip)
        line = next(line for line in text.splitlines() if line.startswith("- "))
        self.assertNotRegex(line, r"@[A-Za-z]|#\d|<script>|\]\(http://evil|deadbeef")
        self.assertEqual(sum(line.startswith("- ") for line in text.splitlines()), 1)

    def test_merge_commits_are_not_listed(self):
        self.make(count=1)
        self.g("checkout", "-q", "-b", "side", self.release)
        self.commit("side work", {"side.txt": "s"})
        self.g("checkout", "-q", "main")
        self.g("merge", "-q", "--no-ff", "-m", "Merge side", "side")
        tip = self.g("rev-parse", "HEAD")
        text = self.text(tip)
        self.assertNotIn("Merge side", text)
        self.assertIn("side work", text)

    def test_failure_falls_back_to_a_note(self):
        with mock.patch.object(plan, "whats_new_main", side_effect=plan.PlanError("boom")), \
                mock.patch("sys.stderr", io.StringIO()):
            text = plan.whats_new_text("main", "o/r", "2.0.4", A, "v2.0.3")
        self.assertIn("could not be made", text)


class WhatsNewRelease(WhatsNewRepo):
    SITE = "https://github.com/orion2re/orion2re"
    CHANGELOG = ("# Changelog\n\n## 2.0.30\n\n- thirty\n\n## 2.0.3\n\n### Fixes\n\n- Fixed a thing, see "
                 "[Interface](manual/a.md#x). Thanks @octocat (#42).\n\n## 2.0.2\n\n- Two.\n\n## 2.0.1\n\n- One.\n\n"
                 "## 2.0.0\n\n- Zero.\n")

    def text(self, changelog=CHANGELOG, previous_release=""):
        self.tag("v2.0.2", self.commit("two", {"docs/content/manual/a.md": "a"}))
        self.commit("three a")
        source = self.commit("three b", {"docs/content/changelog.md": changelog})
        self.tag("v2.0.3", source)
        return plan.whats_new_text("release", "orion2re/orion2re", "2.0.3", source, "v2.0.3",
                                   previous_release=previous_release, previous_tag="v2.0.2")

    def test_only_its_own_section_with_links_and_mentions_neutralized(self):
        text = self.text(previous_release="2.0.2")
        self.assertIn(f"[upstream's changelog]({self.SITE}/blob/v2.0.3/docs/content/changelog.md)", text)
        self.assertIn(f"[v2.0.3]({self.SITE}/releases/tag/v2.0.3)", text)
        self.assertIn("\n### Fixes\n", text)
        self.assertIn(f"({self.SITE}/blob/v2.0.3/docs/content/manual/a.md#x)", text)
        self.assertIn(f"[#42]({self.SITE}/issues/42)", text)
        self.assertNotRegex(text, r"@[A-Za-z]|thirty|Two")

    def test_skipped_versions_are_included_newest_first(self):
        text = self.text(previous_release="2.0.0")
        order = [text.index(part) for part in ("### 2.0.3", "#### Fixes", "### 2.0.2", "Two", "### 2.0.1", "One")]
        self.assertEqual(order, sorted(order))
        self.assertNotRegex(text, "Zero|thirty")

    def test_a_missing_or_empty_section_falls_back_to_the_commits(self):
        for changelog in ("# Changelog\n", "# Changelog\n\n## 2.0.3\n\n\n## 2.0.2\n\n- x\n"):
            text = self.text(changelog)
            self.assertIn("has no entry for 2.0.3", text)
            self.assertEqual([line.split(" (")[0] for line in text.splitlines() if line.startswith("- ")],
                             ["- three b", "- three a"])
            (self.dir / "f.txt").unlink()

    def test_size_stays_within_the_limit(self):
        text = self.text("## 2.0.3\n\n" + "\n".join(f"- bullet {i} " + "y" * 200 for i in range(2000)))
        self.assertLessEqual(len(text), plan.WHATS_NEW_BUDGET)
        self.assertIn("The list continues in [upstream's changelog]", text)


class ReleaseHistory(unittest.TestCase):
    def test_previous_release_build_and_upstream_release(self):
        tags = ["v2.0.1-mac", "v2.0.3-mac", "v2.0.4-pre-release.0", "v2.0.5-mac"]
        self.assertEqual(plan.previous_release_version("2.0.4", tags), "2.0.3")
        self.assertEqual(plan.previous_release_version("2.0.10", tags), "2.0.5")
        self.assertIsNone(plan.previous_release_version("2.0.1", tags))
        upstream = [release("v2.0.2"), release("v2.0.3"), release("v2.0.4", draft=True), release("v2.0.1-rc", prerelease=True),
                    release("v2.0.1")]
        self.assertEqual(plan.previous_stable_tag("2.0.3", upstream), "v2.0.2")
        self.assertEqual(plan.previous_stable_tag("2.0.10", upstream), "v2.0.3")
        self.assertIsNone(plan.previous_stable_tag("2.0.1", upstream))


class PreReleaseNames(unittest.TestCase):
    def test_version_comes_from_upstream_main_and_is_checked(self):
        with mock.patch.object(plan, "git") as fake:
            for text, ok in (("2.0.4\n", True), ("2.0\n", False), ("v2.0.4\n", False), ("2.0.4-beta\n", False), ("", False),
                             ("02.0.4\n", False)):
                fake.return_value = subprocess.CompletedProcess([], 0, text, "")
                if ok:
                    self.assertEqual(plan.upstream_version(A), "2.0.4")
                else:
                    with self.assertRaises(plan.PlanError):
                        plan.upstream_version(A)
            fake.return_value = subprocess.CompletedProcess([], 128, "", "missing")
            with self.assertRaises(plan.PlanError):
                plan.upstream_version(A)


if __name__ == "__main__":
    unittest.main()
