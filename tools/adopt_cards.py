#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把异画（同一张卡的另一个编号）收进对应的环境卡池 cdb，并补卡图。

判定只看 alias：
  alias 指向池内某张卡，且 卡名/类型/攻/守/星/种族/属性 全同、文本（去 ★XX环境）逐字相同 → 收录
  上述字段全同但文本不同 → 存疑（可能是官方改订，收进去会把新效果带进老环境）
  alias 指向池内但数据不同 → 存疑（"规则上当作"的另一张卡，是否该进环境要人判断）
  type 含 0x4000 → 衍生物，跳过

写库时 datas 取自 cards.cdb，texts 取自目标库里那张本体（连环境标记一起复制）。

5 号库（源数对照）是唯一会被写入的覆盖层：只要异画的本体在 5 号库，就镜像一份过去，
**datas 与 texts 都整行复制 5 号库那张本体**，只换 id（alias 例外，见 mirror_values）。
不掺上游 datas——上游随时可能改 setcode/ot/素质，掺进来就会出现「新数据 + 老效果对照」
的自相矛盾行。两处触发——本次新收录的异画，以及池内已有异画每轮补齐一次（修漂移）。
4 号、6 号库一行都不写；本体在 6 号库却缺异画行的，进 PR 顶部的「需人工处理」待办。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import urllib.request
from pathlib import Path

from lflist_common import TYPE_TOKEN, manual_block, norm

STATS = ("name", "type", "atk", "def", "level", "race", "attribute")
# 只有这个源有异画图；ygoprodeck 对异画要么 404，要么给普通卡图，不能用来兜底。
PIC_SOURCES = ("https://cdn.233.momobako.com/ygopro/pics/{id}.jpg",)
# 覆盖层前缀：5 号库由本脚本镜像写入，6 号库只检查缺行
MIRROR_PREFIX = "5_"
HINT_PREFIX = "6_"
MIRROR_LABEL = {"new": "新写入", "update": "已更新", "same": "已存在一致", "skip": "跳过"}


def identity(row) -> tuple:
    """异画判定：数据全同且文本逐字相同（★环境标记已去掉）。"""
    return tuple(row[f] for f in STATS) + (norm(row["desc"]),)


def same_stats(a, b) -> bool:
    """同名同数据 = 同一张卡的另一个编号。文本不比：异画该显示本体的对照文本。"""
    return all(a[f] == b[f] for f in STATS)


def connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    return con


def load_cards(path: Path) -> dict[int, sqlite3.Row]:
    con = connect(path)
    try:
        return {int(r["id"]): r for r in con.execute(
            "SELECT d.*, t.name, t.desc FROM datas d JOIN texts t USING(id)")}
    finally:
        con.close()


def load_pool(paths: list[Path]) -> tuple[dict[int, Path], dict[int, sqlite3.Row]]:
    owner: dict[int, Path] = {}
    rows: dict[int, sqlite3.Row] = {}
    for p in paths:
        con = connect(p)
        try:
            for r in con.execute("SELECT d.*, t.name, t.desc FROM datas d JOIN texts t USING(id)"):
                cid = int(r["id"])
                if cid not in rows:
                    owner[cid] = p
                    rows[cid] = r
        finally:
            con.close()
    return owner, rows


def load_layer(rules_path: Path, rules: dict,
               prefix: str) -> tuple[Path | None, dict[int, sqlite3.Row]]:
    """按文件名前缀从 rules.aux 里取一个覆盖层：{卡号: 行}，texts 取全列供整行复制。"""
    for p in rules.get("aux", []):
        path = (rules_path.parent / p).resolve()
        if not path.name.startswith(prefix):
            continue
        if not path.is_file():
            raise SystemExit(f"[错误] 找不到覆盖层 {path}")
        con = connect(path)
        try:
            tcols = [r[1] for r in con.execute("PRAGMA table_info(texts)") if r[1] != "id"]
            rows = {int(r["id"]): r for r in con.execute(
                f"SELECT d.*, {', '.join('t.' + c for c in tcols)} "
                f"FROM datas d JOIN texts t USING(id)")}
        finally:
            con.close()
        return path, rows
    return None, {}


