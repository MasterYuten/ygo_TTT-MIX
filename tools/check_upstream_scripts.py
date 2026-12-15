#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""检查上游 ygopro-scripts 的改动，提醒维护者核对 TTT-MIX/script。

只比较上游「上次基线 → 本次 HEAD」两个版本之间的差异：TTT-MIX/script 里
有旧效果脚本，和上游内容本来就不同，直接拿两边内容比对没有意义。
基线（scripts_sha）由工作流记录在 tools/lflist-state.json，随 PR 合并生效。

报告分两部分：
- --report：流程摘要（有没有改动 / 首次基线 / 检查失败）；
- --manual-report：有改动时列进 PR 顶部「需人工处理」的小节，带 diff 与
  「该卡亦存在于源数卡库中」提示（对应卡在 5_Neweffect_TTT.cdb 时）。
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

DEFAULT_UPSTREAM = "Fluorohydride/ygopro-scripts"
API_ROOT = "https://api.github.com"
RAW_ROOT = "https://raw.githubusercontent.com"
SCRIPT_ID_RE = re.compile(r"^c(\d+)\.lua$")
KIND_CN = {"modified": "修改", "added": "新增", "removed": "删除"}

DIFF_LINES_MAX = 60   # 每个脚本在 PR 正文展示的 diff 行数上限
DIFF_BUDGET_MAX = 200  # 所有脚本在 PR 正文的 diff 行数总预算
SOURCE5_HINT = "该卡亦存在于源数卡库中"


class ScriptCheckError(RuntimeError):
    """上游查询或读取失败；不推进基线，下一轮重试。"""


class TreeMissing(ScriptCheckError):
    """该提交在上游找不到文件树（404/422，通常是基线被强制推送重写）。"""


def short(sha: str) -> str:
    return (sha or "")[:10]


def _request(url: str, token: str | None = None, timeout: int = 30) -> bytes:
    headers = {
        "User-Agent": "ttt-mix-script-check",
        "Accept": "application/vnd.github+json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ScriptCheckError(f"请求 {url} 失败：{exc}") from exc


def api_json(url: str, token: str | None = None):
    raw = _request(url, token)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ScriptCheckError(f"上游返回的不是合法 JSON：{url}（{exc}）") from exc


def latest_head(repo: str, token: str | None = None) -> str:
    url = f"{API_ROOT}/repos/{repo}/commits?per_page=1"
    try:
        data = api_json(url, token)
    except urllib.error.HTTPError as exc:
        raise ScriptCheckError(f"查询上游 {repo} 最新提交失败：HTTP {exc.code}") from exc
    if not isinstance(data, list) or not data or not data[0].get("sha"):
        raise ScriptCheckError(f"查询上游 {repo} 最新提交返回空")
    return data[0]["sha"]


def fetch_tree(repo: str, sha: str, token: str | None = None) -> dict[str, str]:
    """取提交的完整文件树：路径 → blob sha。只比对 blob sha，不下载全部脚本。"""
    url = f"{API_ROOT}/repos/{repo}/git/trees/{sha}?recursive=1"
    try:
        data = api_json(url, token)
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 422):
            raise TreeMissing(f"上游提交 {short(sha)} 的文件树不存在（HTTP {exc.code}）") from exc
        raise ScriptCheckError(f"读取上游 {short(sha)} 文件树失败：HTTP {exc.code}") from exc
    if data.get("truncated"):
        raise ScriptCheckError(f"上游 {short(sha)} 文件树被 GitHub 截断，无法完整比对")
    return {
        item["path"]: item["sha"]
        for item in data.get("tree", [])
        if item.get("type") == "blob"
    }


