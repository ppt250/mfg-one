"""客诉页 AI 起草面板的接线测试。

模型本身在浏览器里调，服务端测不到它返回什么；这里只钉住三件必须成立的事：
面板只发给「这一环归他推」的人、塞给页面的案件资料是合法 JSON、SDK 由本站自己发。
"""

import json
import os
import unittest
from unittest.mock import patch

import app


def _record(**overrides):
    record = {
        "id": 7,
        "no": "QA-20261201-001",
        "title": "外壳卡扣断裂",
        "status": "open",
        "ring": 3,
        "owner": "quality",
        "cost_cents": 0,
        "events": [
            {"ring": 1, "note": "客户反馈 3 台卡扣断裂", "actor": "qa1"},
            {"ring": 2, "note": "判为批量性注塑缩水", "actor": "quality"},
            {"ring": 3, "note": "   ", "actor": "quality"},
        ],
    }
    record.update(overrides)
    return record


def _user(role="quality"):
    return {"username": "qa1", "role": role, "display_name": "质检"}


def _capture():
    box = {}

    def start_response(status, headers):
        box["status"] = status
        box["headers"] = dict(headers)

    return box, start_response


class AiDraftPanelTest(unittest.TestCase):
    def test_panel_only_for_the_ring_owner(self):
        self.assertIn('id="ai-run"', app.ai_draft_block(_record(), _user("quality")))

    def test_panel_missing_for_other_roles(self):
        self.assertEqual(app.ai_draft_block(_record(), _user("warehouse")), "")

    def test_panel_missing_for_closed_case(self):
        self.assertEqual(app.ai_draft_block(_record(status="closed"), _user("admin")), "")

    def test_panel_payload_is_raw_json_not_html_escaped(self):
        html = app.ai_draft_block(_record(), _user("quality"))
        self.assertIn('<script type="application/json" id="ai-data">', html)
        self.assertIn('"no": "QA-20261201-001"', html)  # 引号没被转成 &quot;
        self.assertNotIn("&quot;", html)

    def test_payload_skips_blank_notes_and_names_the_ring(self):
        html = app.ai_draft_block(_record(), _user("quality"))
        start = html.index('id="ai-data">') + len('id="ai-data">')
        payload = json.loads(html[start:html.index("</script>", start)])
        self.assertEqual(payload["ring"], "处理方法")  # RINGS[2]，第 3 环
        self.assertEqual([row[1] for row in payload["records"]],
                         ["客户反馈 3 台卡扣断裂", "判为批量性注塑缩水"])

    def test_payload_never_carries_amounts(self):
        html = app.ai_draft_block(_record(cost_cents=987654), _user("quality"))
        self.assertNotIn("987654", html)
        self.assertNotIn("9,876.54", html)

    def test_panel_points_at_the_publish_origin(self):
        html = app.ai_draft_block(_record(), _user("quality"))
        cfg = json.loads(html[html.index('id="cloud-cfg">') + len('id="cloud-cfg">'):
                              html.index("</script>", html.index('id="cloud-cfg">'))])
        self.assertEqual(cfg["endpoint"], app.CLOUD["endpoint"])
        self.assertTrue(cfg["publishableKey"].startswith("wbpk_"))

    def test_script_declares_system_message_and_streaming(self):
        script = app.AI_SCRIPT
        self.assertIn("role: 'system'", script)
        self.assertIn("chat.completions.create", script)
        self.assertIn("stream: true", script)
        # 模型返回的文字只许进 textContent，不许拼 HTML
        self.assertNotIn("innerHTML", script)


class SdkRouteTest(unittest.TestCase):
    def test_serves_vendored_sdk(self):
        box, start_response = _capture()
        body = b"".join(app.sdk_route(start_response))
        self.assertEqual(box["status"], "200 OK")
        self.assertEqual(box["headers"]["Content-Type"], "application/javascript; charset=utf-8")
        self.assertGreater(len(body), 50000)
        self.assertIn(b"WorkBuddyCloud", body)
        self.assertEqual(int(box["headers"]["Content-Length"]), len(body))

    def test_missing_file_is_404_not_a_crash(self):
        box, start_response = _capture()
        with patch.object(app, "SDK_PATH", os.path.join(app.os.sep, "nope", "cloud-sdk.js")):
            body = b"".join(app.sdk_route(start_response))
        self.assertEqual(box["status"], "404 Not Found")
        self.assertEqual(body, b"")


class NoteFieldTest(unittest.TestCase):
    def test_note_is_a_textarea(self):
        html = app.field("note", "处理记录", "textarea", required=False)
        self.assertIn("<textarea name=\"note\"", html)
        self.assertNotIn("<input", html)


if __name__ == "__main__":
    unittest.main()
