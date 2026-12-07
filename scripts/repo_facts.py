#!/usr/bin/env python3
"""采集 GitHub 仓库的客观事实，输出 JSON。

只读调用 GitHub REST API，不克隆、不执行仓库代码。
令牌来源依次为环境变量 GITHUB_TOKEN / GH_TOKEN、`gh auth token`；都没有时匿名访问（每小时 60 次）。
令牌只放在请求头里，不写入输出。

用法：
    python3 repo_facts.py <GitHub 链接 | owner/repo> [--days 90] [--pretty]

链接指向仓库子目录（/tree/<分支>/<路径> 或 /blob/.../SKILL.md）时，
活跃度只统计该路径，并在 skill 一节输出该目录的技能信息。
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

API = "https://api.github.com"
MANIFESTS = {
    "package.json", "pyproject.toml", "setup.py", "requirements.txt", "Cargo.toml",
    "go.mod", "pom.xml", "build.gradle", "build.gradle.kts", "Gemfile", "composer.json",
    "CMakeLists.txt", "Makefile", "Dockerfile", "docker-compose.yml", "compose.yaml",
    "deno.json", "pubspec.yaml", "Package.swift", "mix.exs", "configure.ac", "meson.build",
}


def parse_repo(text: str) -> tuple[str, str]:
    """返回 (owner/repo, 仓库内子路径)；子路径为空表示整个仓库。分支名按单段处理。"""
    text = text.strip()
    m = re.search(r"github\.com[/:]([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/(?:tree|blob)/[^/?#]+/([^?#]*))?(?:[/#?].*)?$", text)
    if m:
        sub = urllib.parse.unquote((m.group(3) or "").strip("/"))
        if sub.rsplit("/", 1)[-1] == "SKILL.md":
            sub = sub.rsplit("/", 1)[0] if "/" in sub else ""
        return f"{m.group(1)}/{m.group(2)}", sub
    if re.fullmatch(r"[\w.-]+/[\w.-]+", text):
        return text, ""
    raise SystemExit(f"无法识别仓库：{text}（需要 GitHub 链接或 owner/repo）")


def parse_frontmatter(text: str) -> dict:
    """只取 SKILL.md frontmatter 里的 name 和 description（单行或 YAML 折叠写法）。"""
    m = re.match(r"---\s*\n(.*?)\n---", text, re.S)
    if not m:
        return {}
    out: dict = {}
    lines = m.group(1).splitlines()
    for i, line in enumerate(lines):
        km = re.match(r"(name|description):\s*(.*)$", line)
        if not km:
            continue
        val = km.group(2).strip()
        if val in ("|", ">", "|-", ">-", ""):
            parts = []
            for nxt in lines[i + 1:]:
                if nxt and not nxt[0].isspace():
                    break
                parts.append(nxt.strip())
            val = " ".join(p for p in parts if p)
        out[km.group(1)] = val.strip("\"'")
    return out


def get_token() -> str | None:
    for key in ("GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(key):
            return os.environ[key]
    if shutil.which("gh"):
        try:
            out = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return None


class Client:
    def __init__(self, token: str | None):
        self.token = token

    def get(self, path: str, params: dict | None = None) -> tuple[Any, dict]:
        url = API + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "repo-facts-script",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read().decode("utf-8")
            return (json.loads(body) if body else None), dict(resp.headers)


def last_page(headers: dict) -> int | None:
    link = headers.get("Link") or headers.get("link") or ""
    m = re.search(r"[?&]page=(\d+)>; rel=\"last\"", link)
    return int(m.group(1)) if m else None


def collect(repo: str, days: int, subpath: str = "") -> dict:
    c = Client(get_token())
    facts: dict = {"repo": repo, "path": subpath or None, "collected_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                   "authenticated": bool(c.token), "errors": {}}

    def section(name, fn):
        try:
            facts[name] = fn()
        except urllib.error.HTTPError as e:
            facts["errors"][name] = f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001 单项失败不影响其他项
            facts["errors"][name] = f"{type(e).__name__}: {e}"

    meta, _ = c.get(f"/repos/{repo}")
    meta = meta or {}
    branch = meta.get("default_branch")
    facts["meta"] = {
        "full_name": meta.get("full_name"),
        "description": meta.get("description"),
        "homepage": meta.get("homepage"),
        "stars": meta.get("stargazers_count"),
        "forks": meta.get("forks_count"),
        "watchers": meta.get("subscribers_count"),
        "open_issues_and_prs": meta.get("open_issues_count"),
        "license": (meta.get("license") or {}).get("spdx_id"),
        "language": meta.get("language"),
        "topics": meta.get("topics"),
        "default_branch": branch,
        "created_at": meta.get("created_at"),
        "pushed_at": meta.get("pushed_at"),
        "archived": meta.get("archived"),
        "is_fork": meta.get("fork"),
        "owner_type": (meta.get("owner") or {}).get("type"),
    }

    def languages():
        data, _ = c.get(f"/repos/{repo}/languages")
        total = sum(data.values()) or 1
        return {k: round(v * 100 / total, 1) for k, v in sorted(data.items(), key=lambda x: -x[1])[:8]}

    def releases():
        data, _ = c.get(f"/repos/{repo}/releases", {"per_page": 5})
        if data:
            return {"source": "releases", "items": [
                {"tag": r.get("tag_name"), "published_at": r.get("published_at"),
                 "prerelease": r.get("prerelease")} for r in data]}
        # 不用 GitHub Releases 的项目退回到 tag，日期取 tag 指向的提交时间
        tags, _ = c.get(f"/repos/{repo}/tags", {"per_page": 5})
        items = []
        for i, t in enumerate(tags or []):
            date = None
            if i == 0:
                commit, _ = c.get(f"/repos/{repo}/commits/{t['commit']['sha']}")
                date = ((commit or {}).get("commit") or {}).get("committer", {}).get("date")
            items.append({"tag": t.get("name"), "commit_date": date})
        return {"source": "tags" if items else "none", "items": items,
                "note": "tag 按 API 返回顺序，不保证是语义版本最新" if items else "无 release 也无 tag"}

    def activity():
        since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat(timespec="seconds")
        scope = {"path": subpath} if subpath else {}
        data, h = c.get(f"/repos/{repo}/commits", {"since": since, "per_page": 100, **scope})
        pages = last_page(h)
        count = len(data) if pages is None else (pages - 1) * 100 + 1
        latest, _ = c.get(f"/repos/{repo}/commits", {"per_page": 1, **scope})
        last = latest[0]["commit"]["committer"]["date"] if latest else None
        return {"window_days": days, "scope": subpath or "整个仓库", "commits_in_window": count,
                "commits_is_lower_bound": pages is not None, "last_commit_at": last}

    def contributors():
        data, h = c.get(f"/repos/{repo}/contributors", {"per_page": 1, "anon": "true"})
        return {"count": last_page(h) or len(data)}

    def tree():
        data, _ = c.get(f"/repos/{repo}/git/trees/{branch}", {"recursive": "1"})
        items = data.get("tree", [])
        tree_items.extend(items)
        top, dirs = [], {}
        for it in items:
            p = it["path"]
            if "/" not in p:
                top.append(p + ("/" if it["type"] == "tree" else ""))
            elif it["type"] == "blob":
                d = p.split("/", 1)[0]
                dirs[d] = dirs.get(d, 0) + 1
        manifests = sorted(it["path"] for it in items
                           if it["type"] == "blob" and it["path"].rsplit("/", 1)[-1] in MANIFESTS
                           and it["path"].count("/") <= 2)[:30]
        return {"truncated": data.get("truncated"), "total_files": sum(1 for i in items if i["type"] == "blob"),
                "top_level": sorted(top), "files_per_top_dir": dict(sorted(dirs.items(), key=lambda x: -x[1])[:15]),
                "manifests": manifests,
                "license_files": sorted(p for p in top if re.match(r"(?i)(licen[cs]e|copying|unlicense)", p))}

    def hot_issues():
        q = f"repo:{repo} is:issue is:open"
        data, _ = c.get("/search/issues", {"q": q, "sort": "comments", "order": "desc", "per_page": 5})
        return [{"title": i["title"], "comments": i["comments"], "url": i["html_url"],
                 "created_at": i["created_at"]} for i in data.get("items", [])]

    def readme():
        data, _ = c.get(f"/repos/{repo}/readme")
        return {"path": data.get("path"), "size_bytes": data.get("size")}

    def skill():
        # 仓库里所有含 SKILL.md 的目录；目标技能 = 子路径所在目录，或仓库里唯一的技能
        paths = sorted(it["path"].rsplit("/", 1)[0] if "/" in it["path"] else ""
                       for it in tree_items if it["type"] == "blob"
                       and it["path"].rsplit("/", 1)[-1] == "SKILL.md")
        target = subpath if subpath in paths else (paths[0] if len(paths) == 1 and not subpath else None)
        out: dict = {"skills_in_repo": len(paths), "skill_dirs": [p or "." for p in paths[:60]],
                     "target": None}
        if target is None:
            if subpath:
                out["note"] = f"{subpath} 下没有 SKILL.md"
            return out
        prefix = f"{target}/" if target else ""
        files = [it for it in tree_items if it["type"] == "blob" and it["path"].startswith(prefix)]
        if target == "" and len(paths) == 1:
            files = [it for it in files if "/" not in it["path"] or it["path"].split("/", 1)[0]
                     in {"scripts", "references", "assets", "evals", "tests", "templates", "bin"}]
        rel = [it["path"][len(prefix):] for it in files]
        raw, _ = c.get(f"/repos/{repo}/contents/{prefix}SKILL.md", {"ref": branch})
        text = base64.b64decode((raw or {}).get("content", "")).decode("utf-8", "replace")
        code_ext = (".py", ".sh", ".bash", ".js", ".mjs", ".cjs", ".ts", ".rb", ".go", ".ps1", ".bat")
        latest, _ = c.get(f"/repos/{repo}/commits", {"per_page": 1, **({"path": target} if target else {})})
        out["target"] = {
            "dir": target or ".",
            "last_commit_at": latest[0]["commit"]["committer"]["date"] if latest else None,
            "frontmatter": parse_frontmatter(text),
            "skill_md_lines": text.count("\n") + 1,
            "file_count": len(rel),
            "total_bytes": sum(it.get("size") or 0 for it in files),
            "code_files": sorted(p for p in rel if p.endswith(code_ext))[:40],
            "other_files": sorted(p for p in rel if not p.endswith(code_ext) and p != "SKILL.md")[:40],
        }
        return out

    tree_items: list = []
    for name, fn in [("languages", languages), ("releases", releases), ("activity", activity),
                     ("contributors", contributors), ("tree", tree), ("hot_issues", hot_issues),
                     ("readme", readme)]:
        section(name, fn)
    if tree_items:
        section("skill", skill)
    return facts


def main() -> int:
    ap = argparse.ArgumentParser(description="采集 GitHub 仓库客观事实（只读）")
    ap.add_argument("repo", help="GitHub 链接或 owner/repo")
    ap.add_argument("--days", type=int, default=90, help="统计提交活跃度的天数窗口，默认 90")
    ap.add_argument("--pretty", action="store_true", help="缩进输出")
    args = ap.parse_args()
    repo, subpath = parse_repo(args.repo)
    try:
        facts = collect(repo, args.days, subpath)
    except urllib.error.HTTPError as e:
        hint = "仓库不存在或无权访问" if e.code == 404 else "可能触发了匿名限流，配置 GITHUB_TOKEN 或登录 gh 后重试" if e.code in (403, 429) else ""
        print(json.dumps({"repo": repo, "fatal": f"HTTP {e.code}", "hint": hint}, ensure_ascii=False))
        return 2
    except urllib.error.URLError as e:
        print(json.dumps({"repo": repo, "fatal": f"网络错误：{e.reason}"}, ensure_ascii=False))
        return 2
    print(json.dumps(facts, ensure_ascii=False, indent=2 if args.pretty else None))
    return 0


if __name__ == "__main__":
    sys.exit(main())