def fetch_raw(repo: str, sha: str, name: str, timeout: int = 30) -> str:
    url = f"{RAW_ROOT}/{repo}/{sha}/{urllib.parse.quote(name)}"
    try:
        raw = _request(url, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raise ScriptCheckError(f"下载 {name}@{short(sha)} 失败：HTTP {exc.code}") from exc
    return raw.decode("utf-8", errors="replace")


def card_id_of(name: str) -> int | None:
    m = SCRIPT_ID_RE.match(name)
    return int(m.group(1)) if m else None


def local_script_names(scripts_dir) -> list[str]:
    d = Path(scripts_dir)
    if not d.is_dir():
        raise ScriptCheckError(f"找不到脚本目录：{d}")
    return sorted(p.name for p in d.iterdir() if p.is_file() and p.suffix == ".lua")


def load_state(path) -> dict:
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ScriptCheckError(f"读取状态文件 {p} 失败：{exc}") from exc


def load_source5(path) -> dict[int, str]:
    """源数卡库（5_Neweffect）里的 id → 卡名。文件缺失不能静默跳过，否则会漏掉提示。"""
    p = Path(path)
    if not p.is_file():
        raise ScriptCheckError(f"找不到源数卡库：{p}")
    con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT d.id, COALESCE(t.name, '') FROM datas d LEFT JOIN texts t USING(id)"
        )
        return {int(i): str(n) for i, n in rows}
    except sqlite3.Error as exc:
        raise ScriptCheckError(f"读取源数卡库 {p} 失败：{exc}") from exc
    finally:
        con.close()


def collect_changes(names, base_tree: dict[str, str], head_tree: dict[str, str]) -> list[dict]:
    """只比较上游两个版本的同名脚本，不看 TTT-MIX/script 里的内容。"""
    changes = []
    for name in names:
        old = base_tree.get(name)
        new = head_tree.get(name)
        if old == new:
            continue
        kind = "added" if old is None else "removed" if new is None else "modified"
        changes.append({"name": name, "kind": kind, "old_blob": old, "new_blob": new})
    changes.sort(key=lambda c: (
        card_id_of(c["name"]) is None, card_id_of(c["name"]) or 0, c["name"]))
    return changes


def diff_body(old: str, new: str, limit: int | None = None) -> tuple[list[str], int]:
    """上游旧版 → 新版的 unified diff 行（不带 ---/+++ 文件头）。返回（展示行, 总行数）。"""
    if old == new:
        return [], 0
    lines = list(difflib.unified_diff(
        old.splitlines(), new.splitlines(), fromfile="old", tofile="new", lineterm="", n=3))
    body = lines[2:]
    total = len(body)
    if limit is not None and total > limit:
        body = body[:limit] + [
            f"…（diff 共 {total} 行，已截断，完整版见本次运行的 Artifact「报告明细」）"]
    return body, total


def build_entries(changes, source5: dict[int, str], repo: str,
                  base: str, head: str, fetcher=None, workers: int = 6) -> list[dict]:
    """给每个改动脚本取上游两版原文并关联源数卡库信息。

    old_blob/new_blob 是 tree 里的 blob sha；下载原文要用提交号（base/head）+ 文件名。
    上游一次大范围重构可能命中很多脚本，下载用并发，结果仍按卡号顺序组装。
    """
    fetch = fetcher or (lambda commit, name: fetch_raw(repo, commit, name))

    def load(ch):
        old = "" if ch["old_blob"] is None else fetch(base, ch["name"])
        new = "" if ch["new_blob"] is None else fetch(head, ch["name"])
        return old, new

    if fetcher is None and len(changes) > 1:
        with ThreadPoolExecutor(max_workers=min(workers, len(changes))) as pool:
            texts = list(pool.map(load, changes))
    else:
        texts = [load(ch) for ch in changes]

    entries = []
    for ch, (old, new) in zip(changes, texts):
        cid = card_id_of(ch["name"])
        card = source5.get(cid) if cid is not None else None
        entries.append({
            **ch,
            "id": cid,
            "card_name": card or "",
            "in_source5": cid in source5 if cid is not None else False,
            "old_text": old,
            "new_text": new,
        })
    return entries


