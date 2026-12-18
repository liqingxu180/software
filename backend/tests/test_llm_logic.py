"""llm.py 纯逻辑单测 —— 不联网，用假 _chat 驱动

第 7 轮覆盖率评估发现 llm.py 只有 43% 覆盖（未覆盖的多是网络分支）。
但其中有一批**纯解析逻辑**完全可以离线测：
  · _json_of：代码围栏 / 前后有解释文字 / 非法输入
  · ocr_image：模型给 JSON / 给纯文本 / 置信度越界或 NaN
  · formula_latex：多行 vmatrix 的条目切分（第 6 轮修的那个 bug）、围栏、无条目
  · asr_audio：正常 / 空响应
  · _vision_body 的结构（image_url + text + enable_thinking=False）

这些是「改了行为会立刻发现」的地方，必须有测试。
"""
from __future__ import annotations

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
sys.path.insert(0, BACKEND)

import llm  # noqa: E402


class _Fake:
    """把 _chat 换成可控返回值"""

    def __init__(self, payload, code=200, ms=12.0, used="fake-model"):
        self.payload = payload
        self.code = code
        self.ms = ms
        self.used = used
        self.calls = []

    def __call__(self, body, models, timeout):
        self.calls.append((body, models, timeout))
        return self.code, self.payload, self.ms, self.used


def _chat_payload(content: str):
    return {"choices": [{"message": {"content": content}}]}


class TestJsonOf(unittest.TestCase):
    def test_plain_json(self):
        self.assertEqual(llm.Qwen._json_of('{"a": 1}'), {"a": 1})

    def test_fenced_json(self):
        txt = '```json\n{"text": "hi", "confidence": 0.9}\n```'
        self.assertEqual(llm.Qwen._json_of(txt)["text"], "hi")

    def test_text_around_json(self):
        txt = '好的，结果如下：{"text": "abc"} 希望有帮助'
        self.assertEqual(llm.Qwen._json_of(txt)["text"], "abc")

    def test_no_json_returns_none(self):
        self.assertIsNone(llm.Qwen._json_of("纯文字没有花括号"))

    def test_empty_returns_none(self):
        self.assertIsNone(llm.Qwen._json_of(""))


class TestOcrImageParsing(unittest.TestCase):
    def _client(self, content):
        q = llm.Qwen(key="sk-test")
        q._chat = _Fake(_chat_payload(content))
        return q

    def test_json_response(self):
        q = self._client('{"text":"识别结果","confidence":0.93}')
        r = q.ocr_image(b"abc", "image/png")
        self.assertEqual(r["text"], "识别结果")
        self.assertAlmostEqual(r["confidence"], 0.93)
        self.assertEqual(r["engine"], "qwen:fake-model")

    def test_plain_text_response_falls_back(self):
        q = self._client("这就是识别出来的文字")
        r = q.ocr_image(b"abc")
        self.assertEqual(r["text"], "这就是识别出来的文字")
        self.assertAlmostEqual(r["confidence"], 0.85)

    def test_out_of_range_confidence_clamped_to_default(self):
        q = self._client('{"text":"x","confidence":9}')
        r = q.ocr_image(b"abc")
        self.assertAlmostEqual(r["confidence"], 0.85)

    def test_nan_confidence(self):
        q = self._client('{"text":"x","confidence":"nan"}')
        r = q.ocr_image(b"abc")
        self.assertAlmostEqual(r["confidence"], 0.85)

    def test_bad_response_shape_returns_none(self):
        q = llm.Qwen(key="sk-test")
        q._chat = _Fake({"no_choices": True})
        self.assertIsNone(q.ocr_image(b"abc"))

    def test_non_200_returns_none(self):
        q = llm.Qwen(key="sk-test")
        q._chat = _Fake({}, code=500)
        self.assertIsNone(q.ocr_image(b"abc"))

    def test_no_bytes_returns_none_without_call(self):
        q = llm.Qwen(key="sk-test")
        fake = _Fake(_chat_payload("x"))
        q._chat = fake
        self.assertIsNone(q.ocr_image(b""))
        self.assertEqual(fake.calls, [])

    def test_no_key_returns_none(self):
        q = llm.Qwen(key="")
        self.assertFalse(q.available)
        self.assertIsNone(q.ocr_image(b"abc"))