def mirror_label(state: str, dry: bool) -> str:
    """报告里的状态词：试运行时还没落盘，说「待写入」。"""
    return "待写入" if dry and state in ("new", "update") else MIRROR_LABEL[state]


def has_pic(dest: Path) -> bool:
    return dest.exists() and dest.stat().st_size > 3000


def fetch_pic(cid: int, dest: Path) -> str:
    if has_pic(dest):
        return "已有"
    for tpl in PIC_SOURCES:
        try:
            with urllib.request.urlopen(tpl.format(id=cid), timeout=30) as resp:
                data = resp.read()
        except Exception:
            continue
        if len(data) > 3000 and data[:3] == b"\xff\xd8\xff":
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            return "已下载"
    return "缺失"


def write_row(con: sqlite3.Connection, dcols: list[str], tcols: list[str],
              datas: list, texts: list) -> None:
    """整行写 datas + texts（两表都用 OR REPLACE，等价于覆盖这一张卡）。"""
    con.execute(
        f"INSERT OR REPLACE INTO datas ({','.join(dcols)}) VALUES ({','.join('?' * len(dcols))})",
        datas,
    )
    con.execute(
        f"INSERT OR REPLACE INTO texts ({','.join(tcols)}) VALUES ({','.join('?' * len(tcols))})",
        texts,
    )
    con.commit()
    ok = con.execute("PRAGMA integrity_check").fetchone()[0]
    if ok != "ok":
        raise RuntimeError(f"integrity_check 失败: {ok}")


def mirror_values(base_row: sqlite3.Row, cid: int, alias: int,
                  dcols: list[str], tcols: list[str]) -> tuple[list, list]:
    """5 号库镜像行的期望值：datas 与 texts 都整行复制 5 号库本体，只换 id。

    `alias` 是唯一的例外：它属于身份列，必须留异画自己的指向（= 本体卡号）。
    照抄本体的 alias（0）会让客户端把这张异画当成独立卡——`Card.RealId` 返回自身、
    脚本按自身卡号找不到、禁表也查不到本体，卡直接变哑巴。
    """
    datas = []
    for c in dcols:
        if c == "id":
            datas.append(cid)
        elif c == "alias":
            datas.append(alias)
        else:
            datas.append(base_row[c] if c in base_row.keys() else None)
    texts = [cid if c == "id" else base_row[c] for c in tcols]
    return datas, texts


