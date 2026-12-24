#!/usr/bin/env python3
"""Plan and describe the signed macOS builds of upstream orion2re/orion2re.

Two kinds of build exist (see docs/workflows.md):

* release: upstream's stable release vX.Y.Z. Tag v<X.Y.Z>-mac, marked Latest.
* main (called pre-release in user-facing text): the newest commit of upstream's main. Tag
  v<VERSION at that commit>-pre-release.<N>, published as a GitHub pre-release.

The source is always exactly one upstream commit, without changes. This repository only holds the
tools, so a release's tag here points at the tools that made it, and its notes name the source.

The decisions are plain functions so tests/test_release_plan.py can run them without a network.
Only the `plan` and `next-number` commands talk to GitHub.
"""

import argparse
import json
import os
from pathlib import Path
import posixpath
import re
import subprocess
import sys

SEMVER = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
RELEASE_TAG = re.compile(rf"^v({SEMVER})-mac\Z")
MAIN_TAG = re.compile(rf"^v({SEMVER})-pre-release\.(0|[1-9][0-9]*)\Z")
UPSTREAM_TAG = re.compile(rf"^v({SEMVER})\Z")
SHA = re.compile(r"^[0-9a-f]{40}\Z")
MARKER = re.compile(r"<!-- orion2re-main-build upstream=([0-9a-f]{40}) app=([0-9a-f]{40}) -->")
# Job names carry what the job is about, so later runs can tell what happened to it. A main build is
# keyed by the upstream commit, a release build by the upstream tag and its commit.
STEPS = ("Build", "Sign", "Publish")
JOB_NAME = re.compile(rf"^(?:Build|Sign|Publish) (?:main ([0-9a-f]{{40}})|upstream release (v{SEMVER}) ([0-9a-f]{{40}}))\Z")
ENVIRONMENT = "signing"
BRANCH = "main"
# The fork published these builds before this repository existed. Its releases still count, so nothing
# is built twice, no number is used twice, and the notes continue from the last one.
EARLIER_REPO = "scottso/orion2re"


class PlanError(Exception):
    """A problem the run must stop on, with a message for the person reading the log."""


def version_key(version):
    return tuple(int(part) for part in version.split("."))


def parse_tag(tag):
    """('release', version), ('main', version, number) or None."""
    match = RELEASE_TAG.match(tag)
    if match:
        return ("release", match.group(1))
    match = MAIN_TAG.match(tag)
    if match:
        return ("main", match.group(1), int(match.group(2)))
    return None


def latest_stable(upstream_releases):
    """Highest published stable upstream release as (version, tag); drafts, pre-releases and odd tags are ignored."""
    best = None
    for release in upstream_releases:
        if release.get("draft") or release.get("prerelease"):
            continue
        tag = release.get("tag_name", "")
        match = UPSTREAM_TAG.match(tag)
        if match and (best is None or version_key(match.group(1)) > version_key(best[0])):
            best = (match.group(1), tag)
    return best


def next_main_number(base, tags):
    """0 for the first build of a base version, otherwise one more than any tag ever used."""
    used = [parsed[2] for parsed in map(parse_tag, tags) if parsed and parsed[0] == "main" and parsed[1] == base]
    return max(used) + 1 if used else 0


def release_is_latest(version, tags):
    """A release build is marked Latest unless a newer version already has a release build."""
    return not any(parsed and parsed[0] == "release" and version_key(parsed[1]) > version_key(version)
                   for parsed in map(parse_tag, tags))


def marker(upstream, app):
    return f"<!-- orion2re-main-build upstream={upstream} app={app} -->"


def main_builds(releases):
    """Published pre-releases, oldest first: dicts with tag, base,
    number, upstream, app. The newest one is the one the next build is compared with."""
    builds = []
    for release in releases:
        if release.get("draft"):
            continue
        tag = release.get("tag_name", "")
        parsed = parse_tag(tag)
        found = MARKER.search(release.get("body") or "")
        if parsed and parsed[0] == "main" and found:
            builds.append({"tag": release["tag_name"], "base": parsed[1], "number": parsed[2],
                           "upstream": found.group(1), "app": found.group(2)})
    return sorted(builds, key=lambda b: (version_key(b["base"]), b["number"]))


def waiting_runs(states, kind, keep_key):
    """Runs of this kind still waiting for approval for any key but this one."""
    return sorted({run for key, entry in states.items() if key[0] == kind and key != keep_key
                   for run in entry["waiting"]})


def job_names(kind, dry_run, upstream_sha, version):
    """The names of the jobs of one run, keyed by lower-case step. Dry runs use names that are not
    tracked, so they never block anything."""
    what = f"main {upstream_sha}" if kind == "main" else f"upstream release v{version} {upstream_sha}"
    return {step.lower(): f"Dry run: {step.lower()} {what}" if dry_run else f"{step} {what}" for step in STEPS}


