#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把上游 cards.cdb 的卡片字段、卡名与效果文本同步进环境卡池（1-4 号库）。

- datas：除 id 外整行按上游覆盖（setcode/type/atk/def 等一并对齐）；
- texts：只改 name 与 desc，str1~16 不碰；
- desc 的头部装饰（4 号库的 AI 前缀）与尾部环境标记（★…环境）原样保留；
- 上游查无此码的卡（自定义卡）两表都不动；
- 5/6 号库是覆盖层，不参与同步，只在报告里提示维护者人工判断。
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

from lflist_common import manual_block

AI_PREFIX = "【AI专用卡】"
MARK_RE = re.compile(r"\n*★[^\n]*环境\s*$")
# 标记不在末尾（如有人手工追加了一行）时 split_desc 认不出它，这里留一份宽松匹配给守门用
MARK_ANY = re.compile(r"★[^\n]*?环境")
OVERLAYS = ("5_", "6_")
# PR 正文的长度上限：字段对照与逐卡 diff 各自留一个口子，超出的落到 --detail-report
DATA_ROWS_MAX = 80
DIFF_LINES_MAX = 60

# 会改变对局强度的字段：变化多为源数，报告里单独告警
STAT_FIELDS = {"type", "atk", "def", "level", "race", "attribute"}
FIELD_LABEL = {
    "ot": "OT 标记", "alias": "同名/异画指向", "setcode": "字段码",
    "type": "类型", "atk": "攻击力", "def": "守备力", "level": "等级",
    "race": "种族", "attribute": "属性", "category": "效果分类",
}


def norm_nl(s: str | None) -> str:
    """行尾折叠成 \\n，用于内容比对。"""
    return (s or "").replace("\r\n", "\n").replace("\r", "\n")


def split_desc(desc: str) -> tuple[str, str, str]:
    """拆成（头部装饰, 正文, 尾部环境标记），统一按 \\n 处理。"""
    d = norm_nl(desc)
    head = ""
    if d.startswith(AI_PREFIX):
        i = d.find("\n")
        head, d = (d[: i + 1], d[i + 1 :]) if i >= 0 else (d, "")
    tail = ""
    m = MARK_RE.search(d)
    if m:
        tail, d = d[m.start() :], d[: m.start()]
    return head, d.strip("\n"), tail


def rebuild(old_desc: str, new_body: str, nl: str = "\r\n") -> str:
    """头部装饰 + 上游正文 + 尾部标记，行尾用 nl。"""
    head, _, tail = split_desc(old_desc)
    body = norm_nl(new_body).strip("\n")
    return f"{head}{body}{tail}".replace("\n", nl)


def connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    return con


def text_changed(c: dict) -> bool:
    return c["name_new"] != c["name_old"] or c["desc_new"] != c["desc_old"]


def summarize(planned):
    """按卡号去重统计，同时给出库内记录数（同一张卡可能在多个池里各改一次）。"""
    t_ids = {c["id"] for i in planned for c in i["changes"] if text_changed(c)}
    d_ids = {c["id"] for i in planned for c in i["changes"] if c["data_diffs"]}
    t_rec = sum(1 for i in planned for c in i["changes"] if text_changed(c))
    d_rec = sum(1 for i in planned for c in i["changes"] if c["data_diffs"])
    return t_ids, d_ids, t_rec, d_rec


def change_kinds(c: dict) -> str:
    """这次改了什么：卡名 / 效果文本 / 卡片字段。"""
    return "、".join(x for x, f in (
        ("卡名", c["name_new"] != c["name_old"]),
        ("效果文本", c["desc_new"] != c["desc_old"]),
        ("卡片字段", bool(c["data_diffs"]))) if f)


def overlay_hits(planned, overlays) -> list[tuple[dict, str]]:
    """改动卡里同时出现在 5/6 号库的，按卡号去重后返回（同一张卡可能在多个池里各改一次）。"""
    hits: dict[int, tuple[dict, str]] = {}
    for c in (c for i in planned for c in i["changes"]):
        where = "、".join(n for n, ids in overlays.items() if c["id"] in ids)
        if where and c["id"] not in hits:
            hits[c["id"]] = (c, where)
    return list(hits.values())


