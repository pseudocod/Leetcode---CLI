#!/usr/bin/env python3
"""lc - a tiny LeetCode CLI.

    lc login                 save your LeetCode session cookies
    lc pick <id|slug|url|daily>
                             fetch a problem, write it as a .py file, open it in VS Code
    lc test <id|file> [-i FILE]
                             run against the example tests (or your own input file)
    lc submit <id|file> [--no-push]
                             submit; if accepted and the folder is bound, commit + push
    lc bind <owner/repo|url> [--create] [--public]
                             bind this folder to a GitHub repo (auto-push on accept)
    lc unbind                stop auto-pushing (keeps the git remote)
    lc push [id|file]        commit + push manually

Stdlib only. Works with Python 3.8+.
"""
from __future__ import annotations

import argparse
import getpass
import html
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

BASE = "https://leetcode.com"
ROOT = Path(os.path.realpath(__file__)).parent  # the workspace this tool lives in
PROBLEMS_DIR = ROOT / "problems"
WORKSPACE_CFG = ROOT / ".lc.json"  # committed: lang, auto_push
CRED_FILE = Path.home() / ".config" / "lc" / "credentials.json"  # never committed
CACHE_FILE = Path.home() / ".cache" / "lc" / "problems.json"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

CODE_START = "# @lc code=start"
CODE_END = "# @lc code=end"


# --------------------------------------------------------------------------- utils
class C:
    on = sys.stdout.isatty()
    @staticmethod
    def _w(code, s):
        return f"\033[{code}m{s}\033[0m" if C.on else s
    g = staticmethod(lambda s: C._w("32", s))
    r = staticmethod(lambda s: C._w("31", s))
    y = staticmethod(lambda s: C._w("33", s))
    b = staticmethod(lambda s: C._w("1", s))
    d = staticmethod(lambda s: C._w("2", s))


def die(msg: str, code: int = 1):
    print(C.r("error: ") + msg, file=sys.stderr)
    sys.exit(code)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path: Path, data, private: bool = False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")
    if private:
        os.chmod(path, 0o600)


def ws_cfg() -> dict:
    cfg = {"lang": "python3", "auto_push": False}
    cfg.update(load_json(WORKSPACE_CFG, {}))
    return cfg


def creds() -> dict:
    c = load_json(CRED_FILE, {})
    session = os.environ.get("LEETCODE_SESSION") or c.get("LEETCODE_SESSION")
    csrf = os.environ.get("LEETCODE_CSRFTOKEN") or c.get("csrftoken")
    return {"LEETCODE_SESSION": session, "csrftoken": csrf} if session and csrf else {}