def run_states(runs, exclude_run_id=None):
    """What earlier runs of the workflow did with each upstream commit or release tag.

    runs: dicts with id, status, jobs [{name, conclusion}]. Returns
    {key: {"state": "pending" | "blocked" | "ok", "waiting": [run ids]}} with key ("main", sha) or
    ("release", tag, tag commit). A pending run is not finished; one with status "waiting" is built
    and waits for the approval to sign. Blocked: a job failed, was cancelled or timed out, which
    includes an approval that was rejected or expired.
    """
    states = {}
    for run_ in runs:
        if run_.get("id") == exclude_run_id:
            continue
        for job in run_.get("jobs", []):
            match = JOB_NAME.match(job.get("name", ""))
            if not match:
                continue
            main_sha, tag, tag_sha = match.groups()
            key = ("main", main_sha) if main_sha else ("release", tag, tag_sha)
            entry = states.setdefault(key, {"state": "ok", "waiting": []})
            if run_.get("status") != "completed":
                entry["state"] = "pending"
                if run_.get("status") == "waiting" and run_["id"] not in entry["waiting"]:
                    entry["waiting"].append(run_["id"])
            elif job.get("conclusion") in ("failure", "cancelled", "timed_out") and entry["state"] != "pending":
                entry["state"] = "blocked"
    return states


def decide_main(event, dry_run, upstream_main, version, release_version, builds, states, is_ancestor, release_commit):
    """Whether a pre-release is due: {"todo": bool, "reason": str, "cancel": [run ids]}.

    version: VERSION at upstream_main. Until it is newer than the latest release, a pre-release would
    be named like something older than that release, so there is none.

    is_ancestor(a, b): a is b or an ancestor of b (commits in the local clone).
    """
    def no(reason):
        return {"todo": False, "cancel": [], "reason": reason}

    key = ("main", upstream_main)
    state = states.get(key, {}).get("state")
    if dry_run:
        return {"todo": True, "cancel": [], "reason": "Dry run of the current state."}
    if state == "pending":
        return no("A run for this upstream commit is already waiting or running.")
    if is_ancestor(upstream_main, release_commit):
        return no("Upstream main has nothing newer than the latest stable release.")
    if version_key(version) <= version_key(release_version):
        return no(f"Upstream main still says {version}, and the latest release is {release_version}. Pre-releases start again "
                  "when upstream raises VERSION.")
    if any(is_ancestor(upstream_main, build["upstream"]) for build in builds):
        return no("Upstream main has no commit that a published pre-release lacks.")
    if event == "schedule" and state == "blocked":
        return no("A pre-release of this upstream commit failed or was rejected before. It waits for a newer "
                  "upstream commit or a manual start.")
    return {"todo": True, "reason": "Upstream main has commits that no published pre-release has.",
            "cancel": waiting_runs(states, "main", key)}


def decide_release(stable, tags, tag_sha, states):
    """Whether the schedule should build upstream's latest stable release, (version, tag). Only a
    release newer than the newest -mac release counts."""
    def no(reason):
        return {"todo": False, "cancel": [], "reason": reason}

    version, tag = stable
    done = [parsed[1] for parsed in map(parse_tag, tags) if parsed and parsed[0] == "release"]
    if version in done:
        return no(f"v{version}-mac already exists.")
    if done and version_key(version) <= max(map(version_key, done)):
        return no(f"{tag} is not newer than the newest release build; older releases are not filled in.")
    key = ("release", tag, tag_sha)
    state = states.get(key, {}).get("state")
    if state == "pending":
        return no(f"A run for {tag} ({tag_sha[:10]}) is already waiting or running.")
    if state == "blocked":
        return no(f"A build of {tag} ({tag_sha[:10]}) failed or was rejected before. It waits for a manual start.")
    return {"todo": True, "reason": f"Upstream has a new stable release {tag}.",
            "cancel": waiting_runs(states, "release", key)}


def environment_problems(environment, policies):
    """Why the approval environment cannot be trusted to hold a run. environment: the REST
    answer (None when it does not exist), policies: its deployment branch names."""
    if environment is None:
        return [f"The environment '{ENVIRONMENT}' does not exist, and GitHub would create it without protection."]
    problems = []
    rules = environment.get("protection_rules") or []
    reviewers = [r for rule in rules if rule.get("type") == "required_reviewers"
                 for r in (rule.get("reviewers") or [])]
    if not reviewers:
        problems.append(f"The environment '{ENVIRONMENT}' has no required reviewer, so nothing would wait for approval.")
    branch_policy = environment.get("deployment_branch_policy")
    if not branch_policy or not branch_policy.get("custom_branch_policies"):
        problems.append(f"The environment '{ENVIRONMENT}' must allow only the selected branch {BRANCH}.")
    elif sorted(policies) != [BRANCH]:
        problems.append(f"The deployment branches of '{ENVIRONMENT}' must be exactly {BRANCH}, not {sorted(policies)}.")
    return problems


