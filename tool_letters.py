#!/usr/bin/env python3
"""
Tool Letters generator for galaxyproject/tools-iuc.

Compares the repository at two dates and writes a Markdown draft with
new tools, version updates grouped by suite, breaking-change candidates,
wrapper-only fixes, removals, and contributors and reviewers from GitHub.

Usage:
  export GITHUB_TOKEN=<your token>
  python tool_letters.py --repo /path/to/tools-iuc \
      --start 2026-11-01 --end 2026-12-01 -o 2026-11.md

  Without a token (git author names only, no handles or reviewers):
  python tool_letters.py --repo /path/to/tools-iuc \
      --start 2026-11-01 --end 2026-12-01 -o 2026-11.md --no-github
"""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import PurePosixPath

import yaml

IUC_TOOL_PAGE = "https://iuc.galaxyproject.org/tools/{owner}/{repo}/{tool_id}/"
GITHUB_SOURCE = "https://github.com/galaxyproject/tools-iuc/blob/main/{path}"
LINK_SYMBOL = "🔗"
TOKEN_RE = re.compile(r"@[A-Za-z0-9_]+@")
GIT_BOTS = ("bot", "planemo", "github-actions", "dependabot")


# ---------- git helpers ----------
def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args],
                          capture_output=True, text=True, check=True).stdout


def commit_before(repo, day, branch):
    rev = git(repo, "rev-list", "-1", f"--before={day}", branch).strip()
    if not rev:
        raise SystemExit(f"No commit found before {day} on {branch} "
                         "(shallow clone? run: git fetch --unshallow)")
    return rev


def show(repo, rev, path):
    try:
        return git(repo, "show", f"{rev}:{path}")
    except subprocess.CalledProcessError:
        return None


def files_at(repo, rev):
    return git(repo, "ls-tree", "-r", "--name-only", rev, "tools/").splitlines()


# ---------- repository structure ----------
def shed_dirs(files):
    """Directories that contain a .shed.yml (one ToolShed repository or suite each)."""
    return {str(PurePosixPath(f).parent) for f in files if f.endswith(".shed.yml")}


def owner_dir(path, dirs):
    """Nearest ancestor directory that has a .shed.yml."""
    p = PurePosixPath(path).parent
    while str(p) not in ("", "."):
        if str(p) in dirs:
            return str(p)
        p = p.parent
    return None


def xml_paths(files, dirs, d):
    return [f for f in files
            if f.endswith(".xml") and "/test-data/" not in f
            and owner_dir(f, dirs) == d]


def load_shed(repo, rev, d):
    try:
        return yaml.safe_load(show(repo, rev, f"{d}/.shed.yml") or "") or {}
    except yaml.YAMLError:
        return {}


def toolshed_repo(shed, tool_id, d):
    """ToolShed repository name, including suites that use auto_tool_repositories."""
    auto = shed.get("auto_tool_repositories")
    if isinstance(auto, dict) and auto.get("name_template"):
        return re.sub(r"\{\{\s*tool_id\s*\}\}", tool_id, auto["name_template"])
    return shed.get("name", PurePosixPath(d).name)


# ---------- XML parsing ----------
def walk(elem, skip=("tests", "test")):
    """Yield all descendants, skipping test sections (their <param>s are test inputs)."""
    for child in elem:
        if child.tag in skip:
            continue
        yield child
        yield from walk(child, skip)


def param_default(el):
    ptype = el.get("type")
    if ptype == "select":
        for opt in el.iter("option"):
            if opt.get("selected", "").lower() in ("true", "yes"):
                return opt.get("value")
        return None
    if ptype == "boolean":
        return "true" if el.get("checked", "").lower() in ("true", "yes") else "false"
    return el.get("value")


