"""不联网的单元测试：一键配置生成的 MCP 配置、YAML 合并、查询格式化。

跑法：python tests/test_bootstrap.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tronclass_picker import agent, bootstrap


class TestPiConfig(unittest.TestCase):
    def test_uses_absolute_paths(self):
        root = Path("/tmp/畅课")
        config = bootstrap.pi_mcp_config(Path("/tmp/畅课/.venv/bin/python"), root)
        entry = config["mcpServers"]["tronclass"]
        self.assertEqual(entry["command"], "/tmp/畅课/.venv/bin/python")
        self.assertEqual(entry["cwd"], str(root.resolve()))
        self.assertEqual(entry["args"], ["-m", "tronclass_picker.mcp_server"])
        json.dumps(config)  # 必须能序列化成 JSON

    def test_writes_project_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = bootstrap.write_pi_config(Path(tmp) / "py", root, quiet=True)
            self.assertEqual(target, root / ".pi" / "mcp.json")
            data = json.loads(target.read_text(encoding="utf-8"))
            self.assertIn("tronclass", data["mcpServers"])


class TestHermesSnippet(unittest.TestCase):
    def test_windows_path_is_quoted_safely(self):
        block = bootstrap.hermes_yaml_block(Path(r"C:\畅课\.venv\Scripts\python.exe"), Path(r"C:\畅课"))
        self.assertIn(r'command: "C:\\畅课', block)
        self.assertIn('args: ["-m", "tronclass_picker.mcp_server"]', block)
        self.assertTrue(block.startswith("  tronclass:"))

    def test_appends_when_key_missing(self):
        merged, action = bootstrap.merge_hermes_text("model: gpt\n", Path("/p/python"), Path("/p"))
        self.assertEqual(action, "added")
        self.assertIn("model: gpt", merged)
        self.assertIn("mcp_servers:\n  tronclass:", merged)

    def test_merges_into_existing_block(self):
        original = (
            "model: gpt\n"
            "mcp_servers:\n"
            "  other:\n"
            "    command: foo\n"
            "\n"
            "tools:\n"
            "  enabled: true\n"
        )
        merged, action = bootstrap.merge_hermes_text(original, Path("/p/python"), Path("/p"))
        self.assertEqual(action, "added")
        self.assertIn("  other:\n    command: foo\n  tronclass:", merged)
        # 新增的块要落在 mcp_servers 内、tools 之前
        self.assertLess(merged.index("tronclass:"), merged.index("tools:"))

    def test_skips_when_already_present(self):
        original = "mcp_servers:\n  tronclass:\n    command: old\n"
        merged, action = bootstrap.merge_hermes_text(original, Path("/p/python"), Path("/p"))
        self.assertEqual(action, "skipped")
        self.assertEqual(merged, original)


class TestConfigCreation(unittest.TestCase):
    def test_copies_example(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.example.json").write_text('{"server": {"port": 9000}}', encoding="utf-8")
            target, created = bootstrap.ensure_config(root, quiet=True)
            self.assertTrue(created)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["server"]["port"], 9000)

    def test_keeps_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.json").write_text('{"server": {"port": 8123}}', encoding="utf-8")
            target, created = bootstrap.ensure_config(root, quiet=True)
            self.assertFalse(created)
            self.assertEqual(agent.port_of(root), 8123)

    def test_port_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(agent.port_of(Path(tmp)), agent.DEFAULT_PORT)
            Path(tmp, "config.json").write_text('{"server": {"port": 70000}}', encoding="utf-8")
            self.assertEqual(agent.port_of(Path(tmp)), agent.DEFAULT_PORT)


class TestFormat(unittest.TestCase):
    def test_todo_list(self):
        text = agent._format({
            "count": 1,
            "fetched_at": "12:00",
            "todos": [{
                "id": "1", "title": "作业", "course": "课程", "due": "12-09 00:00",
                "overdue": True, "hours_left": 2,
            }],
        })
        self.assertIn("[1] 作业 | 课程 | 截止 12-09 00:00 (已逾期)", text)

    def test_detail_body_and_attachments(self):
        text = agent._format({
            "detail": {
                "id": "1", "title": "作业", "end": "12-09 00:00",
                "body": "  写一份报告  ",
                "attachments": [{"name": "模板.docx", "size": 1234}],
            },
        })
        self.assertIn("写一份报告", text)
        self.assertIn("模板.docx (1234B)", text)

    def test_empty_body(self):
        text = agent._format({"detail": {"id": "1", "title": "作业", "end": "-", "body": ""}})
        self.assertIn("(无说明正文)", text)


if __name__ == "__main__":
    unittest.main()