def build_notes(kind, repo, upstream_repo, version, upstream_sha, app_sha, min_os_intel, min_os_arm, previous="",
                whats_new="", upstream_tag=""):
    """Release notes. version: upstream's release, or VERSION at the built commit of main.
    app_sha: the commit of this repository whose tools made the build. upstream_tag: upstream's
    latest release, and previous: the upstream commit of the newest earlier pre-release, or empty."""
    site = f"https://github.com/{upstream_repo}"
    if kind == "release":
        intro = (f"Orion2 Redone {version}, signed and notarized for the Mac. An unofficial build, not made or endorsed by "
                 "the upstream project.")
        about = [f"- Upstream release: [v{version}]({site}/releases/tag/v{version})"]
    else:
        release = upstream_tag or f"v{version}"
        since = "the previous pre-release" if previous else f"upstream release {release}"
        intro = ("Development build of Orion2 Redone, signed and notarized for the Mac. It may be unfinished. An unofficial "
                 "build, not made or endorsed by the upstream project.")
        about = [f"- It is newer than upstream's latest release, [{release}]({site}/releases/tag/{release})"
                 + (f", and still says {version}." if release == f"v{version}" else "."),
                 f"- Upstream changes since {since}: {site}/compare/{previous or release}...{upstream_sha}"]
    about = ["## About this build", "",
             f"- Source: upstream commit [`{upstream_sha[:10]}`]({site}/tree/{upstream_sha}), without changes"] + about + [
             f"- Built and signed with the tools at [`{app_sha[:10]}`](https://github.com/{repo}/tree/{app_sha})"]
    install = ["## Install", "",
               "- Open the disk image and drag Orion2 Redone to Applications.",
               "- You need your own original Master of Orion II game files. They are not included.",
               f"- Requires macOS {min_os_intel} or later on Intel Macs, or macOS {min_os_arm} or later on Apple Silicon Macs.",
               "- Updating from v2.0.3-mac or v2.0.4-pre-release.0? Your old saves will not appear until you "
               f"[move them to the new folder](https://github.com/{repo}/blob/{app_sha}/docs/moving-saves.md)."]
    tail = ["", marker(upstream_sha, app_sha)] if kind == "main" else []

    def assemble(news):
        return "\n".join([intro, ""] + install + [""] + (news + [""] if news else []) + about + tail) + "\n"

    news = whats_new.rstrip("\n").split("\n") if whats_new else []
    notes = assemble(news)
    if len(notes) > BODY_LIMIT:
        # Only "What's new" is shortened: the rest is short and always kept whole.
        more = "The rest of the list was left out. See the links below."
        notes = assemble(limit_lines(news, BODY_LIMIT - len(assemble([])) - 5000, more))
    return notes


# --- GitHub and git access -------------------------------------------------------------