def snapshot(repo, rev, paths):
    """Tools, parameters (with defaults), outputs and requirements for one
    .shed.yml directory at a given revision. Macros are included because
    every XML file in the directory is scanned."""
    tokens, tools = {}, {}
    params, outputs, reqs = defaultdict(set), set(), {}

    for path in paths:
        text = show(repo, rev, path)
        if not text:
            continue
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            continue
        for tok in root.iter("token"):
            if tok.get("name"):
                tokens[tok.get("name")] = (tok.text or "").strip()
        if root.tag == "tool" and root.get("id"):
            desc = root.find("description")
            tools[root.get("id")] = {
                "version": root.get("version", ""),
                "name": root.get("name") or root.get("id"),
                "description": (desc.text or "").strip() if desc is not None else "",
                "path": path,
            }
        for el in walk(root):
            if el.tag == "param":
                name = el.get("name") or el.get("argument", "").lstrip("-").replace("-", "_")
                if name:
                    params[name].add(param_default(el))
            elif el.tag in ("data", "collection") and el.get("name"):
                outputs.add(el.get("name"))
            elif el.tag == "requirement" and el.get("type", "package") == "package":
                reqs[(el.text or "").strip()] = el.get("version", "")

    def resolve(v):
        if v is None:
            return None
        for _ in range(5):  # tokens may reference other tokens
            new = TOKEN_RE.sub(lambda m: tokens.get(m.group(0), m.group(0)), v)
            if new == v:
                break
            v = new
        return v

    return {
        "tools": {tid: {**t, "version": resolve(t["version"]), "name": resolve(t["name"]),
                        "description": resolve(t["description"])}
                  for tid, t in tools.items()},
        "params": {n: {resolve(x) for x in ds} for n, ds in params.items()},
        "outputs": outputs,
        "reqs": {resolve(n): resolve(v) for n, v in reqs.items() if n},
    }


# ---------- change detection ----------
def split_version(v):
    upstream, _, suffix = v.partition("+galaxy")
    return upstream, suffix


def major(v):
    m = re.match(r"\d+", v or "")
    return m.group(0) if m else None


def fmt(values):
    vals = sorted(str(x) for x in values if x is not None)
    return ", ".join(vals) if vals else "none"


def code_list(names):
    return ", ".join(f"`{n}`" for n in names)


def short_list(names, limit=3):
    names = list(names)
    if len(names) <= limit:
        return ", ".join(names)
    return ", ".join(names[:limit]) + f" and {len(names) - limit} more"


def describe_changes(old, new, main_versions=None):
    """Return (changes, breaking). Changes are table entries, with breaking
    ones marked by a warning sign; breaking holds short phrases for the
    Breaking changes section."""
    changes, breaking = [], []

    def flag(text, short):
        changes.append(f"{text} ⚠️")
        breaking.append(short)

    for name in sorted(set(old["reqs"]) | set(new["reqs"])):
        a, b = old["reqs"].get(name), new["reqs"].get(name)
        if a == b or (a, b) == main_versions:  # main version is already in Old/New
            continue
        if a is None:
            changes.append(f"Added dependency {name} {b}")
        elif b is None:
            changes.append(f"Removed dependency {name}")
        else:
            changes.append(f"{name} {a} → {b}")

    added = sorted(set(new["params"]) - set(old["params"]))
    removed = sorted(set(old["params"]) - set(new["params"]))
    if added:
        changes.append("New options: " + code_list(added))
    if removed:
        flag("Removed options: " + code_list(removed), "removed options " + code_list(removed))

    for name in sorted(set(old["params"]) & set(new["params"])):
        a, b = old["params"][name], new["params"][name]
        if a != b:
            flag(f"Default of `{name}`: {fmt(a)} → {fmt(b)}",
                 f"default of `{name}` changed {fmt(a)} → {fmt(b)}")

    out_added = sorted(new["outputs"] - old["outputs"])
    out_removed = sorted(old["outputs"] - new["outputs"])
    if out_added:
        changes.append("New outputs: " + code_list(out_added))
    if out_removed:
        flag("Removed outputs: " + code_list(out_removed),
             "removed outputs " + code_list(out_removed))

    return changes, breaking


# ---------- links ----------
def tool_link(owner, repo_name, tool_id, xml_path, check):
    """IUC tool page URL, or the GitHub source if the page is not live yet."""
    url = IUC_TOOL_PAGE.format(owner=owner, repo=repo_name, tool_id=tool_id)
    if not check:
        return url
    try:
        req = urllib.request.Request(url, method="HEAD",
                                     headers={"User-Agent": "tool-letters"})
        with urllib.request.urlopen(req, timeout=15) as r:
            if r.status < 400:
                return url
    except (urllib.error.URLError, TimeoutError):
        pass
    return GITHUB_SOURCE.format(path=xml_path)


