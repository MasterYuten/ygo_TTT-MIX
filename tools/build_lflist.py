#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按环境卡池重建 TTT-MIX 的合并禁限表 lflist.conf。

禁卡(0) = (全集 - 卡池 - 异画 - 衍生物) ∪ 环境内禁卡
限制(1)/准限(2) = 环境内的人工设定，原样保留；卡被移出卡池则降级为禁
无限制 = 环境内且未出现在表里（不写行）
异画/衍生物不写任何行：前者客户端按 alias 查表、写自己只会误伤，后者进不了卡组
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from lflist_common import check_counts, check_declared, open_cdb, read_alts, read_tokens

ENTRY_RE = re.compile(r"^\s*(\d{1,9})\s+([0-3])(?:\s*--\s*(.*?))?\s*$")


def read_ids(paths) -> set[int]:
    ids: set[int] = set()
    for p in paths:
        p = Path(p)
        if not p.is_file():
            sys.exit(f"[错误] 找不到卡池文件: {p}")
        con = open_cdb(p)
        try:
            ids.update(int(r[0]) for r in con.execute("SELECT id FROM datas"))
        finally:
            con.close()
    return ids


def read_names(path: Path) -> dict[int, str]:
    con = open_cdb(path)
    try:
        return {int(i): (n or "") for i, n in con.execute("SELECT id, name FROM texts")}
    finally:
        con.close()


class Section:
    def __init__(self, title: str):
        self.title = title
        self.limits: dict[int, int] = {}
        self.raw: dict[int, str] = {}       # 原始写法，保留 03280747 这类补零风格
        self.comments: dict[int, str] = {}
        self.markers = {"forbidden": "#forbidden", "limit": "#limit", "semi": "#semi limit"}
        self.stats: dict = {}


def parse_lflist(path: Path) -> tuple[list[str], list[Section]]:
    header: list[str] = []
    sections: list[Section] = []
    cur: Section | None = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("!"):
            cur = Section(s[1:].strip())
            sections.append(cur)
            continue
        if s.startswith("#"):
            if cur is None:
                header.append(line)
            elif "semi" in s.lower():
                cur.markers["semi"] = s
            elif "limit" in s.lower():
                cur.markers["limit"] = s
            elif "forbidden" in s.lower():
                cur.markers["forbidden"] = s
            # 其它注释直接丢掉，避免它把上面的标记顶掉
            continue
        m = ENTRY_RE.match(s)
        if not m:
            if cur is None:
                header.append(line)
            continue
        if cur is None:
            sys.exit(f"[错误] 卡号 {s} 出现在任何 '!列表名' 之前")
        cid = int(m.group(1))
        if cid in cur.limits:
            print(f"[警告] {cur.title} 重复卡号 {cid}，保留首次出现的值", file=sys.stderr)
            continue
        cur.limits[cid] = int(m.group(2))
        cur.raw[cid] = m.group(1)
        if m.group(3):
            cur.comments[cid] = m.group(3)
    return header, sections