def run(command, env=None, check=True):
    result = subprocess.run(command, env=env, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise PlanError(f"{' '.join(command[:3])} failed: {(result.stderr or result.stdout).strip()}")
    return result


def gh_json(path, paginate=False):
    result = run(["gh", "api", path] + (["--paginate", "--slurp"] if paginate else []))
    data = json.loads(result.stdout or "null")
    if paginate:
        data = [item for page in data for item in (page if isinstance(page, list) else [page])]
    return data


def gh_json_or_none(path):
    result = run(["gh", "api", path], check=False)
    if result.returncode != 0:
        if "404" in result.stderr or "Not Found" in result.stderr:
            return None
        raise PlanError(f"gh api {path} failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


def git(*args, check=True):
    return run(["git", *args], check=check)


def is_ancestor(a, b):
    """a is b or an ancestor of b; false when b is not in the clone."""
    if a == b:
        return True
    if git("cat-file", "-e", f"{b}^{{commit}}", check=False).returncode != 0:
        return False
    return git("merge-base", "--is-ancestor", a, b, check=False).returncode == 0


def write_output(name, value):
    value = str(value)
    if "\n" in value or "\r" in value:
        raise PlanError(f"output {name} must be one line")
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")
    print(f"{name}={value}")


def write_summary(text):
    """To the run summary as it is. The log gets every line prefixed, so that text from commits or
    changelogs can never act as a workflow command."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")
    print("\n".join("summary| " + line for line in text.splitlines()))


def collect_run_history(repo, workflow_file):
    runs = []
    data = gh_json(f"repos/{repo}/actions/workflows/{workflow_file}/runs?per_page=60")
    for item in data.get("workflow_runs", []):
        # Finished runs that succeeded or were skipped cannot block anything.
        if item["status"] == "completed" and item.get("conclusion") not in ("failure", "cancelled", "timed_out"):
            continue
        jobs = gh_json(f"repos/{repo}/actions/runs/{item['id']}/jobs?per_page=100&filter=latest")["jobs"]
        runs.append({"id": item["id"], "status": item["status"],
                     "jobs": [{"name": j["name"], "conclusion": j.get("conclusion")} for j in jobs]})
    return runs


def check_environment(repo):
    environment = gh_json_or_none(f"repos/{repo}/environments/{ENVIRONMENT}")
    policies = []
    if environment is not None:
        data = gh_json_or_none(f"repos/{repo}/environments/{ENVIRONMENT}/deployment-branch-policies") or {}
        policies = [p["name"] for p in data.get("branch_policies", [])]
    problems = environment_problems(environment, policies)
    if problems:
        raise PlanError("Builds that need approval cannot run, because approval is not set up: " + " ".join(problems))


def release_state(repo):
    """(releases, tags) of this repository and the fork that made these builds before."""
    releases, tags = [], set()
    for name in dict.fromkeys((repo, EARLIER_REPO)):
        found = gh_json(f"repos/{name}/releases?per_page=100", paginate=True)
        refs = gh_json(f"repos/{name}/git/matching-refs/tags/v", paginate=True)
        releases += found
        tags |= {r["ref"].removeprefix("refs/tags/") for r in refs} | {r.get("tag_name", "") for r in found}
    return releases, sorted(tags)


def require_unpublished(repo, tag):
    """Only this repository counts here: a release the fork has may be made here too, by hand."""
    if gh_json_or_none(f"repos/{repo}/git/ref/tags/{tag}") is not None:
        raise PlanError(f"The tag {tag} already exists; nothing will be replaced")


def fetch_upstream(url, *tags):
    git("fetch", "--no-tags", "--quiet", url, "+refs/heads/main:refs/upstream/main",
        *(f"+refs/tags/{tag}:refs/upstream/tags/{tag}" for tag in tags))


def upstream_version(upstream_sha):
    """VERSION at an upstream commit: the number the app reports."""
    shown = git("show", f"{upstream_sha}:VERSION", check=False)
    version = shown.stdout.strip()
    if shown.returncode != 0 or not re.fullmatch(SEMVER, version):
        raise PlanError(f"VERSION at upstream commit {upstream_sha[:10]} is {version!r}, not major.minor.patch")
    return version


def cmd_plan(args):
    if args.ref != f"refs/heads/{BRANCH}":
        raise PlanError(f"Start this workflow on the branch {BRANCH}, not {args.ref}")
    if args.version and (args.kind != "release" or not re.fullmatch(SEMVER, args.version)):
        raise PlanError("A version is only for a release build and must look like 2.0.4")
    url = f"https://github.com/{args.upstream_repo}"
    upstream_releases = gh_json(f"repos/{args.upstream_repo}/releases?per_page=100", paginate=True)
    stable = latest_stable(upstream_releases)
    if stable is None:
        raise PlanError(f"{args.upstream_repo} has no published stable release")
    if args.version:
        stable = latest_stable([r for r in upstream_releases if r.get("tag_name") == f"v{args.version}"])
        if stable is None:
            raise PlanError(f"{args.upstream_repo} has no published stable release v{args.version}")
    version, upstream_tag = stable
    fetch_upstream(url, upstream_tag)
    release_commit = git("rev-parse", f"refs/upstream/tags/{upstream_tag}^{{commit}}").stdout.strip()
    releases, tags = release_state(args.repo)
    states = run_states(collect_run_history(args.repo, args.workflow_file), args.run_id)
    if args.kind == "main":
        upstream_sha = git("rev-parse", "refs/upstream/main").stdout.strip()
        builds = main_builds(releases)
        for build in builds:
            ensure_commit(url, build["upstream"])
        release_version, version = version, upstream_version(upstream_sha)
        decision = decide_main(args.event, args.dry_run, upstream_sha, version, release_version, builds, states,
                               is_ancestor, release_commit)
        tag = f"v{version}-pre-release.{next_main_number(version, tags)}"
    else:
        upstream_sha, tag = release_commit, f"v{version}-mac"
        if upstream_version(upstream_sha) != version:
            raise PlanError(f"VERSION at upstream's {upstream_tag} does not say {version}")
        if args.event == "schedule":
            decision = decide_release(stable, tags, upstream_sha, states)
        else:
            if not args.dry_run:
                require_unpublished(args.repo, tag)
                if states.get(("release", upstream_tag, upstream_sha), {}).get("state") == "pending":
                    raise PlanError(f"A run for {upstream_tag} is already waiting or running")
            decision = {"todo": True, "cancel": [], "reason": "Started by hand."}
    if decision["todo"] and not args.dry_run:
        check_environment(args.repo)
    for name, value in {"todo": str(decision["todo"]).lower(), "kind": args.kind, "version": version, "tag": tag,
                        "upstream_sha": upstream_sha, "upstream_tag": upstream_tag,
                        "cancel": " ".join(map(str, decision["cancel"]))}.items():
        write_output(name, value)
    for step, name in job_names(args.kind, args.dry_run, upstream_sha, version).items():
        write_output(f"name_{step}", name)
    what = "upstream's stable release" if args.kind == "release" else "upstream main, a pre-release,"
    if not decision["todo"]:
        write_summary(f"### {'Release' if args.kind == 'release' else 'Pre-release'}: nothing to do\n\n{decision['reason']}")
        return
    context = notes_context(args.upstream_repo, args.kind, version, releases, tags, upstream_releases)
    write_summary("\n".join([
        f"### {'Dry run' if args.dry_run else 'Proposed'}: `{tag}`", "",
        f"A build of {what} at `{upstream_sha}` (VERSION {version}). {decision['reason']}", "",
        "Nothing is published by a dry run." if args.dry_run else
        "After the build, try the image from the artifact `ad-hoc-image`, then approve the signing. Approving publishes the release.",
        "", whats_new_text(args.kind, args.upstream_repo, version, upstream_sha, upstream_tag, **context)]))


def notes_context(upstream_repo, kind, version, releases, tags, upstream_releases):
    """What the notes compare with: the newest earlier pre-release, or the previous release builds."""
    if kind == "main":
        builds = main_builds(releases)
        return {"previous": builds[-1]["upstream"] if builds else ""}
    return {"previous_release": previous_release_version(version, tags) or "",
            "previous_tag": previous_stable_tag(version, upstream_releases) or ""}


def cmd_notes(args):
    """At publish time: the final tag and the notes, from the live releases."""
    for name in ("upstream_sha", "app_sha"):
        if not SHA.match(getattr(args, name)):
            raise PlanError(f"{name} must be a full lowercase commit hash")
    fetch_upstream(f"https://github.com/{args.upstream_repo}", args.upstream_tag)
    if not ensure_commit(f"https://github.com/{args.upstream_repo}", args.upstream_sha):
        raise PlanError(f"Upstream has no commit {args.upstream_sha}")
    if upstream_version(args.upstream_sha) != args.version:
        raise PlanError(f"VERSION at {args.upstream_sha[:10]} is not {args.version}")
    releases, tags = release_state(args.repo)
    tag = (f"v{args.version}-mac" if args.kind == "release" else
           f"v{args.version}-pre-release.{next_main_number(args.version, tags)}")
    require_unpublished(args.repo, tag)
    upstream_releases = gh_json(f"repos/{args.upstream_repo}/releases?per_page=100", paginate=True)
    context = notes_context(args.upstream_repo, args.kind, args.version, releases, tags, upstream_releases)
    news = whats_new_text(args.kind, args.upstream_repo, args.version, args.upstream_sha, args.upstream_tag, **context)
    notes = build_notes(args.kind, args.repo, args.upstream_repo, args.version, args.upstream_sha, args.app_sha,
                        args.min_os_intel, args.min_os_arm, context.get("previous", ""), news, args.upstream_tag)
    Path(args.output).write_text(notes, encoding="utf-8")
    write_output("tag", tag)
    write_output("latest", str(args.kind == "release" and release_is_latest(args.version, tags)).lower())


# --- "What's new" -------------------------------------------------------------------------
# One piece of code makes the text, for the run summary (approval) and for the release notes.
# Commit subjects and changelog text are untrusted: they are escaped, never passed to a shell, and
# only ever written to files; the summary printed to the log has every line prefixed.

ZWSP = "\u200b"
COMMIT_CAP = 50
SUBJECT_MAX = 200
WHATS_NEW_BUDGET = 60000
BODY_LIMIT = 125000
CHANGELOG_PATH = "docs/content/changelog.md"
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
VERSION_HEADING = re.compile(rf"^## ({SEMVER})[ \t]*$")
LINK = re.compile(r"(!?)\[([^\]\n]*)\]\(\s*(<[^>\n]*>|(?:[^()\s]|\([^()\s]*\))+)((?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'))?)\s*\)")
REVISION = re.compile(r"\^?[0-9a-f]{40}(\.\.[0-9a-f]{40})?")


def clean_text(text, limit=SUBJECT_MAX):
    """One line of plain printable characters, at most limit long."""
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "\u2026"


def escape_markdown(text, limit=SUBJECT_MAX):
    """Text that renders as itself: no markup, no HTML, no mention, no issue or commit link."""
    text = clean_text(text, limit)
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = re.sub(r"[0-9a-fA-F]{7,40}", lambda m: m.group(0)[:6] + ZWSP + m.group(0)[6:], text)
    text = re.sub(r"([\\`*_\[\]()#+!|~$])", lambda m: "\\" + m.group(1) + (ZWSP if m.group(1) == "#" else ""), text)
    text = text.replace("@", "@" + ZWSP).replace("://", ":" + ZWSP + "//").replace("www.", "www" + ZWSP + ".")
    return re.sub(r"(?i)\bGH-", "GH-" + ZWSP, text)


def commit_bullets(entries, total, commit_url, compare_url):
    """One bullet per commit (subject, short hash linked to the commit), then 'and N more'."""
    lines = [f"- {escape_markdown(subject)} ([`{sha[:7]}`]({commit_url}/{sha}))" for sha, subject in entries]
    if total > len(entries):
        lines.append(f"- \u2026and {total - len(entries)} more: [all changes]({compare_url})")
    return lines


def commit_entries(*range_args, limit=COMMIT_CAP):
    """(newest first [(sha, subject)], total) of the non-merge commits in a git range."""
    for arg in range_args:
        if not REVISION.fullmatch(arg):
            raise PlanError(f"Unexpected revision {arg!r}")
    total = int(git("rev-list", "--count", "--no-merges", *range_args, "--").stdout.strip())
    out = git("log", "--no-merges", "-z", f"--max-count={limit}", "--format=%H%x1f%s", *range_args, "--").stdout
    entries = []
    for record in out.split("\0"):
        sha, _, subject = record.strip("\n").partition("\x1f")
        if SHA.match(sha):
            entries.append((sha, subject))
    return entries, total


def have_commit(sha):
    return bool(SHA.match(sha or "")) and git("cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0


def ensure_commit(url, sha):
    if SHA.match(sha or "") and not have_commit(sha):
        git("fetch", "--no-tags", "--quiet", url, sha, check=False)
    return have_commit(sha)


def ensure_tag(url, tag):
    """The commit of an upstream release tag (fetched when it is not here yet), or None."""
    ref = f"refs/upstream/tags/{tag}"
    found = git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    if found.returncode != 0:
        git("fetch", "--no-tags", "--quiet", url, f"+refs/tags/{tag}:{ref}", check=False)
        found = git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    return found.stdout.strip() if found.returncode == 0 else None


def previous_release_version(version, tags):
    """The newest release build (-mac tag) older than version, or None."""
    older = [parsed[1] for parsed in map(parse_tag, tags)
             if parsed and parsed[0] == "release" and version_key(parsed[1]) < version_key(version)]
    return max(older, key=version_key) if older else None


def previous_stable_tag(version, upstream_releases):
    """Upstream's newest stable release tag older than version, or None."""
    older = []
    for release in upstream_releases:
        match = UPSTREAM_TAG.match(release.get("tag_name", ""))
        if match and not release.get("draft") and not release.get("prerelease") \
                and version_key(match.group(1)) < version_key(version):
            older.append((match.group(1), release["tag_name"]))
    return max(older, key=lambda item: version_key(item[0]))[1] if older else None


# Changelog sections

def closes_fence(line, fence):
    marker_line = FENCE.match(line)
    return bool(marker_line and marker_line.group(1)[0] == fence[0] and len(marker_line.group(1)) >= len(fence)
                and not line.strip().strip(fence[0]))


def changelog_sections(text):
    """[(version, [lines])]: each '## X.Y.Z' section of a changelog without its heading, up to the next
    level-1 or level-2 heading. Exact versions only (2.0.1 is not 2.0.10). Fenced code is never a heading."""
    sections, current, fence = [], None, None
    for line in text.replace("\r\n", "\n").replace("\r", "\n").replace("\0", "").split("\n"):
        if fence:
            if closes_fence(line, fence):
                fence = None
        elif FENCE.match(line):
            fence = FENCE.match(line).group(1)
        elif line.startswith("# ") or line.startswith("## "):
            match = VERSION_HEADING.match(line)
            current = [] if match else None
            if match:
                sections.append((match.group(1), current))
            continue
        if current is not None:
            current.append(line)
    return sections


def trim_blank(lines):
    lines = list(lines)
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


class LinkContext:
    """Where the links of a piece of changelog point: files of repo at ref.

    kind_of(path): 'blob', 'tree', None when the path does not exist at ref, or '?' when that is unknown."""

    def __init__(self, repo, ref, kind_of=None, page=CHANGELOG_PATH):
        self.repo, self.ref, self.page = repo, ref, page
        self.base_dir = posixpath.dirname(page)
        self.kind_of = kind_of or (lambda path: "?")

    def resolve(self, dest, image=False):
        """An absolute URL, or None when the target cannot be resolved (the text stays, the link goes)."""
        dest = dest.strip("<>")
        scheme = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*):", dest)
        if scheme:
            return dest if scheme.group(1).lower() in ("http", "https", "mailto") and " " not in dest else None
        path, _, fragment = dest.partition("#")
        if "?" in path:
            return None
        if not path:
            path = posixpath.basename(self.page)
        joined = path.lstrip("/") if path.startswith("/") else posixpath.join(self.base_dir, path)
        norm = posixpath.normpath(joined)
        if norm in (".", "..") or norm.startswith("../") or not re.fullmatch(r"[\w./@+~%=,-]+", norm):
            return None
        kind = self.kind_of(norm)
        if kind is None:
            return None
        suffix = "#" + re.sub(r"[^A-Za-z0-9_.%-]", "", fragment) if fragment else ""
        if image and kind != "tree":
            return f"https://raw.githubusercontent.com/{self.repo}/{self.ref}/{norm}"
        return f"https://github.com/{self.repo}/{'tree' if kind == 'tree' else 'blob'}/{self.ref}/{norm}{suffix}"


def git_kind_of(ref):
    """kind_of for a commit or tag ref of the local clone."""
    def kind_of(path):
        found = git("cat-file", "-t", f"{ref}:{path}", check=False)
        if found.returncode == 0:
            return "tree" if found.stdout.strip() == "tree" else "blob"
        return None if git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False).returncode == 0 else "?"
    return kind_of