# ---------- GitHub API ----------
class GitHub:
    def __init__(self, token, repo):
        self.repo = repo
        self.headers = {"Accept": "application/vnd.github+json",
                        "Authorization": f"Bearer {token}",
                        "User-Agent": "tool-letters"}
        self._names = {}

    def get(self, path, params=None, optional=False):
        url = f"https://api.github.com{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers=self.headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as err:
            if optional and err.code == 404:
                return None
            body = err.read().decode(errors="replace")[:300]
            raise SystemExit(f"GitHub API error {err.code} for {path}: {body}")
        except urllib.error.URLError as err:
            raise SystemExit(f"Could not reach GitHub API ({err.reason})")

    def paged(self, path, params=None, key=None):
        page = 1
        while True:
            data = self.get(path, {**(params or {}), "per_page": 100, "page": page})
            items = data[key] if key else data
            yield from items
            if len(items) < 100:
                break
            page += 1

    def check(self):
        """Fail early with a clear message if the token does not work."""
        core = self.get("/rate_limit")["resources"]["core"]
        print(f"GitHub API OK: {core['remaining']} of {core['limit']} requests left",
              file=sys.stderr)

    def display(self, login):
        """'Jane Doe (@janedoe)' with the handle linked to the GitHub profile."""
        if login not in self._names:
            user = self.get(f"/users/{login}", optional=True) or {}
            self._names[login] = user.get("name")
        handle = f"[@{login}](https://github.com/{login})"
        name = self._names[login]
        return f"{name} ({handle})" if name else handle


def is_bot(user):
    login = (user or {}).get("login", "").lower()
    return ((user or {}).get("type") == "Bot" or login.endswith("[bot]")
            or login.endswith("-bot") or "autoupdate" in login)


def github_activity(gh, start, end, all_dirs):
    """Per author: set of .shed.yml directories touched by their merged PRs.
    Per reviewer: number of PRs they reviewed or merged (not their own)."""
    last_day = date.fromisoformat(end) - timedelta(days=1)
    query = f"repo:{gh.repo} is:pr is:merged merged:{start}..{last_day.isoformat()}"
    authors, reviewers = defaultdict(set), Counter()

    items = list(gh.paged("/search/issues", {"q": query}, key="items"))
    print(f"Found {len(items)} merged PRs ({query})", file=sys.stderr)
    if not items:
        print("Warning: no merged PRs found; check --start/--end and --github-repo",
              file=sys.stderr)

    for i, item in enumerate(items, 1):
        n, author = item["number"], item["user"]
        print(f"  [{i}/{len(items)}] PR #{n}", file=sys.stderr)

        files = gh.paged(f"/repos/{gh.repo}/pulls/{n}/files")
        dirs = {owner_dir(f["filename"], all_dirs) for f in files}
        if not is_bot(author):
            authors[author["login"]] |= dirs

        helpers = {r["user"]["login"]
                   for r in gh.paged(f"/repos/{gh.repo}/pulls/{n}/reviews")
                   if r.get("user") and not is_bot(r["user"])}
        merged_by = gh.get(f"/repos/{gh.repo}/pulls/{n}").get("merged_by")
        if merged_by and not is_bot(merged_by):
            helpers.add(merged_by["login"])
        helpers.discard(author["login"])
        for login in helpers:
            reviewers[login] += 1

    return authors, reviewers


def contribution_text(dirs, activity):
    added, updated, improved = [], [], []
    for d in dirs:
        if d is None:
            continue
        info = activity.get(d, {})
        added += info.get("added", [])
        if info.get("updated"):
            updated.append(info["updated"])
        if not info.get("added") and not info.get("updated"):
            improved.append(PurePosixPath(d).name)
    parts = []
    if added:
        parts.append("added " + short_list(sorted(set(added)), 5))
    if updated:
        parts.append("updated " + short_list(sorted(set(updated)), 5))
    if improved:
        parts.append("improved " + short_list(sorted(set(improved)), 5))
    return "; ".join(parts) or "repository maintenance"


def git_contributors(repo, start, end):
    authors = git(repo, "log", "--no-merges", "--format=%an", f"{start}..{end}", "--", "tools/")
    return sorted({a for a in authors.splitlines()
                   if not any(b in a.lower() for b in GIT_BOTS)})


