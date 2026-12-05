#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把卡库效果文本的行尾统一成上游格式（CRLF）。

上游 mycard/ygopro-database 的 cards.cdb 里 desc 一律 CRLF（zh-CN 实测 22070 处
换行全为 CRLF、零纯 LF），本仓库卡池却是正文 CRLF + 环境标记 LF 的混排。
这里只改行尾、不改内容：写库前逐卡断言「折叠行尾后完全相同」，不成立就中止。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

CRLF = "\r\n"


def canonical(s: str) -> str:
    """换行折叠成 \\n。"""
    return s.replace("\r\n", "\n").replace("\r", "\n")


def to_crlf(s: str) -> str:
    """换行统一成 CRLF。"""
    return canonical(s).replace("\n", CRLF)


def style_of(s: str) -> str:
    d = s or ""
    crlf = d.count("\r\n")
    lf = d.count("\n") - crlf
    lone_cr = d.count("\r") - crlf
    if not (crlf or lf or lone_cr):
        return "单行"
    if crlf and not lf and not lone_cr:
        return "CRLF"
    if lf and not crlf and not lone_cr:
        return "LF"
    if lone_cr and not crlf and not lf:
        return "CR"
    return "混合"


def fmt_styles(counts: dict[str, int]) -> str:
    return "、".join(f"{k} {v}" for k, v in sorted(counts.items())) or "—"


def connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    return con


def main() -> int:
    ap = argparse.ArgumentParser(description="统一卡库效果文本的行尾为 CRLF")
    ap.add_argument("--rules", required=True, help="tools/lflist-rules.json")
    ap.add_argument("--report")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--samples", type=int, default=8,
                    help="报告里每个库列几张样本")
    args = ap.parse_args()

    rules_path = Path(args.rules).resolve()
    rules = json.loads(rules_path.read_text(encoding="utf-8"))
    targets = [(rules_path.parent / p).resolve()
               for p in rules.get("text_normalize", [])]
    if not targets:
        sys.exit("[错误] lflist-rules.json 里没有 text_normalize")
    for p in targets:
        if not p.is_file():
            sys.exit(f"[错误] 找不到卡库文件 {p}")

    stats: list[str] = []
    details: list[tuple[str, int, str, str]] = []
    checked = changed_total = 0

    for target in targets:
        con = connect(target)
        try:
            rows = list(con.execute("SELECT id, name, desc FROM texts"))
            before: dict[str, int] = {}
            after: dict[str, int] = {}
            changed = 0
            for row in rows:
                old = row["desc"] or ""
                new = to_crlf(old)
                before[style_of(old)] = before.get(style_of(old), 0) + 1
                after[style_of(new)] = after.get(style_of(new), 0) + 1
                checked += 1
                if new == old:
                    continue
                # 只允许行尾变化
                if canonical(new) != canonical(old):
                    sys.exit(f"[中止] {target.name} {row['id']}：规范化会改动内容，"
                             f"这不是纯行尾问题")
                changed += 1
                details.append((target.name, int(row["id"]), row["name"] or "",
                                style_of(old)))
                if not args.dry_run:
                    con.execute("UPDATE texts SET desc=? WHERE id=?",
                                (new, int(row["id"])))
            if not args.dry_run and changed:
                con.commit()
                ok = con.execute("PRAGMA integrity_check").fetchone()[0]
                if ok != "ok":
                    sys.exit(f"[中止] {target.name} integrity_check 失败：{ok}")
            changed_total += changed
            stats.append(f"- {target.name}：{len(rows)} 张，"
                         f"{'待统一' if args.dry_run else '已统一'} {changed} 张｜"
                         f"改前 {fmt_styles(before)} → 改后 {fmt_styles(after)}")
        finally:
            con.close()

    verb = "待统一" if args.dry_run else "统一"
    lines = ["## 效果文本行尾统一（CRLF）", "",
             (f"- {len(targets)} 个卡库共 {checked} 张 desc 行尾均已是 CRLF，无需改动"
              if not changed_total else
              f"- 合计检查 {checked} 张，{verb} **{changed_total}** 张")]
    if changed_total:
        lines += ["", "> 只改行尾、不改内容；写库前逐卡断言「折叠行尾后完全相同」。", ""]
        lines += stats

    if details:
        sample = details[: args.samples]
        lines += ["", f"#### 样本（共 {len(details)} 张，列前 {len(sample)} 张）", "",
                  "> 统一行尾后同一张卡的可见文本完全相同，逐张 diff 只会是行尾噪音，"
                  "所以只看有没有、不列内容差异。", "",
                  "| 库 | 卡号 | 卡名 | 改前行尾 | 改后行尾 |", "|---|---|---|---|---|"]
        lines += [f"| {f} | {cid} | {nm} | {old} | CRLF |"
                  for f, cid, nm, old in sample]

    text = "\n".join(lines).rstrip() + "\n"
    print(text)
    if args.report:
        Path(args.report).write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