def render_summary(repo: str, base: str, head: str, n_scripts: int, changes,
                   *, created: bool = False, reset: bool = False,
                   error: str | None = None) -> str:
    lines = ["## 上游脚本检查", ""]
    if error:
        lines += [
            f"- **未能检查上游脚本**：{error}",
            "- 本次不推进脚本基线，下一轮会重试。",
        ]
        return "\n".join(lines) + "\n"
    lines += [
        f"- 上游：`{repo}`",
        f"- 本次上游：`{short(head)}`（对应 `TTT-MIX/script` 中 {n_scripts} 个脚本）",
    ]
    if created:
        lines += [
            f"- 结果：首次记录上游脚本基线 `{short(head)}`，本次不比对历史改动；"
            "基线随本 PR 合并后生效。"]
    elif reset:
        lines += [
            f"- 结果：上次基线 `{short(base)}` 在上游已找不到（可能被强制推送重写），"
            f"已重置为 `{short(head)}`，本次不比对；请确认是否有脚本改动被跳过，"
            "基线随本 PR 合并后生效。"]
    elif changes:
        lines += [
            f"- 比较基线：`{short(base)}` → `{short(head)}`，"
            f"共 {len(changes)} 个对应脚本有改动，已列在 PR 顶部「需人工处理」并附 diff。"]
    else:
        lines += [
            f"- 比较基线：`{short(base)}` → `{short(head)}`，对应脚本无上游改动。"]
    return "\n".join(lines) + "\n"


def render_manual(repo: str, base: str, head: str, entries,
                  *, per_file_limit: int = DIFF_LINES_MAX,
                  total_budget: int = DIFF_BUDGET_MAX) -> tuple[str, str]:
    """生成「需人工处理」小节与（正文有截断时才需要的）全量明细。"""
    if not entries:
        return "", ""
    compare = f"https://github.com/{repo}/compare/{base}...{head}"
    lines = [
        f"### 上游脚本有修改（{len(entries)} 个，请检查对应脚本是否需要更新）", "",
        f"上游 `{repo}` 在 `{short(base)}` → `{short(head)}` 之间改动了以下与 `TTT-MIX/script` "
        f"同名的脚本（[上游对比]({compare})）。这里比较的是上游自身的两个版本，**不是**拿上游和"
        "本地脚本比内容——`TTT-MIX/script` 里有旧效果脚本，本来就可能与上游不同。"
        "本流程不会自动改脚本，请逐个检查是否需要更新。", "",
        "| 脚本 | 上游改动 | 备注 |", "|---|---|---|",
    ]
    for e in entries:
        note = f"**{SOURCE5_HINT}**" if e["in_source5"] else ""
        lines.append(f"| `{e['name']}` | {KIND_CN[e['kind']]} | {note} |")
    lines.append("")

    used = 0
    detail_needed = False
    detail = ["## 上游脚本检查：全量明细", ""]

    for e in entries:
        full, total = diff_body(e["old_text"], e["new_text"], None)
        suffix = f"（{e['card_name']}）" if e["card_name"] else ""
        lines += [f"#### `{e['name']}`{suffix} — 上游{KIND_CN[e['kind']]}", ""]
        if e["in_source5"]:
            lines += [f"{SOURCE5_HINT}。", ""]
        if total == 0:
            lines += ["上游内容按文本 diff 没有差异（可能只有空白或行尾变化）。", ""]
        elif used >= total_budget:
            lines += ["> diff 较长，正文已省略；完整 diff 见本次运行的 Artifact「报告明细」。", ""]
            detail_needed = True
        else:
            allowed = min(per_file_limit, total_budget - used)
            shown = full[:allowed]
            if total > len(shown):
                shown = shown + [
                    f"…（diff 共 {total} 行，已截断，完整版见本次运行的 Artifact「报告明细」）"]
                detail_needed = True
            used += min(total, allowed)
            lines += ["```diff", *shown, "```", ""]

        detail += [f"### `{e['name']}`{suffix} — 上游{KIND_CN[e['kind']]}", ""]
        if e["in_source5"]:
            detail += [f"{SOURCE5_HINT}。", ""]
        detail += ["```diff", *full, "```", ""]

    return ("\n".join(lines).rstrip() + "\n",
            "\n".join(detail).rstrip() + "\n" if detail_needed else "")