def insert_card(target: Path, base_row: sqlite3.Row, card_row: sqlite3.Row) -> None:
    """收录进环境卡池：datas 取上游那行，texts 整行复制目标库里本体那行（只换 id）。"""
    con = connect(target)
    try:
        dcols = [r[1] for r in con.execute("PRAGMA table_info(datas)")]
        tcols = [r[1] for r in con.execute("PRAGMA table_info(texts)")]
        base = con.execute(f"SELECT {','.join(tcols)} FROM texts WHERE id=?",
                           (base_row["id"],)).fetchone()
        if base is None:
            raise RuntimeError(f"{target.name} 中缺少本体 {base_row['id']} 的文本")
        tvals = list(base)
        tvals[tcols.index("id")] = card_row["id"]
        write_row(con, dcols, tcols,
                  [card_row[c] if c in card_row.keys() else None for c in dcols], tvals)
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def insert_mirror(target: Path, base_row: sqlite3.Row, cid: int, alias: int) -> None:
    """镜像进 5 号库：datas 与 texts 都整行复制该库本体（见 mirror_values）。"""
    con = connect(target)
    try:
        dcols = [r[1] for r in con.execute("PRAGMA table_info(datas)")]
        tcols = [r[1] for r in con.execute("PRAGMA table_info(texts)")]
        datas, texts = mirror_values(base_row, cid, alias, dcols, tcols)
        write_row(con, dcols, tcols, datas, texts)
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def mirror_status(target: Path, base_row: sqlite3.Row, cid: int, alias: int) -> str:
    """5 号库里这张异画与期望行的关系：new / same（已完全一致）/ update（有差异）。"""
    con = connect(target)
    try:
        dcols = [r[1] for r in con.execute("PRAGMA table_info(datas)")]
        tcols = [r[1] for r in con.execute("PRAGMA table_info(texts)")]
        if con.execute("SELECT 1 FROM texts WHERE id=?", (base_row["id"],)).fetchone() is None:
            raise RuntimeError(f"{target.name} 中缺少本体 {base_row['id']} 的文本")
        want_datas, want_texts = mirror_values(base_row, cid, alias, dcols, tcols)
        cur_datas = con.execute(f"SELECT {','.join(dcols)} FROM datas WHERE id=?",
                                (cid,)).fetchone()
        cur_texts = con.execute(f"SELECT {','.join(tcols)} FROM texts WHERE id=?",
                                (cid,)).fetchone()
    finally:
        con.close()
    if cur_datas is None and cur_texts is None:
        return "new"
    if (cur_datas is not None and cur_texts is not None
            and list(cur_datas) == want_datas and list(cur_texts) == want_texts):
        return "same"
    return "update"


