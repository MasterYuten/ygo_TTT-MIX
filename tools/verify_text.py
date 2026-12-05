#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""卡片同步守门：与上游 cards.cdb、改动前副本逐字段比对，任一项不过就 exit 1。

1. datas 必须等于上游（上游查无的卡保持基线原样）；
2. datas 与 texts 的卡号集合必须一致，texts 集合不变、str1~16 零改动；
3. 每张卡 desc 的头部装饰与尾部环境标记逐字保留（标记被挤到中间后整行丢失也算错）；
4. 上游有这张卡时 name 与正文必须等于上游，上游查无时不得改动；
5. 所有登记的卡库 desc 必须是纯 CRLF；
6. 文本与字段的改动张数（按卡号去重）分别不超过上限。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from sync_text import load_cards, norm_nl, split_desc, MARK_ANY


def connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    return con


def table_rows(con: sqlite3.Connection, table: str) -> dict[int, tuple]:
    cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
    idx = cols.index("id")
    return {int(row[idx]): tuple(row) for row in con.execute(f"SELECT * FROM {table}")}


def not_crlf(desc: str) -> bool:
    d = desc or ""
    crlf = d.count("\r\n")
    return d.count("\n") != crlf or d.count("\r") != crlf


def main() -> int:
    ap = argparse.ArgumentParser(description="卡片同步后的守门检查")
    ap.add_argument("--cards", required=True)
    ap.add_argument("--rules", required=True)
    ap.add_argument("--baseline", required=True, help="改动前 cdb 的副本目录")
    ap.add_argument("--max-changes", type=int, default=200)
    ap.add_argument("--max-datas", type=int, default=300)
    args = ap.parse_args()

    rules_path = Path(args.rules).resolve()
    rules = json.loads(rules_path.read_text(encoding="utf-8"))
    targets = [(rules_path.parent / p).resolve() for p in rules.get("card_sync", [])]
    if not targets:
        sys.exit("[错误] lflist-rules.json 里没有 card_sync")
    base_dir = Path(args.baseline)

    up_cols, cards = load_cards(Path(args.cards))
    up_pos = {c: i for i, c in enumerate(up_cols)}
    errors: list[str] = []
    text_ids: set[int] = set()
    data_ids: set[int] = set()

    for target in targets:
        base = base_dir / target.name
        if not base.is_file():
            errors.append(f"{target.name}：基线副本缺失（{base}）")
            continue

        cur, old = connect(target), connect(base)
        try:
            ok = cur.execute("PRAGMA integrity_check").fetchone()[0]
            if ok != "ok":
                errors.append(f"{target.name}：integrity_check = {ok}")

            dcols = [r[1] for r in cur.execute("PRAGMA table_info(datas)")]
            di = {c: n for n, c in enumerate(dcols)}
            data_cols = [c for c in dcols if c != "id"]
            if set(data_cols) != set(up_cols):
                errors.append(f"{target.name}：datas 列与上游不一致 "
                              f"（{sorted(set(data_cols) ^ set(up_cols))}）")
                continue
            old_data = table_rows(old, "datas")
            new_data = table_rows(cur, "datas")
            if set(old_data) != set(new_data):
                errors.append(f"{target.name}：datas 卡号集合变化 "
                              f"（+{len(set(new_data) - set(old_data))} "
                              f"-{len(set(old_data) - set(new_data))}）")

            tcols = [r[1] for r in cur.execute("PRAGMA table_info(texts)")]
            old_texts = table_rows(old, "texts")
            new_texts = table_rows(cur, "texts")
            if set(old_texts) != set(new_texts):
                errors.append(f"{target.name}：texts 卡号集合变化 "
                              f"（+{len(set(new_texts) - set(old_texts))} "
                              f"-{len(set(old_texts) - set(new_texts))}）")
                continue
            i_name, i_desc = tcols.index("name"), tcols.index("desc")
            str_cols = [i for i, c in enumerate(tcols) if c.startswith("str")]

            if set(new_data) != set(new_texts):
                errors.append(f"{target.name}：datas 与 texts 卡号集合不一致"
                              f"（仅 datas {len(set(new_data) - set(new_texts))} 张、"
                              f"仅 texts {len(set(new_texts) - set(new_data))} 张）")

            for cid, old_row in old_texts.items():
                new_row = new_texts[cid]
                if any(old_row[i] != new_row[i] for i in str_cols):
                    errors.append(f"{target.name} {cid}：str 字段被改动")
                    continue

                old_d, new_d = old_data.get(cid), new_data.get(cid)
                if old_d is not None and new_d is not None:
                    if any(new_d[di[c]] != old_d[di[c]] for c in data_cols):
                        data_ids.add(cid)
                    if cid not in cards:
                        if new_d != old_d:
                            errors.append(f"{target.name} {cid}：上游查无此卡却被改动字段")
                    else:
                        up = cards[cid][2]
                        bad = [c for c in data_cols if new_d[di[c]] != up[up_pos[c]]]
                        if bad:
                            errors.append(f"{target.name} {cid}：字段未跟上上游"
                                          f"（{'、'.join(bad)}）")

                old_name, old_desc = old_row[i_name] or "", old_row[i_desc] or ""
                new_name, new_desc = new_row[i_name] or "", new_row[i_desc] or ""
                if (old_name, norm_nl(old_desc)) != (new_name, norm_nl(new_desc)):
                    text_ids.add(cid)

                head_o, _, tail_o = split_desc(old_desc)
                head_n, body_n, tail_n = split_desc(new_desc)
                if head_o != head_n:
                    errors.append(f"{target.name} {cid}：头部装饰被破坏")
                if tail_o != tail_n:
                    errors.append(f"{target.name} {cid}：环境标记被破坏"
                                  f"（{tail_o!r} → {tail_n!r}）")
                # 标记不在末尾时 tail 两边都是空，只能靠宽松匹配兜住「被吃掉」
                if sorted(MARK_ANY.findall(old_desc)) != sorted(MARK_ANY.findall(new_desc)):
                    errors.append(f"{target.name} {cid}：★ 环境标记丢失或被改写"
                                  f"（{MARK_ANY.findall(old_desc)} → "
                                  f"{MARK_ANY.findall(new_desc)}）")

                if cid not in cards:
                    if (old_name, norm_nl(old_desc)) != (new_name, norm_nl(new_desc)):
                        errors.append(f"{target.name} {cid}：上游查无此卡却被改动")
                    continue
                exp_name, exp_body = cards[cid][0], cards[cid][1]
                if new_name != exp_name:
                    errors.append(f"{target.name} {cid}：卡名未跟上上游"
                                  f"（{new_name!r} ≠ {exp_name!r}）")
                if body_n != norm_nl(exp_body).strip("\n"):
                    errors.append(f"{target.name} {cid}：正文不等于上游 desc")
        finally:
            cur.close()
            old.close()

    for name in rules.get("text_normalize", []):
        p = (rules_path.parent / name).resolve()
        if not p.is_file():
            continue
        con = connect(p)
        try:
            bad = [cid for cid, d in con.execute("SELECT id, desc FROM texts")
                   if not_crlf(d)]
        finally:
            con.close()
        if bad:
            errors.append(f"{p.name}：{len(bad)} 张 desc 不是纯 CRLF（如 {bad[:5]}）")

    if len(text_ids) > args.max_changes:
        errors.append(f"文本改动 {len(text_ids)} 张，超过单次上限 {args.max_changes}")
    if len(data_ids) > args.max_datas:
        errors.append(f"字段改动 {len(data_ids)} 张，超过单次上限 {args.max_datas}")

    if errors:
        print("[错误] 卡片守门未通过：", file=sys.stderr)
        for e in errors[:50]:
            print(f"  - {e}", file=sys.stderr)
        if len(errors) > 50:
            print(f"  …共 {len(errors)} 条", file=sys.stderr)
        return 1

    print(f"[ok] 卡片守门通过：文本改动 {len(text_ids)} 张、字段改动 {len(data_ids)} 张；"
          f"str 零改动、标记与行尾合规")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