def render_inline(line, links, issues_url):
    """Neutralize one line of changelog markdown: absolute links, no HTML, no mention, issue refs linked."""
    stash = []

    def keep(text):
        stash.append(text)
        return f"\0{len(stash) - 1}\0"

    line = line.replace("\0", "")
    line = re.sub(r"(`+)(.+?)\1", lambda m: keep(m.group(0)), line)

    def link(match):
        bang, text, dest, title = match.groups()
        url = links.resolve(dest, image=bool(bang))
        return keep(f"{bang}[{text}]({url}{title})") if url else text

    line = LINK.sub(link, line)
    line = re.sub(r"<(https?://[^\s<>]+)>", lambda m: keep(m.group(0)), line)
    line = re.sub(r"<(?=[A-Za-z/!?])", "&lt;", line)
    line = re.sub(r"@(?=[A-Za-z0-9])", "@" + ZWSP, line)
    line = re.sub(r"(?i)\bGH-(?=\d)", "GH-" + ZWSP, line)
    line = re.sub(r"([\w.-]+/[\w.-]+)#(?=\d)", lambda m: m.group(1) + "#" + ZWSP, line)
    line = re.sub(r"(?<![\w&/#\\])#(\d+)\b", lambda m: keep(f"[#{m.group(1)}]({issues_url}/{m.group(1)})"), line)
    while "\0" in line:
        line = re.sub(r"\0(\d+)\0", lambda m: stash[int(m.group(1))], line)
    return line