def main() -> int:
    ap = argparse.ArgumentParser(description="收录异画到环境卡池")
    ap.add_argument("--cards", required=True)
    ap.add_argument("--rules", required=True)
    ap.add_argument("--pics")
    ap.add_argument("--no-fetch-pics", action="store_true")
    ap.add_argument("--deny", help="不收的卡号，每行一个")
    ap.add_argument("--max-adopt", type=int, default=80)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--report")
    ap.add_argument("--manual-report",
                    help="另存「需人工处理」小节（6 号库缺异画行），由工作流合并到 PR 最前面")
    ap.add_argument("--detail-report",
                    help="待写镜像超过正文上限时，把全量表另存到这里（工作流当 Artifact 上传）")
    args = ap.parse_args()

    rules_path = Path(args.rules).resolve()
    rules = json.loads(rules_path.read_text(encoding="utf-8"))
    pool_files: list[Path] = []
    for rule in rules["sections"]:
        for p in rule["pools"]:
            pp = (rules_path.parent / p).resolve()
            if pp not in pool_files:
                pool_files.append(pp)
    for p in pool_files:
        if not p.is_file():
            raise SystemExit(f"[错误] 找不到卡池文件 {p}")

    deny: set[int] = set()
    if args.deny and Path(args.deny).is_file():
        for line in Path(args.deny).read_text(encoding="utf-8").splitlines():
            line = line.split("#")[0].strip()
            if line.isdigit():
                deny.add(int(line))

    cards = load_cards(Path(args.cards))
    owner, pool_rows = load_pool(pool_files)
    pool_ids = set(pool_rows)
    mirror_path, mirror_rows = load_layer(rules_path, rules, MIRROR_PREFIX)
    hint_path, hint_rows = load_layer(rules_path, rules, HINT_PREFIX)

    adopt: list[dict] = []
    ambiguous: list[dict] = []
    alias_only: list[dict] = []
    mirror_only: list[dict] = []
    tokens = 0
    denied = 0

    for cid, row in sorted(cards.items()):
        if cid in pool_ids:
            continue
        if int(row["type"]) & TYPE_TOKEN:
            tokens += 1
            continue
        if cid in deny:
            denied += 1
            continue
        base = int(row["alias"] or 0)
        if base not in pool_ids:
            # 本体只在 5 号库（源数对照）：该卡不属于任何环境卡池，照旧不收录，
            # 只在报告里单列，等人工决定要不要把本体收进环境库。
            if base in mirror_rows and same_stats(row, mirror_rows[base]):
                mirror_only.append({"id": cid, "name": row["name"], "base": base,
                                    "base_name": mirror_rows[base]["name"]})
            continue
        base_row = pool_rows[base]
        if not same_stats(row, base_row):
            diff = "、".join(f for f in STATS if row[f] != base_row[f])
            alias_only.append({"id": cid, "name": row["name"], "base": base,
                               "base_name": base_row["name"], "diff": diff})
        elif identity(row) == identity(base_row):
            item = {"id": cid, "row": row, "base": base, "target": owner[base]}
            if base in mirror_rows:
                item["mirror"] = mirror_path
                item["mirror_base"] = mirror_rows[base]
            adopt.append(item)
        else:
            ambiguous.append({"id": cid, "name": row["name"], "base": base})

    over_limit = len(adopt) > args.max_adopt
    if over_limit:
        print(f"[跳过] 待收录 {len(adopt)} 张，超过单次上限 {args.max_adopt}；"
              f"本次不写卡池，禁表照常重建", file=sys.stderr)
        for item in adopt:
            item["pic"] = "跳过"
    # 镜像：本次收录的 + 池内已有的（每轮全扫，修漂移）。超限只跳过本次收录那批。
    mirror_items: list[dict] = []
    for item in adopt:
        if "mirror" not in item:
            continue
        item["alias"] = int(item["row"]["alias"] or 0) or item["base"]
        item["mirror_state"] = ("skip" if over_limit else
                                mirror_status(item["mirror"], item["mirror_base"],
                                              item["id"], item["alias"]))
        item["origin"] = "本次收录"
        mirror_items.append(item)
    if mirror_path:
        for cid in sorted(pool_ids):
            base = int(pool_rows[cid]["alias"] or 0)
            # 「规则上当作」的卡（如 传说之都→海）alias 也非 0，但不同名，不是异画
            if not base or base not in mirror_rows or not same_stats(pool_rows[cid],
                                                                     mirror_rows[base]):
                continue
            # row 只用来取卡名/alias 与做 same_stats；镜像行本身的字段全取 5 号库本体
            src_row = pool_rows[cid]
            mirror_items.append({
                "id": cid, "row": src_row, "base": base, "origin": "池内补齐",
                "alias": base,
                "mirror": mirror_path, "mirror_base": mirror_rows[base],
                "mirror_state": mirror_status(mirror_path, mirror_rows[base], cid, base),
            })

    # 6 号库（简中先行）只提示不写：本体在里面却缺异画行的，交人工补
    six_missing: list[dict] = []
    for cid in sorted(pool_ids | {i["id"] for i in adopt}):
        src_row = cards.get(cid) or pool_rows.get(cid)
        base = int(src_row["alias"] or 0) if src_row is not None else 0
        if (base in hint_rows and cid not in hint_rows
                and same_stats(src_row, hint_rows[base])):
            six_missing.append({"id": cid, "name": src_row["name"], "base": base,
                                "base_name": hint_rows[base]["name"]})
    writable = [] if over_limit else adopt

    pic_missing: list[str] = []
    done = 0
    for item in writable:
        cid, base, target, row = item["id"], item["base"], item["target"], item["row"]
        pic = ""
        if args.pics:
            dest = Path(args.pics) / f"{cid}.jpg"
            if args.dry_run:
                pic = "已有" if has_pic(dest) else "待下载"
            elif args.no_fetch_pics:
                pic = "已有" if has_pic(dest) else "未下载"
            else:
                pic = fetch_pic(cid, dest)
            if pic == "缺失":
                pic_missing.append(f"- {cid} {row['name']}：卡图下载失败")
        item["pic"] = pic
        if not args.dry_run:
            insert_card(target, pool_rows[base], row)
            done += 1
        print(f"[{'待收录' if args.dry_run else '收录'}] {cid} {row['name']} → {target.name}"
              f"（本体 {base}，卡图 {pic}）")

    for item in mirror_items:
        if item["mirror_state"] in ("same", "skip"):
            continue
        if not args.dry_run:
            insert_mirror(item["mirror"], item["mirror_base"], item["id"], item["alias"])
        print(f"[{'镜像待写' if args.dry_run else '镜像'}] {item['id']} {item['row']['name']} → "
              f"{item['mirror'].name}（{item['origin']}，整行取 5 号库本体 {item['base']}）")

    # 报告里待处理的排前面，截断时不会把要看的那几行截掉
    mirror_items.sort(key=lambda i: (i["mirror_state"] == "same", i["id"]))
    count_m = {s: sum(1 for i in mirror_items if i["mirror_state"] == s) for s in MIRROR_LABEL}
    # 只念非零的分项，全零时说一句「无需写入」
    mirror_brief = "、".join(f"{MIRROR_LABEL[s]} {n}" for s, n in count_m.items() if n) or "无需写入"
    lines = [
        "## 异画收录",
        "",
        f"- 全集 {len(cards)} 张，卡池 {len(pool_ids)} 张",
        (f"- 自动收录 {len(adopt)} 张（**超过单次上限 {args.max_adopt}，本次全部跳过**）"
         if over_limit else
         f"- 自动收录 {len(adopt)} 张（{'试运行' if args.dry_run else f'写入 {done} 张'}）"),
        (f"- 5 号库镜像 {len(mirror_items)} 张：{mirror_brief}"
         if mirror_path else "- 未登记 5 号库，不做镜像"),
        (f"- 6 号库缺异画 {len(six_missing)} 张 → 待人工补（本流程不写 6 号库）"
         if hint_path else "- 未登记 6 号库，不做缺行检查"),
        f"- 存疑未收录 {len(ambiguous) + len(alias_only)} 张"
        f"（文本不同 {len(ambiguous)}，数据不同 {len(alias_only)}）→ 重建后三段禁用",
        f"- 按 adopt-deny 跳过 {denied} 张",
        f"- 衍生物跳过 {tokens} 张",
        "",
    ]
    if ambiguous or alias_only:
        lines += [
            "> **存疑的卡不会写进卡池。** 它们不在任何环境里，重建禁表时会被当成"
            "「环境外卡」写成 `0`，三个分段全部禁用（下表「重建后」一列）。"
            "要放行必须人工把它收进对应卡池 cdb。",
            "",
        ]
    if over_limit:
        lines += [
            "> 待收录数量超过单次上限，为避免一次改动过大，本次没有写入卡池。"
            "禁表仍会照常重建；下一轮会再次尝试，也可以手动确认后调大 `--max-adopt`。",
            "",
        ]
    if adopt:
        lines += [f"### 本次收录（{len(adopt)} 张）", "",
                  "| 卡号 | 卡名 | 本体 | 目标库 | 卡图 |", "|---|---|---|---|---|"]
        for item in adopt:
            lines.append(f"| {item['id']} | {item['row']['name']} | {item['base']} | "
                         f"{item['target'].name} | {item.get('pic', '')} |")
        lines.append("")
    # 池内补齐每轮全扫，绝大多数轮次全是「已存在一致」，只列真要写的行
    pending = [i for i in mirror_items if i["mirror_state"] in ("new", "update")]

    def mirror_table(items: list[dict]) -> list[str]:
        return [f"| {i['id']} | {i['row']['name']} | {i['base']} | {i['origin']} | "
                f"{mirror_label(i['mirror_state'], args.dry_run)} |" for i in items]

    if pending:
        lines += [
            f"### 5 号库镜像（{len(pending)} 张待写入）",
            "",
            f"> 本体在 5 号库的异画：datas 与 texts 都整行复制 5 号库本体"
            "（含「原效果 / 新效果」对照与 ★ 环境标记），只换 id，alias 保留异画自己的指向。"
            f"另有 {len(mirror_items) - len(pending)} 张与现有内容逐列一致，不必写。",
            "",
            "| 卡号 | 卡名 | 本体 | 触发 | 状态 |", "|---|---|---|---|---|",
        ]
        lines += mirror_table(pending[:60])
        if len(pending) > 60:
            lines.append(f"| … | | | | 共 {len(pending)} 张，已截断（完整表见运行 Artifact） |")
        lines.append("")
    if ambiguous:
        lines += [
            "### 存疑：数据全同但文本不同",
            "",
            "> 可能是官方改订文本，收进卡池会把新效果带进老环境。",
            "",
            "| 卡号 | 卡名 | 池内本体 | 重建后 |",
            "|---|---|---|---|",
        ]
        for a in ambiguous:
            lines.append(f"| {a['id']} | {a['name']} | {a['base']} | 0（三段禁用） |")
        lines.append("")
    if alias_only:
        lines += [
            "### 存疑：alias 指向池内但数据不同",
            "",
            "> 「规则上当作」某张卡使用的另一张卡，不是异画，进不进环境要人判断。",
            "",
            "| 卡号 | 卡名 | alias 指向 | 差异字段 | 重建后 |",
            "|---|---|---|---|---|",
        ]
        for a in alias_only:
            lines.append(f"| {a['id']} | {a['name']} | {a['base']} {a['base_name']} | "
                         f"{a['diff']} | 0（三段禁用） |")
        lines.append("")
    if mirror_only:
        lines += [
            "### 未收录：本体只在 5 号库",
            "",
            "> 这些卡的 alias 指向 5 号库（源数对照）里的本体，而本体不在 1-3 号任何卡池。"
            "按现行口径**不收录**（异画只跟环境卡池走），要收必须人工把本体收进环境库，"
            "脚本不会自行扩大收录范围。",
            "",
            "| 卡号 | 卡名 | 5 号库本体 | 本体卡名 |",
            "|---|---|---|---|",
        ]
        for a in mirror_only:
            lines.append(f"| {a['id']} | {a['name']} | {a['base']} | {a['base_name']} |")
        lines.append("")
    if pic_missing:
        lines += ["### 卡图待补", ""] + pic_missing + [""]

    # 6 号库缺异画行是纯人工待办：给了 --manual-report 就交给工作流合并到 PR 最前面
    frag = ""
    if six_missing:
        frag = "\n".join([
            f"### 6 号库缺异画行（{len(six_missing)} 张）",
            "",
            f"这些异画的本体在 `{hint_path.name}` 里，6 号库却没有对应行。"
            "6 号库是人工维护的简中先行覆盖层，本流程**一行都不写**，补不补由你判断。",
            "",
            "| 卡号 | 卡名 | 6 号库本体 | 本体卡名 |", "|---|---|---|---|",
        ] + [f"| {a['id']} | {a['name']} | {a['base']} | {a['base_name']} |"
             for a in six_missing])

    text = "\n".join(lines)
    if args.manual_report:
        Path(args.manual_report).write_text(frag + "\n" if frag else "",
                                            encoding="utf-8", newline="\n")
        shown = manual_block([frag]) + text
    else:
        text = shown = manual_block([frag]) + text
    print()
    print(shown)
    if args.report:
        Path(args.report).write_text(text, encoding="utf-8", newline="\n")
    # 正文只放前 60 行，超出的落到 Artifact，PR 正文才不会因为一次大规模补齐而爆长
    if args.detail_report and len(pending) > 60:
        detail = [f"## 5 号库镜像待写（全量 {len(pending)} 张）", "",
                  "| 卡号 | 卡名 | 本体 | 触发 | 状态 |", "|---|---|---|---|---|",
                  *mirror_table(pending)]
        Path(args.detail_report).write_text("\n".join(detail) + "\n",
                                            encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