class TestVisionBody(unittest.TestCase):
    def test_structure(self):
        q = llm.Qwen(key="sk-test")
        body = q._vision_body("m", "data:image/png;base64,AAAA", "提示", 100)
        self.assertEqual(body["model"], "m")
        self.assertEqual(body["max_tokens"], 100)
        self.assertFalse(body["enable_thinking"])
        c = body["messages"][0]["content"]
        self.assertEqual(c[0]["type"], "image_url")
        self.assertEqual(c[0]["image_url"]["url"], "data:image/png;base64,AAAA")
        self.assertEqual(c[1]["text"], "提示")


class TestFormulaSplitting(unittest.TestCase):
    FENCE = '```latex\n1. $D_n = (-1)^{n-2} 2008^n$\n2. $D_1 = 2n$\n```\n'

    def _client(self, content):
        q = llm.Qwen(key="sk-test")
        q._chat = _Fake(_chat_payload(content))
        return q

    def test_multiline_vmatrix_is_one_item(self):
        """第 6 轮修过的 bug：多行 vmatrix 不能被按行拆碎。"""
        content = (
            "1. \\begin{vmatrix}\n"
            "1 & 2 & \\cdots \\\\\n"
            "0 & 1 & \\cdots \\\\\n"
            "\\end{vmatrix}\n"
            "2. $D_1 = 2n$\n"
        )
        r = self._client(content).formula_latex(b"abc")
        self.assertEqual(r["count"], 2)
        self.assertIn("\\begin{vmatrix}", r["items"][0])
        self.assertIn("\\end{vmatrix}", r["items"][0])

    def test_code_fence_stripped(self):
        r = self._client(self.FENCE).formula_latex(b"abc")
        self.assertEqual(r["count"], 2)
        self.assertNotIn("```", r["latex"])

    def test_numbering_removed(self):
        r = self._client(self.FENCE).formula_latex(b"abc")
        self.assertFalse(r["items"][0].startswith("1."))
        self.assertIn("D_n", r["items"][0])

    def test_empty_response_returns_none(self):
        self.assertIsNone(self._client("").formula_latex(b"abc"))

    def test_non_200_returns_none(self):
        q = llm.Qwen(key="sk-test")
        q._chat = _Fake({}, code=429)
        self.assertIsNone(q.formula_latex(b"abc"))


class TestAsrParsing(unittest.TestCase):
    def test_success(self):
        q = llm.Qwen(key="sk-test")
        q._chat = _Fake(_chat_payload("  转写文字  "))
        r = q.asr_audio(b"wavbytes", "wav")
        self.assertEqual(r["text"], "转写文字")
        self.assertAlmostEqual(r["confidence"], 0.85)
        self.assertEqual(r["engine"], "qwen:fake-model")

    def test_empty_text_returns_none(self):
        q = llm.Qwen(key="sk-test")
        q._chat = _Fake(_chat_payload("   "))
        self.assertIsNone(q.asr_audio(b"wavbytes"))

    def test_bad_shape_returns_none(self):
        q = llm.Qwen(key="sk-test")
        q._chat = _Fake({"oops": 1})
        self.assertIsNone(q.asr_audio(b"wavbytes"))

    def test_default_asr_model_is_omni(self):
        os.environ["STUDYFLOW_BAILIAN_KEY"] = "sk-payg"
        try:
            q = llm.Qwen()
            self.assertIn("omni", q.asr_model)
            self.assertIn(q.asr_model, q.asr_models)
        finally:
            os.environ.pop("STUDYFLOW_BAILIAN_KEY", None)

    def test_no_audio_returns_none(self):
        q = llm.Qwen(key="sk-test")
        self.assertIsNone(q.asr_audio(b""))


class TestB64Guard(unittest.TestCase):
    def test_empty(self):
        q = llm.Qwen(key="sk-test")
        self.assertIsNone(q._b64_or_none(b""))

    def test_no_key(self):
        q = llm.Qwen(key="")
        self.assertIsNone(q._b64_or_none(b"abc"))

    def test_ok(self):
        q = llm.Qwen(key="sk-test")
        self.assertEqual(q._b64_or_none(b"abc"), "YWJj")


if __name__ == "__main__":
    unittest.main(verbosity=2)