def render_changelog(lines, links, issues_url, shift):
    """Changelog lines for a release body: headings moved down by shift levels (at most h6), links
    absolute, text neutralized. Fenced code stays as it is. Everything else is upstream's wording."""
    out, fence = [], None
    for line in lines:
        line = line.replace("\0", "")
        if fence:
            if closes_fence(line, fence):
                fence = None
            out.append(line)
            continue
        if FENCE.match(line):
            fence = FENCE.match(line).group(1)
            out.append(line)
            continue
        heading = re.match(r"^(#{1,6})([ \t].*)$", line)
        if heading:
            line = "#" * min(6, len(heading.group(1)) + shift) + heading.group(2)
        out.append(render_inline(line, links, issues_url))
    return out


def limit_lines(lines, budget, more):
    """At most about budget characters, cut where a bullet, heading or paragraph starts (never inside
    a code block), with the 'more' line added when something was left out."""
    out, size, fence = [], 0, None
    for line in lines:
        start = (not line.strip()) or re.match(r"^(\s*[-*+] |#{1,6} |\d+\. )", line)
        if size > budget and fence is None and start:
            return out + ["", more]
        if fence:
            if closes_fence(line, fence):
                fence = None
        elif FENCE.match(line):
            fence = FENCE.match(line).group(1)
        out.append(line)
        size += len(line) + 1
    return out