def manual_fragment(planned, overlays) -> str:
    """「需人工处理」里的覆盖层小节：本次改的卡同时也在 5/6 号库。没有命中返回空串。"""
    hit = overlay_hits(planned, overlays)
    if not hit:
        return ""
    lines = [f"### 覆盖层文本命中（{len(hit)} 张）", "",
             "这些卡本次在 1-4 号库里改了，同时也在覆盖层里。覆盖层要不要跟着改由你判断"
             "（源数改效果 → `5_Neweffect`；简中先行 → `6_SC_Newtext`），本流程不写这两库。",
             "",
             "| 卡号 | 卡名 | 所在覆盖层 | 本次改动 |", "|---|---|---|---|"]
    lines += [f"| {c['id']} | {c['name_new']} | {where} | {change_kinds(c)} |"
              for c, where in hit]
    return "\n".join(lines)


def data_cols(con: sqlite3.Connection) -> list[str]:
    return [r[1] for r in con.execute("PRAGMA table_info(datas)") if r[1] != "id"]


def load_cards(path: Path):
    """返回（datas 列名, {卡号: (卡名, 效果文本, datas 值元组)}）。"""
    con = connect(path)
    try:
        cols = data_cols(con)
        data = {int(r["id"]): (r["name"] or "", r["desc"] or "",
                               tuple(r[c] for c in cols))
                for r in con.execute(
                    f"SELECT t.id, t.name, t.desc, {', '.join('d.' + c for c in cols)} "
                    f"FROM texts t JOIN datas d ON d.id = t.id")}
        return cols, data
    finally:
        con.close()


def load_ids(path: Path) -> set[int]:
    con = connect(path)
    try:
        return {int(r[0]) for r in con.execute("SELECT id FROM texts")}
    finally:
        con.close()


def diff_block(old: str, new: str, limit: int | None = 60) -> list[str]:
    """改前/改后逐行差异。只留增删与上下文行，不带 diff 的文件头与行号。"""
    if old == new:
        return []
    lines = list(difflib.unified_diff(
        norm_nl(old).split("\n"), norm_nl(new).split("\n"), lineterm="", n=2))
    body = lines[2:]
    if sum(1 for x in body if x.startswith("@@")) == 1:
        body = [x for x in body if not x.startswith("@@")]
    if limit is not None and len(body) > limit:
        body = body[:limit] + [f"…（diff 共 {len(body)} 行，已截断）"]
    return body


def plan(targets, cols, cards):
    """逐卡算出改动，不写库。"""
    pos = {c: i for i, c in enumerate(cols)}  # 按列名取上游值，不依赖列顺序
    out = []
    for target in targets:
        con = connect(target)
        try:
            tcols = data_cols(con)
            if set(tcols) != set(cols):
                sys.exit(f"[错误] {target.name} 的 datas 列与上游不一致："
                         f"{sorted(set(tcols) ^ set(cols))}")
            changes, missing = [], 0
            rows = con.execute(
                f"SELECT t.id, t.name, t.desc, {', '.join('d.' + c for c in tcols)} "
                f"FROM texts t JOIN datas d ON d.id = t.id")
            for row in rows:
                cid = int(row["id"])
                if cid not in cards:
                    missing += 1
                    continue
                up_name, up_desc, up_data = cards[cid]
                data_diffs = [{"col": c, "old": row[c], "new": up_data[pos[c]]}
                              for c in tcols if row[c] != up_data[pos[c]]]
                old_name, old_desc = row["name"] or "", row["desc"] or ""
                new_desc = rebuild(old_desc, up_desc)
                if not (data_diffs or up_name != old_name or new_desc != old_desc):
                    continue
                changes.append({
                    "id": cid, "file": target.name,
                    "name_old": old_name, "name_new": up_name,
                    "desc_old": old_desc, "desc_new": new_desc,
                    "data_diffs": data_diffs,
                })
            out.append({"target": target, "changes": changes, "missing": missing})
        finally:
            con.close()
    return out


def apply(planned) -> None:
    """按 plan 的结果写库，并逐库 integrity_check。"""
    for item in planned:
        changes = item["changes"]
        if not changes:
            continue
        target = item["target"]
        con = connect(target)
        try:
            for c in changes:
                if c["data_diffs"]:
                    sets = ", ".join(f"{d['col']}=?" for d in c["data_diffs"])
                    con.execute(f"UPDATE datas SET {sets} WHERE id=?",
                                (*[d["new"] for d in c["data_diffs"]], c["id"]))
                if text_changed(c):
                    con.execute("UPDATE texts SET name=?, desc=? WHERE id=?",
                                (c["name_new"], c["desc_new"], c["id"]))
            con.commit()
            ok = con.execute("PRAGMA integrity_check").fetchone()[0]
            if ok != "ok":
                raise RuntimeError(f"{target.name} integrity_check 失败: {ok}")
        finally:
            con.close()


