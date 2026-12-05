#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""build_lflist / verify_lflist 共用：异画识别与数量兜底。

客户端的禁限表查询先按 alias 换成原卡号（MDPro3 Banlist.GetQuantity、老 YGOPro
get_duel_code，EDOPro 非白名单模式下查不到自身就回落 alias），所以异画自己的
卡号写进 lflist 没有任何作用，只会误伤——EDOPro 会先命中自身卡号而真的禁掉它。
"""
from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

MARKER_RE = re.compile(r"\s*★[^\n]*环境\s*$")
TYPE_TOKEN = 0x4000

# 合理性区间：上游卡库或异画判定一旦异常（字段改名、texts 缺失），差集会跟着失真。
# 游戏扩容后在这里改，不用动代码。
DEFAULT_SANITY = {"universe": [10000, 30000], "alts": [400, 1200]}


def norm(text: str | None) -> str:
    return MARKER_RE.sub("", (text or "").replace("\r\n", "\n").replace("\r", "\n")).strip()


def check_counts(n_universe: int, n_alts: int, sanity: dict | None = None) -> None:
    s = {**DEFAULT_SANITY, **(sanity or {})}
    lo, hi = s["universe"]
    if not lo <= n_universe <= hi:
        sys.exit(f"[错误] 全集 {n_universe} 张，超出合理区间 {lo}~{hi}。\n"
                 f"确认数据无误的话，改 tools/lflist-rules.json 里的 sanity.universe")
    lo, hi = s["alts"]
    if not lo <= n_alts <= hi:
        sys.exit(f"[错误] 识别到异画 {n_alts} 张，超出合理区间 {lo}~{hi}。\n"
                 f"确认数据无误的话，改 tools/lflist-rules.json 里的 sanity.alts；"
                 f"数量明显偏少时优先怀疑 alias/文本比对失效")


def check_declared(declared: set[Path]) -> None:
    """声明过的 cdb 所在目录里，不许有没登记的 cdb——否则它会被当成环境外卡全禁。"""
    missing: list[Path] = []
    for folder in {p.parent for p in declared}:
        missing += sorted({q.resolve() for q in folder.glob("*.cdb")} - declared)
    if not missing:
        return
    names = "\n  ".join(p.name for p in missing)
    sys.exit(f"[错误] 以下 cdb 没登记在 lflist-rules.json（pools 或 aux）：\n  {names}\n"
             f"未登记会被当成环境外卡，全部分段禁用")


MANUAL_HEAD = "## ⚠️ 需人工处理"
MANUAL_INTRO = "> 下面这些本流程**不会自动改**，脚本也不猜语义，请人工逐项判断。"


def manual_block(fragments: list[str]) -> str:
    """把「需人工处理」的各小节拼成一段；全部为空返回空串。

    各脚本自己只产出 `### 小节`，由调用方决定是合并到 PR 最前面（工作流），
    还是就地拼成一整段（本地不带 --manual-report 时）。
    """
    parts = [f.strip("\n") for f in fragments if f and f.strip()]
    if not parts:
        return ""
    return "\n".join([MANUAL_HEAD, "", MANUAL_INTRO, "", "\n\n".join(parts)]) + "\n"


def open_cdb(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)


def read_alts(path: Path) -> set[int]:
    """严格异画：alias 指向另一张卡，且类型/攻守/星级/种族/属性/卡名/文本全同。"""
    con = open_cdb(path)
    try:
        rows = {
            int(r[0]): r
            for r in con.execute(
                "SELECT d.id, d.alias, d.type, d.atk, d.def, d.level, d.race, d.attribute,"
                " t.name, t.desc FROM datas d JOIN texts t USING(id)"
            )
        }
    finally:
        con.close()

    alts: set[int] = set()
    for cid, row in rows.items():
        base = rows.get(int(row[1] or 0))
        if not base or int(row[2]) & TYPE_TOKEN:
            continue
        if row[2:8] == base[2:8] and row[8] == base[8] and norm(row[9]) == norm(base[9]):
            alts.add(cid)
    return alts


def read_tokens(path: Path) -> set[int]:
    """衍生物：不能放进卡组，不需要禁限条目。"""
    con = open_cdb(path)
    try:
        return {int(r[0]) for r in con.execute("SELECT id FROM datas WHERE type & 0x4000")}
    finally:
        con.close()