def fallback_commits(upstream_repo, version, previous_tag):
    """Lines for when the changelog has no entry: upstream's commits since the previous release."""
    site = f"https://github.com/{upstream_repo}"
    lines = [f"Upstream's changelog has no entry for {version}, so this is the list of its commits. "
             f"See also [upstream's release notes for v{version}]({site}/releases/tag/v{version})."]
    if not previous_tag:
        return lines
    compare = f"{site}/compare/{previous_tag}...v{version}"
    new, old = ensure_tag(site, f"v{version}"), ensure_tag(site, previous_tag)
    lines += ["", f"Commits since {previous_tag} ([compare]({compare})):", ""]
    if new and old and is_ancestor(old, new):
        entries, total = commit_entries(f"{old}..{new}")
        lines += commit_bullets(entries, total, f"{site}/commit", compare) if entries else ["No new commits."]
    else:
        lines.append(f"The list could not be made here. See the [comparison]({compare}).")
    return lines


def whats_new_release(upstream_repo, version, upstream_sha, previous_release, previous_tag):
    """The "What's new" section of a release build: upstream's changelog at the built commit. Versions
    skipped since the previous release build are included, newest first."""
    site = f"https://github.com/{upstream_repo}"
    shown = git("show", f"{upstream_sha}:{CHANGELOG_PATH}", check=False)
    wanted = {}
    for found, lines in changelog_sections(shown.stdout) if shown.returncode == 0 else []:
        if found in wanted or version_key(found) > version_key(version) or not trim_blank(lines):
            continue
        if found == version or (previous_release and version_key(found) > version_key(previous_release)):
            wanted[found] = trim_blank(lines)
    if version not in wanted:
        return "\n".join(["## What's new", ""] + fallback_commits(upstream_repo, version, previous_tag)) + "\n"
    ordered = sorted(wanted, key=version_key, reverse=True)
    many = len(ordered) > 1
    lines = []
    for found in ordered:
        tag = f"v{found}"
        ensure_tag(site, tag)
        lines += ([f"### {found}", ""] if many else []) + render_changelog(
            wanted[found], LinkContext(upstream_repo, tag, git_kind_of(f"refs/upstream/tags/{tag}")),
            f"{site}/issues", 1 if many else 0) + [""]
    changelog_url = f"{site}/blob/v{version}/{CHANGELOG_PATH}"
    notes = ", ".join(f"[v{found}]({site}/releases/tag/v{found})" for found in ordered)
    out = ["## What's new", "", f"From [upstream's changelog]({changelog_url}). Upstream's release notes: {notes}.", ""]
    out += limit_lines(trim_blank(lines), WHATS_NEW_BUDGET - 12000,
                       f"_The list continues in [upstream's changelog]({changelog_url})._")
    return "\n".join(out) + "\n"