def render(planned, dry, over_text, over_data, max_text, max_data,
           cards_n, src) -> str:
    done = "待改" if (dry or over_text or over_data) else "已改"
    t_ids, d_ids, t_rec, d_rec = summarize(planned)
    lines = ["## 卡片同步（字段 / 卡名 / 效果文本）", "",
             f"- 上游卡库 {cards_n} 张，来源 `{src}`"]
    for i in planned:
        t = sum(1 for c in i["changes"] if text_changed(c))
        d = sum(1 for c in i["changes"] if c["data_diffs"])
        if t or d:
            parts = [f"文本{done} {t} 张" if t else "", f"字段{done} {d} 张" if d else ""]
            lines.append(f"- {i['target'].name}：" + "、".join(p for p in parts if p))
    if not (t_ids or d_ids):
        lines.append("- 各卡池均已与上游一致，无改动")
    missing = sum(i["missing"] for i in planned)
    if missing:
        lines.append(f"- 上游查无此码（自定义卡）保持原样 {missing} 条")
    if t_ids or d_ids:
        lines.append(f"- 合计{done} **{len(t_ids | d_ids)} 张卡**"
                     f"（文本 {len(t_ids)}、字段 {len(d_ids)}；库内记录 {t_rec + d_rec} 条；"
                     f"单次上限 文本 {max_text} / 字段 {max_data}）")
    lines.append("")

    if over_text or over_data:
        why = "、".join(x for x, f in (("文本", over_text), ("字段", over_data)) if f)
        lines += [f"> ⚠️ {why}改动超过单次上限，本次**没有写库**。"
                  "确认无误后调大上限重跑。", ""]

    data_rows = [(c, d) for i in planned for c in i["changes"] for d in c["data_diffs"]]
    if data_rows:
        cnt = Counter(d["col"] for _, d in data_rows)
        lines += ["### 卡片字段变更", "",
                  "| 字段 | 张数 | 说明 |", "|---|---|---|"]
        for col, n in cnt.most_common():
            lines.append(f"| `{col}` | {n} | {FIELD_LABEL.get(col, '')} |")
        lines.append("")

        stat = [(c, d) for c, d in data_rows if d["col"] in STAT_FIELDS]
        if stat:
            lines += ["> ⚠️ 检出**卡片素质变更**（类型/攻守/等级/种族/属性），"
                      "通常意味着源数，请确认老环境是否该跟随：", ">"]
            for c, d in stat[:20]:
                lines.append(f"> - {c['id']} {c['name_new']}：`{d['col']}` "
                             f"{d['old']} → {d['new']}")
            lines.append("")

        lines += [f"#### 逐行对照（{len(data_rows)} 行）", "",
                  "| 卡号 | 卡名 | 卡池 | 字段 | 改前 → 改后 |", "|---|---|---|---|---|"]
        for c, d in data_rows[:DATA_ROWS_MAX]:
            flag = "⚠️ " if d["col"] in STAT_FIELDS else ""
            lines.append(f"| {c['id']} | {c['name_new']} | {c['file']} | "
                         f"{flag}`{d['col']}` | {d['old']} → {d['new']} |")
        if len(data_rows) > DATA_ROWS_MAX:
            lines.append(f"| … | | | | 共 {len(data_rows)} 行，已截断（完整表见运行 Artifact） |")
        lines.append("")

    text_changes = [c for i in planned for c in i["changes"] if text_changed(c)]
    if text_changes:
        lines += ["### 卡名与效果文本", "", "| 卡号 | 卡名 | 卡池 | 卡名 | 效果文本 |",
                  "|---|---|---|---|---|"]
        for c in text_changes:
            lines.append(f"| {c['id']} | {c['name_new']} | {c['file']} | "
                         f"{'改' if c['name_new'] != c['name_old'] else '—'} | "
                         f"{'改' if c['desc_new'] != c['desc_old'] else '—'} |")
        lines += ["", f"#### 逐卡明细（{len(text_changes)} 张）", ""]
        for c in text_changes:
            lines += [f"**{c['id']} {c['name_new']}**（`{c['file']}`）"]
            if c["name_new"] != c["name_old"]:
                lines += ["", f"- 卡名：`{c['name_old']}` → `{c['name_new']}`"]
            if c["desc_new"] != c["desc_old"]:
                lines += ["", "```diff"] + diff_block(c["desc_old"], c["desc_new"]) + ["```"]
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def data_rows_of(planned) -> list[tuple[dict, dict]]:
    return [(c, d) for i in planned for c in i["changes"] for d in c["data_diffs"]]