# ---------- main ----------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True, help="Path to a local tools-iuc clone")
    ap.add_argument("--start", required=True, help="YYYY-MM-DD (inclusive)")
    ap.add_argument("--end", required=True, help="YYYY-MM-DD (exclusive)")
    ap.add_argument("--branch", default="origin/main")
    ap.add_argument("--github-repo", default="galaxyproject/tools-iuc")
    ap.add_argument("--no-link-check", action="store_true",
                    help="Do not check that IUC tool pages exist")
    ap.add_argument("--no-github", action="store_true",
                    help="Skip the GitHub API; list git author names only")
    ap.add_argument("-o", "--output", default="tool_letter.md")
    a = ap.parse_args()

    # Check the token before the slow repository scan, so errors show up at once
    gh = None
    if not a.no_github:
        token = os.environ.get("GITHUB_TOKEN")
        if not token:
            raise SystemExit("GITHUB_TOKEN is not set. Run: export GITHUB_TOKEN=<your token>\n"
                             "or use --no-github to list git author names only.")
        gh = GitHub(token, a.github_repo)
        gh.check()

    start = commit_before(a.repo, a.start, a.branch)
    end = commit_before(a.repo, a.end, a.branch)
    start_files, end_files = files_at(a.repo, start), files_at(a.repo, end)
    start_dirs, end_dirs = shed_dirs(start_files), shed_dirs(end_files)
    all_dirs = start_dirs | end_dirs

    changed = git(a.repo, "diff", "--name-only", start, end, "--", "tools/").splitlines()
    touched = {owner_dir(f, all_dirs) for f in changed} - {None}
    print(f"Scanning {len(touched)} changed tool directories", file=sys.stderr)

    new_entries, updates, wrapper_fixes = [], [], []
    activity = {}  # dir -> what happened there, used for contributor summaries
    removed = sorted(start_dirs - end_dirs)

    for d in sorted(touched):
        if d not in end_dirs:
            continue
        shed = load_shed(a.repo, end, d)
        snap_end = snapshot(a.repo, end, xml_paths(end_files, end_dirs, d))
        tools_end = snap_end["tools"]
        if not tools_end:
            continue
        suite_name = PurePosixPath(d).name
        display = next(iter(tools_end.values()))["name"] if len(tools_end) == 1 else suite_name
        info = activity.setdefault(d, {"added": [], "updated": None})

        snap_start = None
        if d in start_dirs:
            snap_start = snapshot(a.repo, start, xml_paths(start_files, start_dirs, d))
            added_ids = sorted(set(tools_end) - set(snap_start["tools"]))
        else:
            added_ids = sorted(tools_end)

        # New tools: whole new repositories, or new tools inside an existing suite
        if added_ids:
            owner = shed.get("owner", "iuc")
            tools = []
            for tid in added_ids:
                url = tool_link(owner, toolshed_repo(shed, tid, d), tid,
                                tools_end[tid]["path"], not a.no_link_check)
                tools.append({"name": tools_end[tid]["name"], "url": url,
                              "desc": tools_end[tid]["description"]})
            single = len(added_ids) == 1
            first = tools_end[added_ids[0]]
            desc = (shed.get("description") or "").strip() if snap_start is None else ""
            new_entries.append({
                "category": (shed.get("categories") or ["Other"])[0],
                "title": first["name"] if single else suite_name,
                "note": f"new in the {suite_name} suite" if snap_start else "",
                "upstream": shed.get("homepage_url"),
                "desc": desc or (first["description"] if single else ""),
                "tools": tools,
            })
            info["added"] = [t["name"] for t in tools]

        if snap_start is None:
            continue

        # Version changes, grouped per suite
        changed_tools = {}
        for tid, t in tools_end.items():
            old = snap_start["tools"].get(tid)
            if old and old["version"] != t["version"]:
                changed_tools[tid] = (old["version"], t["version"])
        if not changed_tools:
            continue
        info["updated"] = display

        group = {"display": display, "tool_ids": sorted(changed_tools)}
        upstream_pairs = [(split_version(o)[0], split_version(n)[0])
                          for o, n in changed_tools.values()]
        upstream_pairs = [p for p in upstream_pairs if p[0] != p[1]]

        if upstream_pairs:
            us, ue = Counter(upstream_pairs).most_common(1)[0][0]
            changes, breaking = describe_changes(snap_start, snap_end, (us, ue))
            if major(us) != major(ue):
                breaking.insert(0, "major upstream version")
            updates.append({**group, "old": us, "new": ue,
                            "changes": changes, "breaking": breaking})
        else:
            vo, vn = Counter(changed_tools.values()).most_common(1)[0][0]
            changes, breaking = describe_changes(snap_start, snap_end)
            wrapper_fixes.append({**group, "old": vo, "new": vn,
                                  "changes": changes, "breaking": breaking})

    # Contributors and reviewers
    if gh is None:
        people = {"authors": [(n, None) for n in git_contributors(a.repo, start, end)],
                  "reviewers": None}
    else:
        authors, reviewers = github_activity(gh, a.start, a.end, all_dirs)
        people = {
            "authors": [(gh.display(login), contribution_text(dirs, activity))
                        for login, dirs in sorted(authors.items(), key=lambda x: x[0].lower())],
            "reviewers": [(gh.display(login), count)
                          for login, count in sorted(reviewers.items(),
                                                     key=lambda x: (-x[1], x[0].lower()))],
        }

    write_markdown(a, new_entries, updates, wrapper_fixes, removed, people)


