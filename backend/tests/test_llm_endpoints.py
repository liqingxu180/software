"""双端点兼容：Token Plan（sk-sp-）与按量付费（sk-）的凭据与模型解析

背景：远端 33a47ad 接入 Token Plan 专属端点。专属 Key 不能用于按量付费端点
（会 401/403），所以 Key 前缀必须决定 Base URL 与可用模型。
"""
from __future__ import annotations

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
sys.path.insert(0, BACKEND)

import llm  # noqa: E402

_ENV_NAMES = ("STUDYFLOW_TOKENPLAN_KEY", "STUDYFLOW_BAILIAN_KEY",
              "DASHSCOPE_API_KEY", "DASHSCOPE_BASE_URL",
              "QWEN_OCR_MODEL", "QWEN_ASR_MODEL", "QWEN_FORMULA_MODEL", "QWEN_LLM_MODEL")


class _Base(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.pop(k, None) for k in _ENV_NAMES}

    def tearDown(self):
        for k in _ENV_NAMES:
            os.environ.pop(k, None)
        for k, v in self._saved.items():
            if v is not None:
                os.environ[k] = v


class TestKeyResolution(_Base):
    def test_no_key_unavailable(self):
        q = llm.Qwen()
        self.assertFalse(q.available)
        self.assertIsNone(q.ocr_image(b"x"))

    def test_tokenplan_key_wins_and_sets_special_base(self):
        os.environ["STUDYFLOW_TOKENPLAN_KEY"] = "sk-sp-abc"
        os.environ["STUDYFLOW_BAILIAN_KEY"] = "sk-payg"
        q = llm.Qwen()
        self.assertTrue(q.available)
        self.assertTrue(q.tokenplan)
        self.assertEqual(q.base, llm.TOKENPLAN_BASE)
        self.assertIn("token-plan", q.base)

    def test_payg_key_uses_public_base(self):
        os.environ["STUDYFLOW_BAILIAN_KEY"] = "sk-payg"
        q = llm.Qwen()
        self.assertFalse(q.tokenplan)
        self.assertEqual(q.base, llm.DEFAULT_BASE)

    def test_legacy_dashscope_env_still_works(self):
        """老变量名兼容：本项目早期脚本与文档都用 DASHSCOPE_API_KEY。"""
        os.environ["DASHSCOPE_API_KEY"] = "sk-legacy"
        q = llm.Qwen()
        self.assertTrue(q.available)
        self.assertEqual(q.base, llm.DEFAULT_BASE)

    def test_base_url_can_be_forced(self):
        os.environ["STUDYFLOW_TOKENPLAN_KEY"] = "sk-sp-abc"
        os.environ["DASHSCOPE_BASE_URL"] = "https://example.test/v1/"
        q = llm.Qwen()
        self.assertEqual(q.base, "https://example.test/v1")


class TestModelSelection(_Base):
    def test_tokenplan_uses_text_model_everywhere(self):
        """专属端点未见视觉/音频模型 → 统一退到文本模型名，取不到就降级。"""
        os.environ["STUDYFLOW_TOKENPLAN_KEY"] = "sk-sp-abc"
        q = llm.Qwen()
        self.assertEqual(q.ocr_model, llm.TOKENPLAN_MODEL)
        self.assertEqual(q.asr_model, llm.TOKENPLAN_MODEL)
        self.assertEqual(q.formula_model, llm.TOKENPLAN_MODEL)

    def test_payg_uses_specialized_models(self):
        os.environ["STUDYFLOW_BAILIAN_KEY"] = "sk-payg"
        q = llm.Qwen()
        self.assertEqual(q.ocr_model, llm.DEFAULT_OCR_MODEL)
        self.assertEqual(q.asr_model, llm.DEFAULT_ASR_MODEL)
        self.assertEqual(q.formula_model, llm.DEFAULT_FORMULA_MODEL)

    def test_env_override_beats_defaults(self):
        os.environ["STUDYFLOW_TOKENPLAN_KEY"] = "sk-sp-abc"
        os.environ["QWEN_OCR_MODEL"] = "custom-ocr"
        q = llm.Qwen()
        self.assertEqual(q.ocr_model, "custom-ocr")
        self.assertEqual(q.asr_model, llm.TOKENPLAN_MODEL)   # 未覆盖的仍走默认

    def test_explicit_key_arg_beats_env(self):
        os.environ["STUDYFLOW_TOKENPLAN_KEY"] = "sk-sp-abc"
        q = llm.Qwen(key="sk-payg")
        self.assertFalse(q.tokenplan)
        self.assertEqual(q.base, llm.DEFAULT_BASE)


