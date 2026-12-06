import json
import unittest
from unittest.mock import patch

from tronclass_picker import mcp_server


class TestTronClassMCP(unittest.TestCase):
    def call(self, name, arguments=None):
        response = mcp_server._response(8765, {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        })
        return response["result"]

    @patch("tronclass_picker.mcp_server._query")
    def test_list_and_detail_only_use_the_read_only_endpoints(self, query):
        todo = {"id": "9", "title": "采访报告"}
        query.side_effect = [
            {"ok": True, "todos": [todo]},
            {"ok": True, "detail": {"body": "提交采访稿。"}},
        ]
        listed = self.call("list_todos")
        detail = self.call("get_todo_detail", {"id": "9"})
        self.assertEqual(json.loads(listed["content"][0]["text"])["todos"], [todo])
        self.assertEqual(json.loads(detail["content"][0]["text"])["detail"]["body"], "提交采访稿。")
        self.assertEqual(
            [call.args for call in query.call_args_list],
            [(8765, "/api/todos"), (8765, "/api/todos/9")],
        )
        self.assertTrue(self.call("get_todo_detail", {"id": "../logs"})["isError"])
        self.assertEqual(query.call_count, 2)

    @patch("tronclass_picker.mcp_server.http.client.HTTPConnection")
    def test_expired_login_returns_a_tool_error_without_response_body(self, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 401
        result = self.call("list_todos")
        self.assertTrue(result["isError"])
        self.assertIn("登录中传", result["content"][0]["text"])
        connection.assert_called_once_with("127.0.0.1", 8765, timeout=45)
        response.read.assert_not_called()
        connection.return_value.close.assert_called_once()