# ---------- output ----------
def cell(text):
    return text.replace("|", "\\|")


def label(group):
    n = len(group["tool_ids"])
    return f"{group['display']} ({n} tools)" if n > 1 else group["display"]


def write_markdown(a, new_entries, updates, wrapper_fixes, removed, people):
    month = date.fromisoformat(a.start).strftime("%B %Y")
    n_new = sum(len(e["tools"]) for e in new_entries)
    n_upd = sum(len(g["tool_ids"]) for g in updates)
    n_fix = sum(len(g["tool_ids"]) for g in wrapper_fixes)

    out = [f"# 🧰 IUC Tool Letters: {month}\n",
           f"**{n_new} new tools · {n_upd} tools updated · {n_fix} wrapper fixes · "
           f"{len(people['authors'])} contributors**\n",
           "## ✨ Spotlight\n_TODO: editor picks 1 or 2 tools_\n",
           "## 🆕 New tools\n"]

    by_cat = defaultdict(list)
    for e in new_entries:
        by_cat[e["category"]].append(e)
    for cat in sorted(by_cat):
        out.append(f"### {cat}")
        for e in by_cat[cat]:
            title = f"[{e['title']}]({e['upstream']})" if e["upstream"] else f"**{e['title']}**"
            line = f"- {title}"
            if e["note"]:
                line += f" ({e['note']})"
            if e["desc"]:
                line += f": {e['desc']}"
            if len(e["tools"]) == 1:
                out.append(f"{line} [{LINK_SYMBOL}]({e['tools'][0]['url']})")
            else:
                # Suites: one sub-bullet per tool, each with its own link
                out.append(line)
                for t in e["tools"]:
                    sub = f"    - {t['name']}"
                    if t["desc"]:
                        sub += f": {t['desc']}"
                    out.append(f"{sub} [{LINK_SYMBOL}]({t['url']})")
        out.append("")
    if not new_entries:
        out.append("_No new tools this month._\n")

    out.append("## ⬆️ Version updates\n")
    detailed = sorted((g for g in updates if g["changes"]), key=lambda g: g["display"].lower())
    bump_only = sorted((g for g in updates if not g["changes"]), key=lambda g: g["display"].lower())
    if detailed:
        out.append("| Tool | Old | New | Changes |")
        out.append("|---|---|---|---|")
        for g in detailed:
            changes = "<br>".join(cell(c) for c in g["changes"])
            out.append(f"| {cell(label(g))} | {g['old']} | {g['new']} | {changes} |")
        out.append("")
    if bump_only:
        items = []
        for g in bump_only:
            warn = " ⚠️" if g["breaking"] else ""
            items.append(f"{label(g)} {g['old']} → {g['new']}{warn}")
        out.append("**Also updated (version bump only):** " + " · ".join(items) + "\n")
    if not updates:
        out.append("_No version updates this month._\n")

    out.append("## ⚠️ Breaking changes\n")
    flagged = sorted((g for g in updates + wrapper_fixes if g["breaking"]),
                     key=lambda g: g["display"].lower())
    if flagged:
        out.append("_Detected automatically. Editor: please confirm before publishing._\n")
        for g in flagged:
            tools = f" ({short_list(g['tool_ids'])})" if len(g["tool_ids"]) > 1 else ""
            out.append(f"- **{g['display']}** {g['old']} → {g['new']}{tools}: "
                       + "; ".join(g["breaking"]))
        out.append("")
    else:
        out.append("_None detected this month._\n")

    out.append('<details markdown="1">')
    out.append(f"<summary>🔧 Wrapper-only fixes ({n_fix})</summary>\n")
    for g in sorted(wrapper_fixes, key=lambda g: g["display"].lower()):
        detail = f": {'; '.join(g['changes'])}" if g["changes"] else ""
        out.append(f"- {label(g)} {g['old']} → {g['new']}{detail}")
    out.append("\n</details>\n")

    if removed:
        out.append("## 🗑️ Removed\n")
        out += [f"- {PurePosixPath(d).name}" for d in removed]
        out.append("")

    out.append("## 👋 This month's contributors\n")
    for who, what in people["authors"]:
        out.append(f"- {who}: {what}" if what else f"- {who}")
    if people["reviewers"]:
        out.append("\n### 🔍 Reviewers\n")
        for who, count in people["reviewers"]:
            out.append(f"- {who}: reviewed {count} PR{'s' if count != 1 else ''}")

    with open(a.output, "w") as fh:
        fh.write("\n".join(out) + "\n")
    print(f"Wrote {a.output}", file=sys.stderr)


if __name__ == "__main__":
    main()