# ---------------------------------------------------------------------------- http
def request(method: str, path: str, body=None, referer: str = BASE, auth: bool = True):
    headers = {
        "User-Agent": UA,
        "Referer": referer,
        "Origin": BASE,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if auth:
        c = creds()
        if c:
            headers["Cookie"] = f"LEETCODE_SESSION={c['LEETCODE_SESSION']}; csrftoken={c['csrftoken']}"
            headers["x-csrftoken"] = c["csrftoken"]
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 3:  # rate limited: back off and retry
                time.sleep(2 * (attempt + 1))
                continue
            text = e.read().decode(errors="replace")[:300]
            if "Just a moment" in text:
                die(f"Cloudflare blocked the request to {path}. Try again in a bit, or refresh "
                    "your cookies with `lc login` (also copy them right after browsing leetcode.com).")
            if e.code in (401, 403):
                die(f"LeetCode said {e.code}. Your session is probably missing or expired - run `lc login`.\n{text}")
            die(f"HTTP {e.code} on {path}: {text}")
        except urllib.error.URLError as e:
            die(f"network error: {e.reason}")


def graphql(query: str, variables: dict, referer: str = BASE, auth: bool = True) -> dict:
    res = request("POST", "/graphql/", {"query": query, "variables": variables}, referer, auth)
    if res.get("errors"):
        die("GraphQL error: " + "; ".join(e.get("message", "?") for e in res["errors"]))
    return res["data"]


# ---------------------------------------------------------------- problem lookup
Q_QUESTION = """
query q($titleSlug: String!) {
  question(titleSlug: $titleSlug) {
    questionId questionFrontendId title titleSlug content difficulty isPaidOnly
    exampleTestcaseList
    topicTags { name }
    codeSnippets { langSlug code }
  }
}"""
Q_DAILY = "query { activeDailyCodingChallengeQuestion { question { titleSlug } } }"
Q_USER = "query { userStatus { isSignedIn username } }"


Q_SEARCH = """
query q($filters: QuestionListFilterInput) {
  questionList(categorySlug: "", limit: 50, skip: 0, filters: $filters) {
    data { questionFrontendId titleSlug }
  }
}"""


def slug_for_id(fid: str) -> str | None:
    """frontend id -> slug, via GraphQL search (cached locally)."""
    cache = load_json(CACHE_FILE, {})
    if fid in cache:
        return cache[fid]
    rows = graphql(Q_SEARCH, {"filters": {"searchKeywords": fid}}, auth=False)["questionList"]["data"]
    for r in rows:
        cache[str(r["questionFrontendId"])] = r["titleSlug"]
    save_json(CACHE_FILE, cache)
    return cache.get(fid)


def resolve_slug(arg: str) -> str:
    arg = arg.strip()
    m = re.search(r"leetcode\.com/problems/([\w-]+)", arg)
    if m:
        return m.group(1)
    if arg.lower() == "daily":
        return graphql(Q_DAILY, {}, auth=False)["activeDailyCodingChallengeQuestion"]["question"]["titleSlug"]
    if arg.isdigit():
        key = str(int(arg))
        slug = slug_for_id(key)
        if not slug:
            die(f"no problem with id {arg}")
        return slug
    return arg.lower()


def fetch_question(slug: str) -> dict:
    q = graphql(Q_QUESTION, {"titleSlug": slug}, referer=f"{BASE}/problems/{slug}/")["question"]
    if not q:
        die(f"problem '{slug}' not found")
    return q


# -------------------------------------------------------------- html -> comment
class _HTMLToText(HTMLParser):
    BLOCK = {"p", "div", "ul", "ol", "pre", "blockquote", "table", "tr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.pre = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in self.BLOCK:
            self.out.append("\n\n" if tag in ("p", "pre", "ul", "ol") else "\n")
        if tag == "pre":
            self.pre += 1
        elif tag == "br":
            self.out.append("\n")
        elif tag == "li":
            self.out.append("\n  - ")
        elif tag == "sup":
            self.out.append("^")
        elif tag == "code" and not self.pre:
            self.out.append("`")
        elif tag == "img":
            self.out.append(f"[image: {a.get('src', '')}]")
        elif tag in ("td", "th"):
            self.out.append(" | ")

    def handle_endtag(self, tag):
        if tag == "pre":
            self.pre = max(0, self.pre - 1)
        if tag == "code" and not self.pre:
            self.out.append("`")
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        data = data.replace(" ", " ")
        if not self.pre:
            data = re.sub(r"\s+", " ", data)
        self.out.append(data)


def html_to_text(content: str, width: int = 86) -> str:
    p = _HTMLToText()
    p.feed(content or "")
    raw = "".join(p.out)
    lines = []
    for line in raw.split("\n"):
        line = line.rstrip()
        if line.strip().startswith("- "):
            line = "  " + line.strip()
        elif not line.startswith("  "):
            line = line.strip()
        if len(line) > width:
            indent = re.match(r"\s*(- )?", line).group(0)
            lines += textwrap.wrap(line, width, subsequent_indent=" " * len(indent),
                                   break_long_words=False, break_on_hyphens=False)
        else:
            lines.append(line)
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ---------------------------------------------------------------- problem files
def snake(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def problem_path(q: dict) -> Path:
    return PROBLEMS_DIR / f"{int(q['questionFrontendId']):04d}_{snake(q['title'])}.py"


def render_file(q: dict, lang: str) -> str:
    snippet = next((s["code"] for s in q["codeSnippets"] or [] if s["langSlug"] == lang), None)
    if snippet is None:
        die(f"no {lang} starter code for this problem")
    tags = ", ".join(t["name"] for t in q["topicTags"] or [])
    desc = html_to_text(q["content"])
    examples = "\n".join(q.get("exampleTestcaseList") or [])
    head = [
        f"# @lc app=leetcode id={q['questionFrontendId']} qid={q['questionId']} slug={q['titleSlug']} lang={lang}",
        "#",
        f"# {q['questionFrontendId']}. {q['title']}  [{q['difficulty']}]",
        f"# {BASE}/problems/{q['titleSlug']}/",
    ]
    if tags:
        head.append(f"# Tags: {tags}")
    head.append("#")
    head += [("# " + l).rstrip() for l in desc.splitlines()]
    body = [
        "",
        "from typing import *  # noqa: F401,F403  (LeetCode pre-imports these)",
        "",
        CODE_START,
        snippet.rstrip(),
        "        ",
        CODE_END,
        "",
    ]
    if examples:
        body += ["", "# @lc testcases=start", *("# " + l for l in examples.splitlines()), "# @lc testcases=end", ""]
    return "\n".join(head + body)


def parse_file(path: Path) -> dict:
    text = path.read_text()
    m = re.search(r"# @lc app=leetcode id=(\S+) qid=(\S+) slug=(\S+) lang=(\S+)", text)
    if not m:
        die(f"{path} has no `# @lc app=leetcode ...` header line")
    i, j = text.find(CODE_START), text.find(CODE_END)
    if i < 0 or j < 0 or j < i:
        die(f"{path} is missing the `{CODE_START}` / `{CODE_END}` markers")
    code = text[i + len(CODE_START):j].strip("\n") + "\n"
    tm = re.search(r"# @lc testcases=start\n(.*?)# @lc testcases=end", text, re.S)
    tests = "\n".join(re.sub(r"^# ?", "", l) for l in tm.group(1).splitlines()) if tm else None
    return {"id": m.group(1), "qid": m.group(2), "slug": m.group(3), "lang": m.group(4),
            "code": code, "tests": tests, "path": path}


def find_file(arg: str | None) -> Path:
    if arg is None:
        files = sorted(PROBLEMS_DIR.glob("*.py"), key=lambda p: p.stat().st_mtime)
        if not files:
            die("no problem files yet - run `lc pick <id>` first")
        return files[-1]  # most recently edited
    p = Path(arg)
    if p.suffix == ".py" and p.exists():
        return p.resolve()
    if arg.isdigit():
        hits = list(PROBLEMS_DIR.glob(f"{int(arg):04d}_*.py"))
    else:
        hits = list(PROBLEMS_DIR.glob(f"*_{snake(resolve_slug(arg))}.py"))
    if not hits:
        die(f"no local file for '{arg}' - run `lc pick {arg}` first")
    return hits[0]


def open_in_editor(path: Path):
    code = shutil.which("code")
    if code:
        # -g file:line jumps to the code section
        line = next((n for n, l in enumerate(path.read_text().splitlines(), 1) if l == CODE_START), 1)
        subprocess.run([code, "-r", str(ROOT), "-g", f"{path}:{line + 1}"])
    else:
        print(C.d("(VS Code `code` command not on PATH - open the file yourself)"))


# ----------------------------------------------------------------- judging
def poll(check_id) -> dict:
    spinner = "|/-\\"
    for n in range(120):
        res = request("GET", f"/submissions/detail/{check_id}/check/")
        if res.get("state") == "SUCCESS":
            if C.on:
                print("\r" + " " * 20 + "\r", end="")
            return res
        if C.on:
            print(f"\r{spinner[n % 4]} judging...", end="", flush=True)
        time.sleep(1)
    die("timed out waiting for the judge")


def need_login():
    if not creds():
        die("not logged in - run `lc login` first")


def show_errors(r: dict) -> bool:
    for key, label in (("full_compile_error", "Compile Error"), ("full_runtime_error", "Runtime Error")):
        if r.get(key):
            print(C.r(C.b(label)))
            print(r[key])
            return True
    if r.get("status_msg") and r["status_msg"] not in ("Accepted",) and not r.get("run_success", True):
        print(C.r(C.b(r["status_msg"])))
        return True
    return False


# ---------------------------------------------------------------- commands
def cmd_login(args):
    print("Log in to leetcode.com in your browser, then open DevTools -> Application ->")
    print("Cookies -> https://leetcode.com and copy these two values.\n")
    session = getpass.getpass("LEETCODE_SESSION: ").strip()
    csrf = getpass.getpass("csrftoken: ").strip()
    if not session or not csrf:
        die("both values are required")
    save_json(CRED_FILE, {"LEETCODE_SESSION": session, "csrftoken": csrf}, private=True)
    st = graphql(Q_USER, {})["userStatus"]
    if st and st.get("isSignedIn"):
        print(C.g(f"Logged in as {st['username']}.") + C.d(f" Saved to {CRED_FILE}"))
    else:
        die("LeetCode did not accept those cookies (not signed in). Try copying them again.")


def cmd_pick(args):
    cfg = ws_cfg()
    lang = args.lang or cfg["lang"]
    q = fetch_question(resolve_slug(args.problem))
    if q.get("isPaidOnly") and not q.get("content"):
        die("this is a premium problem and your session can't see it")
    path = problem_path(q)
    if path.exists() and not args.force:
        print(C.d(f"{path.relative_to(ROOT)} already exists - opening it (use --force to regenerate)"))
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_file(q, lang))
        diff = {"Easy": C.g, "Medium": C.y, "Hard": C.r}.get(q["difficulty"], str)
        print(f"{C.b(q['questionFrontendId'] + '. ' + q['title'])} {diff(q['difficulty'])} -> {path.relative_to(ROOT)}")
    if not args.no_open:
        open_in_editor(path)


def cmd_test(args):
    need_login()
    f = parse_file(find_file(args.problem))
    if args.input:
        data_input = Path(args.input).read_text().strip()
    elif f["tests"]:
        data_input = f["tests"].strip()
    else:
        data_input = "\n".join(fetch_question(f["slug"])["exampleTestcaseList"] or [])
    res = request("POST", f"/problems/{f['slug']}/interpret_solution/",
                  {"lang": f["lang"], "question_id": f["qid"], "typed_code": f["code"], "data_input": data_input},
                  referer=f"{BASE}/problems/{f['slug']}/")
    if "interpret_id" not in res:
        die(f"unexpected response: {res}")
    r = poll(res["interpret_id"])
    print(C.b(f"{f['path'].name}"))
    if show_errors(r):
        return 1

    got, exp = r.get("code_answer") or [], r.get("expected_code_answer") or []
    stdout = r.get("std_output_list") or []
    lines = data_input.splitlines()
    n_cases = max(len(got), len(exp))
    per = max(1, len(lines) // n_cases) if n_cases else 1
    ok_all = True
    for i in range(n_cases):
        g = got[i] if i < len(got) else "?"
        e = exp[i] if i < len(exp) else "?"
        ok = g == e
        ok_all &= ok
        print(f"\n{C.g('PASS') if ok else C.r('FAIL')}  case {i + 1}")
        print(C.d("  input:    ") + " | ".join(lines[i * per:(i + 1) * per]))
        print(C.d("  output:   ") + g)
        print(C.d("  expected: ") + e)
        if i < len(stdout) and stdout[i].strip():
            print(C.d("  stdout:   ") + stdout[i].rstrip().replace("\n", "\n            "))
    print()
    print(C.g(C.b("All example tests passed.")) if ok_all else C.r(C.b("Some tests failed.")),
          C.d(f"runtime {r.get('status_runtime', '?')}"))
    return 0 if ok_all else 1


def cmd_submit(args):
    need_login()
    f = parse_file(find_file(args.problem))
    res = request("POST", f"/problems/{f['slug']}/submit/",
                  {"lang": f["lang"], "question_id": f["qid"], "typed_code": f["code"]},
                  referer=f"{BASE}/problems/{f['slug']}/")
    if "submission_id" not in res:
        die(f"unexpected response: {res}")
    r = poll(res["submission_id"])
    print(C.b(f["path"].name))
    status = r.get("status_msg", "?")
    if status == "Accepted":
        rt = f"{r.get('status_runtime')} (beats {r.get('runtime_percentile') or 0:.1f}%)"
        mem = f"{r.get('status_memory')} (beats {r.get('memory_percentile') or 0:.1f}%)"
        print(C.g(C.b("Accepted")), f"{r.get('total_correct')}/{r.get('total_testcases')} tests")
        print(f"  runtime: {rt}\n  memory:  {mem}")
        print(C.d(f"  {BASE}/submissions/detail/{res['submission_id']}/"))
        if ws_cfg()["auto_push"] and not args.no_push:
            git_commit_push(f["path"], f"Solve {f['path'].stem}: Accepted, {r.get('status_runtime')}, {r.get('status_memory')}")
        return 0

    print(C.r(C.b(status)), f"{r.get('total_correct', '?')}/{r.get('total_testcases', '?')} tests")
    if not show_errors(r) and r.get("last_testcase") is not None:
        print(C.d("  input:    ") + r.get("last_testcase", "").replace("\n", " | "))
        print(C.d("  output:   ") + str(r.get("code_output", "")))
        print(C.d("  expected: ") + str(r.get("expected_output", "")))
    return 1


# ---------------------------------------------------------------- git
def git(*args, check=True, capture=False):
    return subprocess.run(["git", "-C", str(ROOT), *args], check=check, text=True,
                          capture_output=capture)


def has_remote() -> bool:
    return git("remote", "get-url", "origin", check=False, capture=True).returncode == 0


def git_commit_push(path: Path | None, message: str):
    if not (ROOT / ".git").exists() or not has_remote():
        print(C.y("not bound to a repo - run `lc bind <owner/repo>`"))
        return
    git("add", str(path) if path else "-A")
    if git("diff", "--cached", "--quiet", check=False).returncode == 0:
        print(C.d("nothing new to commit"))
    else:
        git("commit", "-q", "-m", message)
        print(C.g("committed: ") + message)
    r = git("push", "-q", "-u", "origin", "HEAD", check=False, capture=True)
    if r.returncode == 0:
        print(C.g("pushed to ") + git("remote", "get-url", "origin", capture=True).stdout.strip())
    else:
        print(C.r("push failed:\n") + r.stderr)


def cmd_bind(args):
    repo = args.repo
    if not (ROOT / ".git").exists():
        git("init", "-q", "-b", "main")
    if args.create:
        if not shutil.which("gh"):
            die("--create needs the GitHub CLI (`gh`)")
        vis = "--public" if args.public else "--private"
        subprocess.run(["gh", "repo", "create", repo, vis], check=True)
    url = repo if re.match(r"^(https?://|git@)", repo) else f"https://github.com/{repo}.git"
    if has_remote():
        git("remote", "set-url", "origin", url)
    else:
        git("remote", "add", "origin", url)
    cfg = load_json(WORKSPACE_CFG, {})
    cfg.update({"lang": ws_cfg()["lang"], "auto_push": True})
    save_json(WORKSPACE_CFG, cfg)
    print(C.g(f"Bound to {url}. Accepted submissions will be committed and pushed."))
    # first push, so the repo has the tool + any existing solutions
    git_commit_push(None, "Set up lc workspace")


def cmd_unbind(args):
    cfg = load_json(WORKSPACE_CFG, {})
    cfg["auto_push"] = False
    save_json(WORKSPACE_CFG, cfg)
    print("Auto-push turned off (git remote kept). `lc bind <repo>` turns it back on.")


def cmd_push(args):
    if args.problem:
        path = find_file(args.problem)
        git_commit_push(path, f"Update {path.stem}")
    else:
        git_commit_push(None, "Update solutions")


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(prog="lc", description="LeetCode from your terminal + VS Code.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("login", help="save LeetCode session cookies").set_defaults(fn=cmd_login)

    p = sub.add_parser("pick", help="fetch a problem and open it")
    p.add_argument("problem", help="id (1), slug (two-sum), url, or 'daily'")
    p.add_argument("-l", "--lang", help="language slug (default from .lc.json: python3)")
    p.add_argument("-f", "--force", action="store_true", help="overwrite the local file")
    p.add_argument("--no-open", action="store_true", help="don't open VS Code")
    p.set_defaults(fn=cmd_pick)

    p = sub.add_parser("test", help="run against example tests")
    p.add_argument("problem", nargs="?", help="id, slug or file (default: last edited)")
    p.add_argument("-i", "--input", help="file with custom test input")
    p.set_defaults(fn=cmd_test)

    p = sub.add_parser("submit", help="submit a solution")
    p.add_argument("problem", nargs="?", help="id, slug or file (default: last edited)")
    p.add_argument("--no-push", action="store_true", help="don't commit/push even if bound")
    p.set_defaults(fn=cmd_submit)

    p = sub.add_parser("bind", help="bind this folder to a GitHub repo")
    p.add_argument("repo", help="owner/repo or a git URL")
    p.add_argument("--create", action="store_true", help="create the repo with gh first")
    p.add_argument("--public", action="store_true", help="with --create: make it public (default private)")
    p.set_defaults(fn=cmd_bind)

    sub.add_parser("unbind", help="turn off auto-push").set_defaults(fn=cmd_unbind)

    p = sub.add_parser("push", help="commit + push now")
    p.add_argument("problem", nargs="?", help="only this problem (default: everything)")
    p.set_defaults(fn=cmd_push)

    args = ap.parse_args()
    try:
        sys.exit(args.fn(args) or 0)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