def whats_new_main(upstream_repo, upstream_sha, upstream_tag, previous):
    """The "What's new" section of a pre-release: upstream commits since the newest earlier pre-release,
    or since the latest upstream release."""
    site = f"https://github.com/{upstream_repo}"
    release_commit = ensure_tag(site, upstream_tag)
    if previous and release_commit and ensure_commit(site, previous) and is_ancestor(previous, release_commit):
        previous = ""  # nothing since the release: count from the release
    since = previous or release_commit
    label = "the previous pre-release" if previous else f"upstream release {upstream_tag}"
    compare = f"{site}/compare/{previous or upstream_tag}...{upstream_sha}"
    out = ["## What's new", "", f"Upstream commits since {label} ([compare]({compare})):", ""]
    if not (since and ensure_commit(site, since) and ensure_commit(site, upstream_sha) and is_ancestor(since, upstream_sha)):
        out.append(f"The list could not be made here. See the [comparison]({compare}).")
    else:
        entries, total = commit_entries(f"{since}..{upstream_sha}")
        out += commit_bullets(entries, total, f"{site}/commit", compare) or ["No new upstream commits."]
    return "\n".join(out) + "\n"


def whats_new_text(kind, upstream_repo, version, upstream_sha, upstream_tag, previous="", previous_release="",
                   previous_tag=""):
    """The "What's new" section for the notes and the run summary. It never fails the run: when it
    cannot be made it says where to look instead."""
    try:
        if kind == "main":
            return whats_new_main(upstream_repo, upstream_sha, upstream_tag, previous)
        return whats_new_release(upstream_repo, version, upstream_sha, previous_release, previous_tag)
    except (PlanError, ValueError, OSError) as error:
        print(f"warning: the list of changes could not be made: {clean_text(str(error), 300)}", file=sys.stderr)
        return "## What's new\n\nThe list of changes could not be made. See the links below.\n"


def parser():
    top = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = top.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan", help="decide what to build")
    plan.add_argument("--event", required=True, choices=["schedule", "workflow_dispatch"])
    plan.add_argument("--ref", required=True)
    plan.add_argument("--version", default="", help="release: this upstream release instead of the latest")
    plan.add_argument("--dry-run", action="store_true")
    plan.add_argument("--run-id", type=int, default=None)
    plan.add_argument("--workflow-file", default="release.yml")
    notes = sub.add_parser("notes", help="the final tag and the release notes")
    for name in ("version", "upstream-sha", "upstream-tag", "app-sha", "min-os-intel", "min-os-arm", "output"):
        notes.add_argument(f"--{name}", required=True)
    for command in (plan, notes):
        command.add_argument("--kind", required=True, choices=["release", "main"])
        command.add_argument("--repo", required=True)
        command.add_argument("--upstream-repo", default="orion2re/orion2re")
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        {"plan": cmd_plan, "notes": cmd_notes}[args.command](args)
    except PlanError as error:
        print(f"::error::{error}" if os.environ.get("GITHUB_ACTIONS") else f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
