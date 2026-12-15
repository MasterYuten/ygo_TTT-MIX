import sqlite3
import tempfile
import unittest
from pathlib import Path

from tools.check_upstream_scripts import (
    SOURCE5_HINT,
    build_entries,
    card_id_of,
    collect_changes,
    diff_body,
    load_source5,
    render_manual,
    render_summary,
)


class CollectChangesTests(unittest.TestCase):
    def test_compares_upstream_versions_only(self):
        names = ["c2.lua", "c1.lua", "c3.lua", "c4.lua"]
        base = {"c1.lua": "a", "c2.lua": "b", "c3.lua": "c", "unrelated.lua": "u"}
        head = {"c1.lua": "a", "c2.lua": "B", "c3.lua": "c", "c4.lua": "d",
                "unrelated.lua": "U"}
        got = [(c["name"], c["kind"]) for c in collect_changes(names, base, head)]
        # 按卡号数值排序；不相关的脚本与本地私有脚本都不出现
        self.assertEqual(got, [("c2.lua", "modified"), ("c4.lua", "added")])

    def test_removed_upstream_script(self):
        got = collect_changes(["c10.lua"], {"c10.lua": "a"}, {})
        self.assertEqual(got, [{"name": "c10.lua", "kind": "removed",
                                "old_blob": "a", "new_blob": None}])

    def test_identical_blob_ignored(self):
        self.assertEqual(collect_changes(["c1.lua"], {"c1.lua": "x"}, {"c1.lua": "x"}), [])

    def test_card_id(self):
        self.assertEqual(card_id_of("c14878871.lua"), 14878871)
        self.assertIsNone(card_id_of("utility.lua"))


class DiffTests(unittest.TestCase):
    def test_comment_line_not_dropped_as_file_header(self):
        body, total = diff_body("local()\n-- old comment\nreturn 1\n",
                                "local()\n-- new comment\nreturn 2\n", None)
        self.assertGreater(total, 0)
        joined = "\n".join(body)
        self.assertIn("--- old comment", joined)  # 删除的 Lua 注释行不能被当成文件头过滤

    def test_truncate(self):
        old = "\n".join(f"line{i}" for i in range(20)) + "\n"
        new = "\n".join(f"new{i}" for i in range(20)) + "\n"
        body, total = diff_body(old, new, 5)
        self.assertGreater(total, 5)
        self.assertIn("已截断", body[-1])


class Source5Tests(unittest.TestCase):
    def test_load_source5_and_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "5_Neweffect_TTT.cdb"
            con = sqlite3.connect(p)
            con.execute("CREATE TABLE datas(id INTEGER PRIMARY KEY)")
            con.execute("CREATE TABLE texts(id INTEGER PRIMARY KEY, name TEXT)")
            con.execute("INSERT INTO datas VALUES (14878871)")
            con.execute("INSERT INTO texts VALUES (14878871, '救援猫')")
            con.commit()
            con.close()
            self.assertEqual(load_source5(p), {14878871: "救援猫"})

    def test_render_manual_marks_source5_entries_only(self):
        changes = [
            {"name": "c14878871.lua", "kind": "modified",
             "old_blob": "a", "new_blob": "b"},
            {"name": "c100.lua", "kind": "modified",
             "old_blob": "c", "new_blob": "d"},
            {"name": "c200.lua", "kind": "added", "old_blob": None, "new_blob": "e"},
        ]
        base, head = "a" * 40, "b" * 40

        def fake_fetch(commit, name):
            side = "old" if commit == base else "new"
            return f"{side} {name}()\n"

        entries = build_entries(changes, {14878871: "救援猫"}, "owner/repo",
                                base, head, fetcher=fake_fetch)
        manual, detail = render_manual("owner/repo", "a" * 40, "b" * 40, entries)
        self.assertEqual(manual.count(SOURCE5_HINT), 2)  # 表格一次 + 小节一次
        hit = manual.split("#### `c14878871.lua`")[1].split("#### ")[0]
        self.assertIn(SOURCE5_HINT, hit)
        miss = manual.split("#### `c100.lua`")[1]
        self.assertNotIn(SOURCE5_HINT, miss)
        self.assertIn("```diff", manual)
        self.assertIn("+new c14878871.lua()", manual)
        self.assertIn("+new c200.lua()", manual)
        self.assertEqual(detail, "")  # 没有截断不产出明细

    def test_render_manual_truncates_and_writes_detail(self):
        changes = [{"name": f"c{i}.lua", "kind": "modified",
                    "old_blob": "a", "new_blob": "b"} for i in range(1, 4)]
        base, head = "a" * 40, "b" * 40

        def fake_fetch(commit, name):
            return "a\nb\n" if commit == base else "a\nc\n"

        entries = build_entries(changes, {}, "owner/repo", base, head,
                                fetcher=fake_fetch)
        manual, detail = render_manual("owner/repo", "x" * 40, "y" * 40, entries,
                                       per_file_limit=2, total_budget=3)
        self.assertIn("已截断", manual)
        self.assertIn("正文已省略", manual)
        self.assertIn("全量明细", detail)
        self.assertEqual(detail.count("```diff"), 3)

    def test_no_changes_no_manual(self):
        manual, detail = render_manual("owner/repo", "a", "b", [])
        self.assertEqual((manual, detail), ("", ""))


class SummaryTests(unittest.TestCase):
    def test_error_blocks_baseline_understanding(self):
        text = render_summary("owner/repo", "a" * 40, "b" * 40, 0, [], error="网络错误")
        self.assertIn("未能检查上游脚本", text)
        self.assertIn("不推进脚本基线", text)

    def test_created_and_reset_and_changed(self):
        created = render_summary("owner/repo", "", "b" * 40, 500, [], created=True)
        self.assertIn("首次记录上游脚本基线", created)
        reset = render_summary("owner/repo", "a" * 40, "b" * 40, 500, [], reset=True)
        self.assertIn("重置为", reset)
        changes = [{"name": "c1.lua"}]
        changed = render_summary("owner/repo", "a" * 40, "b" * 40, 500, changes)
        self.assertIn("1 个对应脚本有改动", changed)


if __name__ == "__main__":
    unittest.main()