def build_section(sec: Section, pool: set[int], universe: set[int], names: dict[int, str],
                  alts: set[int], tokens: set[int]) -> list[str]:
    forbidden: dict[int, str] = {}
    limited: list[int] = []
    semi: list[int] = []
    dropped: list[int] = []

    for cid, lim in sec.limits.items():
        if cid in alts or cid in tokens:
            continue
        if cid in pool:
            if lim == 0:
                forbidden[cid] = sec.comments.get(cid, "")
            elif lim == 1:
                limited.append(cid)
            elif lim == 2:
                semi.append(cid)
        elif lim in (1, 2):
            dropped.append(cid)
            forbidden[cid] = sec.comments.get(cid, "")

    for cid in universe - pool - alts - tokens:
        forbidden.setdefault(cid, "")

    def fmt(cid: int, lim: int, name: str) -> str:
        return f"{sec.raw.get(cid, str(cid))} {lim}" + (f" -- {name}" if name else "")

    out = [sec.markers["forbidden"]]
    for cid in sorted(forbidden):
        # 环境外禁卡只写卡号：卡名来自 cards.cdb，写进去会让输出依赖旧表里有没有这一行。
        out.append(fmt(cid, 0, forbidden[cid]))
    out.append(sec.markers["limit"])
    for cid in sorted(limited):
        out.append(fmt(cid, 1, sec.comments.get(cid) or names.get(cid, "")))
    out.append(sec.markers["semi"])
    for cid in sorted(semi):
        out.append(fmt(cid, 2, sec.comments.get(cid) or names.get(cid, "")))

    env_forbidden = sum(1 for c in forbidden if c in pool)
    sec.stats = {
        "pool": len(pool),
        "pool_alts": len(pool & alts),
        "pool_tokens": len(pool & tokens),
        "forbidden": len(forbidden),
        "env_forbidden": env_forbidden,
        "ext_forbidden": len(forbidden) - env_forbidden,
        "limit": len(limited),
        "semi": len(semi),
        "dropped": dropped,
    }
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="重建 TTT-MIX 合并禁限卡表")
    ap.add_argument("--cards", required=True, help="全集卡库 cards.cdb")
    ap.add_argument("--rules", required=True, help="分段与卡池配置 json")
    ap.add_argument("--lflist", required=True, help="现有 lflist.conf，提供限/准限与排版风格")
    ap.add_argument("--out", required=True)
    ap.add_argument("--report", help="输出 markdown 报告")
    ap.add_argument("--no-keep-existing", action="store_true",
                    help="只以 cards.cdb 为全集；默认并入旧表卡号，防上游缺卡导致误放行")
    args = ap.parse_args()

    rules = json.loads(Path(args.rules).read_text(encoding="utf-8"))
    base = Path(args.rules).resolve().parent

    def resolve(p: str) -> Path:
        return (base / p).resolve() if not Path(p).is_absolute() else Path(p).resolve()

    sections = rules["sections"]
    declared = {resolve(p) for r in sections for p in r["pools"]}
    declared |= {resolve(p) for p in rules.get("aux", [])}
    check_declared(declared)

    header, old_sections = parse_lflist(Path(args.lflist))

    known = read_ids([args.cards, *sorted(declared)])
    if not known:
        sys.exit("[错误] 全集卡库为空，检查 --cards 路径")
    # 旧表卡号也计入全集：上游一时缺卡时不会把它放出来。
    universe = set(known)
    if not args.no_keep_existing:
        universe |= set().union(*[set(s.limits) for s in old_sections]) if old_sections else set()

    names = read_names(Path(args.cards))
    alts = read_alts(Path(args.cards))
    tokens = read_tokens(Path(args.cards))
    check_counts(len(universe), len(alts), rules.get("sanity"))
    old_by_title = {s.title: s for s in old_sections}

    lines: list[str] = list(header)
    rows: list[str] = []   # 每个分段一行，最后拼成一张表
    notes: list[str] = []

    for rule in sections:
        title = rule["title"]
        pool = read_ids([resolve(p) for p in rule["pools"]])
        if not pool:
            sys.exit(f"[错误] 分段 {title} 的卡池为空")
        sec = old_by_title.get(title) or Section(title)

        new_ids = sorted((universe - pool - alts - tokens) - set(sec.limits))
        lines.append(f"!{title}")
        lines.extend(build_section(sec, pool, universe, names, alts, tokens))
        lines.append("")
        st = sec.stats

        rows.append(f"| {title} | {st['pool']} | {st['pool_alts']} / {st['pool_tokens']} | "
                    f"{st['forbidden']}（{st['env_forbidden']} + {st['ext_forbidden']}） | "
                    f"{st['limit']} | {st['semi']} | {len(new_ids)} |")
        if new_ids:
            names_new = "、".join(f"{names.get(i) or '?'}({i})" for i in new_ids[:20])
            notes.append(f"> {title} 新增禁卡 {len(new_ids)} 张：{names_new}"
                         + ("……" if len(new_ids) > 20 else ""))
        ghost = sorted(set(sec.limits) - known)
        if ghost:
            notes.append(f"> {title} 表内有 {len(ghost)} 个卡号不在当前卡库"
                         f"（上游已删卡，按旧表保留），示例 {ghost[:5]}")
        for cid in st["dropped"]:
            print(f"[提示] {title}: {cid} 已不在卡池，改为禁卡", file=sys.stderr)

    # 原文件结尾没有换行，跟着保持，否则每次都会多出一条无意义 diff
    src = Path(args.lflist)
    tail = "\n" if (not src.is_file() or src.read_bytes().endswith(b"\n")) else ""
    with open(args.out, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines).rstrip() + tail)

    summary = "\n".join([
        "| 分段 | 卡池 | 异画 / 衍生物 | 禁卡（环境内 + 环境外） | 限制 | 准限 | 新增禁卡 |",
        "|---|---|---|---|---|---|---|",
        *rows,
    ])
    if notes:
        summary += "\n\n" + "\n".join(notes)
    print(summary)
    if args.report:
        with open(args.report, "w", encoding="utf-8", newline="\n") as f:
            f.write(f"## 禁限表重建\n\n"
                    f"- 全集 `{Path(args.cards).name}` {len(universe)} 张"
                    f"（剔除异画 {len(alts)}、衍生物 {len(tokens)} 后 "
                    f"{len(universe) - len(alts) - len(tokens)} 张）\n\n" + summary + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