class TestDefaultClientIsModuleLevel(_Base):
    """回归断言：default_client 必须是**模块级**函数。

    media_api.py 的 /ocr、/asr、/formula 三处都写 `llm.default_client("multimodal")`；
    它一旦被挪进类里当 staticmethod，这三个路由会 AttributeError 而 500。
    （2026-12-18 复核：调用点已从 server.py 移到 media_api.py，默认参数改为 multimodal）
    """

    def test_module_level_callable_exists(self):
        self.assertTrue(hasattr(llm, "default_client"))
        self.assertTrue(callable(llm.default_client))

    def test_returns_qwen_instance(self):
        os.environ["STUDYFLOW_BAILIAN_KEY"] = "sk-payg"
        q = llm.default_client()
        self.assertIsInstance(q, llm.Qwen)
        self.assertTrue(q.available)

    def test_every_route_call_site_resolves(self):
        """把 server.py 里真实出现的三处调用逐个走一遍（不联网，只看能不能解析）。"""
        os.environ["STUDYFLOW_BAILIAN_KEY"] = "sk-payg"
        self.assertIsNotNone(llm.default_client().asr_audio)
        self.assertIsNotNone(llm.default_client().formula_latex)
        self.assertIsNotNone(llm.default_client().ocr_image)


class TestFallbackModels(_Base):
    """429/5xx 时按备用模型顺序重试；4xx 参数错不重试。"""

    def _client(self, **kw):
        os.environ["STUDYFLOW_BAILIAN_KEY"] = "sk-payg"
        return llm.Qwen(**kw)

    def test_try_lists_built_for_payg(self):
        q = self._client()
        self.assertEqual(q.ocr_models[0], q.ocr_model)
        self.assertIn("qwen3-vl-plus", q.ocr_models)
        self.assertIn("qwen3.5-omni-flash", q.asr_models)
        self.assertIn("qwen3.5-ocr", q.formula_models)

    def test_try_lists_built_for_tokenplan(self):
        os.environ["STUDYFLOW_TOKENPLAN_KEY"] = "sk-sp-abc"
        q = llm.Qwen()
        self.assertEqual(q.ocr_models[0], llm.TOKENPLAN_MODEL)
        self.assertIn("qwen3.8-max", q.ocr_models)
        self.assertIn("deepseek-v4-pro", q.ocr_models)

    def test_switches_model_on_429(self):
        q = self._client()
        calls = []

        def fake_post(path, body, timeout):
            calls.append(body["model"])
            return (429, {"err": "rate"}, 1.0) if len(calls) == 1 else (200, {"ok": 1}, 1.0)

        q._post = fake_post
        code, data, ms, used = q._post_models(
            "/chat/completions", lambda m: {"model": m}, ["m1", "m2"], 10)
        self.assertEqual(code, 200)
        self.assertEqual(used, "m2")
        self.assertEqual(calls, ["m1", "m2"])

    def test_does_not_retry_on_400(self):
        q = self._client()
        calls = []

        def fake_post(path, body, timeout):
            calls.append(body["model"])
            return (400, {"err": "bad"}, 1.0)

        q._post = fake_post
        code, data, ms, used = q._post_models(
            "/chat/completions", lambda m: {"model": m}, ["m1", "m2"], 10)
        self.assertEqual(code, 400)
        self.assertEqual(calls, ["m1"])      # 只试了一次

    def test_all_models_fail_returns_last(self):
        q = self._client()

        def fake_post(path, body, timeout):
            return (429, {"err": "rate"}, 1.0)

        q._post = fake_post
        code, data, ms, used = q._post_models(
            "/chat/completions", lambda m: {"model": m}, ["m1", "m2"], 10)
        self.assertEqual(code, 429)
        self.assertEqual(used, "m2")


if __name__ == "__main__":
    unittest.main(verbosity=2)