def write_result(path, result: dict) -> None:
    if path:
        Path(path).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                              encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="检查上游 ygopro-scripts 改动并提醒维护者")
    ap.add_argument("--scripts-dir", default="TTT-MIX/script", help="本地脚本目录")
    ap.add_argument("--source5", default="TTT-MIX/5_Neweffect_TTT.cdb", help="源数卡库")
    ap.add_argument("--state", help="tools/lflist-state.json（读 scripts_sha 基线）")
    ap.add_argument("--base", help="覆盖基线提交号（默认取 state 的 scripts_sha）")
    ap.add_argument("--head", help="本次上游提交号（默认查上游默认分支最新提交）")
    ap.add_argument("--upstream", default=DEFAULT_UPSTREAM, help="上游脚本仓库 owner/name")
    ap.add_argument("--report", help="流程摘要报告")
    ap.add_argument("--manual-report", help="「需人工处理」小节（有改动才写内容）")
    ap.add_argument("--detail-report", help="正文有截断时写全量 diff")
    ap.add_argument("--result", help="写检查结果 JSON，供工作流决定是否推进基线")
    ap.add_argument("--probe", action="store_true",
                    help="只探测是否有需要处理的脚本改动（不下载原文、不出报告），"
                         "供 check 门控判断是否要跑完整流程")
    ap.add_argument("--max-diff-lines", type=int, default=DIFF_LINES_MAX)
    ap.add_argument("--max-total-diff-lines", type=int, default=DIFF_BUDGET_MAX)
    args = ap.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN") or None
    repo = args.upstream
    base = (args.base or "").strip()
    head = (args.head or "").strip()
    result = {
        "status": "error", "upstream": repo, "base": base, "head": head,
        "baseline_created": False, "baseline_reset": False,
        "advance_baseline": False, "changed": [], "error": None,
    }
    exit_code = 0
    try:
        names = local_script_names(args.scripts_dir)
        state = load_state(args.state)
        if not base:
            base = str(state.get("scripts_sha", "")).strip()
        result["base"] = base
        if not head:
            head = latest_head(repo, token)
            result["head"] = head
        try:
            head_tree = fetch_tree(repo, head, token)
        except TreeMissing as exc:
            raise ScriptCheckError(f"本次上游提交 {short(head)} 无法读取：{exc}") from exc

        created = reset = False
        changes = []
        if not base:
            created = True
        elif base != head:
            try:
                base_tree = fetch_tree(repo, base, token)
            except TreeMissing:
                reset = True
            else:
                changes = collect_changes(names, base_tree, head_tree)
        result.update({
            "status": "ok",
            "head": head,
            "baseline_created": created,
            "baseline_reset": reset,
            "advance_baseline": bool(created or reset or changes),
            "changed": [c["name"] for c in changes],
        })
        if args.probe:
            print(f"上游脚本探测：基线 {short(base) or '无'} → {short(head)}，"
                  f"需要处理 {len(changes)} 个脚本"
                  f"{'（首次建立基线）' if created else ''}"
                  f"{'（基线失效，需重置）' if reset else ''}")
            summary = manual = detail = ""
        else:
            source5 = load_source5(args.source5)
            entries = build_entries(changes, source5, repo, base, head) if changes else []
            summary = render_summary(repo, base, head, len(names), entries,
                                     created=created, reset=reset)
            manual, detail = render_manual(
                repo, base, head, entries,
                per_file_limit=args.max_diff_lines,
                total_budget=args.max_total_diff_lines)
    except ScriptCheckError as exc:
        result["error"] = str(exc)
        exit_code = 1
        if args.probe:
            summary = manual = detail = ""
        else:
            summary = render_summary(repo, base, head, 0, [], error=str(exc))
            manual, detail = "", ""

    if not args.probe:
        print(summary, end="")
        if args.report:
            Path(args.report).write_text(summary, encoding="utf-8", newline="\n")
        if args.manual_report:
            Path(args.manual_report).write_text(manual, encoding="utf-8", newline="\n")
        if args.detail_report and detail:
            Path(args.detail_report).write_text(detail, encoding="utf-8", newline="\n")
    write_result(args.result, result)
    if exit_code:
        print(f"[警告] 上游脚本检查失败：{result['error']}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