def text_changes_of(planned) -> list[dict]:
    return [c for i in planned for c in i["changes"] if text_changed(c)]


def needs_detail(planned) -> bool:
    """正文里是否真有被截断的明细——没有就不写 detail 文件，免得 Artifact 里全是空表。"""
    if len(data_rows_of(planned)) > DATA_ROWS_MAX:
        return True
    return any(c["desc_new"] != c["desc_old"]
               and len(diff_block(c["desc_old"], c["desc_new"], None)) > DIFF_LINES_MAX
               for c in text_changes_of(planned))


def detail_report(planned) -> str:
    """全量明细：正文里被截断的两处（字段逐行对照、逐卡 diff）在这里一行不砍。"""
    data_rows = data_rows_of(planned)
    text_changes = text_changes_of(planned)
    lines = ["## 卡片同步：全量明细", ""]
    if data_rows:
        lines += [f"### 卡片字段逐行对照（全量 {len(data_rows)} 行）", "",
                  "| 卡号 | 卡名 | 卡池 | 字段 | 改前 → 改后 |", "|---|---|---|---|---|"]
        lines += [f"| {c['id']} | {c['name_new']} | {c['file']} | `{d['col']}` | "
                  f"{d['old']} → {d['new']} |" for c, d in data_rows]
        lines.append("")
    if text_changes:
        lines += [f"### 逐卡文本 diff（全量 {len(text_changes)} 张）", ""]
        for c in text_changes:
            lines += [f"**{c['id']} {c['name_new']}**（`{c['file']}`）", ""]
            if c["name_new"] != c["name_old"]:
                lines += [f"- 卡名：`{c['name_old']}` → `{c['name_new']}`", ""]
            if c["desc_new"] != c["desc_old"]:
                lines += ["```diff"] + diff_block(c["desc_old"], c["desc_new"], None) + ["```", ""]
    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="同步上游卡片字段、卡名与效果文本到环境卡池")
    ap.add_argument("--cards", required=True, help="上游 cards.cdb")
    ap.add_argument("--rules", required=True, help="tools/lflist-rules.json")
    ap.add_argument("--report")
    ap.add_argument("--manual-report",
                    help="另存一份「需人工处理」小节，由工作流与其他待办合并到 PR 正文最前面")
    ap.add_argument("--detail-report",
                    help="正文明细被截断时，把全量字段对照与逐卡 diff 另存到这里（Artifact 用）")
    ap.add_argument("--max-changes", type=int, default=200,
                    help="单次允许改动的文本张数上限，超过则整批不写库")
    ap.add_argument("--max-datas", type=int, default=300,
                    help="单次允许改动的字段张数上限，超过则整批不写库")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    rules_path = Path(args.rules).resolve()
    rules = json.loads(rules_path.read_text(encoding="utf-8"))
    targets = [(rules_path.parent / p).resolve() for p in rules.get("card_sync", [])]
    if not targets:
        sys.exit("[错误] lflist-rules.json 里没有 card_sync")
    for p in targets:
        if not p.is_file():
            sys.exit(f"[错误] 找不到卡池文件 {p}")

    overlays = {p.name: load_ids(p) for p in targets[0].parent.glob("*.cdb")
                if p.name.startswith(OVERLAYS)}

    cols, cards = load_cards(Path(args.cards))
    planned = plan(targets, cols, cards)
    t_ids, d_ids, _, _ = summarize(planned)
    over_text = len(t_ids) > args.max_changes
    over_data = len(d_ids) > args.max_datas

    if not args.dry_run and not (over_text or over_data):
        apply(planned)

    text = render(planned, args.dry_run, over_text, over_data,
                  args.max_changes, args.max_datas, len(cards), Path(args.cards).name)
    frag = manual_fragment(planned, overlays)
    if args.manual_report:
        # 单独成文件，工作流把它和异画那边的待办合成一节贴到最前面
        Path(args.manual_report).write_text(frag + "\n" if frag else "",
                                            encoding="utf-8", newline="\n")
    else:
        text = manual_block([frag]) + text
    print(text)
    if args.report:
        Path(args.report).write_text(text, encoding="utf-8", newline="\n")
    # 只在正文真被截断时写，避免每轮都产出一份与正文相同的 Artifact
    if args.detail_report and needs_detail(planned):
        Path(args.detail_report).write_text(detail_report(planned),
                                            encoding="utf-8", newline="\n")

    if over_text or over_data:
        print(f"[中止] 文本 {len(t_ids)} 张（上限 {args.max_changes}）、"
              f"字段 {len(d_ids)} 张（上限 {args.max_datas}），未写库", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
