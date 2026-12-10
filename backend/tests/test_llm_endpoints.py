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


if __name__ == "__main__":
    unittest.main(verbosity=2)
