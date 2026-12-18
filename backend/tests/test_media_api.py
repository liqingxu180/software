"""media_api：字段名兼容（Android 客户端形态）与降级契约

Android StudyFlowBridgeImpl.kt 发的是 snake_case：
    {"image_ref": ..., "fallback_text": ..., "fallback_conf": 0.9}
如果只读 imageRef/confidence，source 会变成 ""、confidence 掉到 0.5（误标黄）。
"""
from __future__ import annotations

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
sys.path.insert(0, BACKEND)

import media_api  # noqa: E402


class TestAndroidPayloadCompatibility(unittest.TestCase):
    def test_ocr_reads_snake_case_fields(self):
        code, r = media_api.handle_ocr({
            "image_ref": "content://media/external/images/1",
            "fallback_text": "我打的回退文本",
            "fallback_conf": 0.9,
        })
        self.assertEqual(code, 200)
        self.assertEqual(r["source"], "content://media/external/images/1")
        self.assertAlmostEqual(r["confidence"], 0.9, places=3)
        self.assertEqual(r["text"], "我打的回退文本")
        self.assertEqual(r["engine"], "cloud-ocr-stub")   # 没传图 → 降级
        self.assertFalse(r["degraded"])                   # 有文本就不算降级

    def test_ocr_camel_case_still_works(self):
        code, r = media_api.handle_ocr({"imageRef": "x", "text": "t", "confidence": 0.7})
        self.assertEqual(r["source"], "x")
        self.assertAlmostEqual(r["confidence"], 0.7, places=3)

    def test_ocr_no_text_is_degraded(self):
        code, r = media_api.handle_ocr({})
        self.assertEqual(code, 200)
        self.assertTrue(r["degraded"])
        self.assertEqual(r["reason"], "NO_OCR_BACKEND")
        self.assertEqual(r["engine"], "cloud-ocr-stub")

    def test_asr_snake_case_and_degrade(self):
        code, r = media_api.handle_asr({"ref": "x", "fallback_text": "t",
                                        "fallback_conf": 0.8})
        self.assertEqual(code, 200)
        self.assertEqual(r["engine"], "asr-postponed")
        self.assertTrue(r["degraded"])
        self.assertAlmostEqual(r["confidence"], 0.8, places=3)

    def test_formula_without_image(self):
        code, r = media_api.handle_formula({"image_ref": "x"})
        self.assertEqual(code, 200)
        self.assertTrue(r["degraded"])
        self.assertEqual(r["engine"], "formula-no-image")
        self.assertEqual(r["count"], 0)

    def test_confidence_is_clamped(self):
        _, r = media_api.handle_ocr({"text": "t", "confidence": 9})
        self.assertEqual(r["confidence"], 1.0)
        _, r = media_api.handle_ocr({"text": "t", "confidence": "abc"})
        self.assertEqual(r["confidence"], 0.5)

    def test_bad_base64_warns_but_never_500(self):
        """坏 base64 → 不抛异常，走降级。"""
        code, r = media_api.handle_ocr({"ref": "x", "image": "!!!not-base64!!!",
                                        "text": "fb", "confidence": 0.3})
        self.assertEqual(code, 200)
        self.assertIn("engine", r)


class TestSizeGuards(unittest.TestCase):
    """超大输入不应被解码/外发，应直接降级并给出明确 reason。"""

    def test_ocr_image_too_large(self):
        big = "A" * (media_api.MAX_IMAGE_B64 + 1)
        code, r = media_api.handle_ocr({"image": big, "text": "fb", "confidence": 0.3})
        self.assertEqual(code, 200)
        self.assertTrue(r["degraded"])
        self.assertEqual(r["reason"], "IMAGE_TOO_LARGE")
        self.assertEqual(r["engine"], "ocr-too-large")

    def test_formula_image_too_large(self):
        big = "A" * (media_api.MAX_IMAGE_B64 + 1)
        code, r = media_api.handle_formula({"image": big})
        self.assertEqual(code, 200)
        self.assertEqual(r["reason"], "IMAGE_TOO_LARGE")
        self.assertEqual(r["count"], 0)

    def test_asr_audio_too_large(self):
        big = "A" * (media_api.MAX_AUDIO_B64 + 1)
        code, r = media_api.handle_asr({"audio": big, "text": "fb"})
        self.assertEqual(code, 200)
        self.assertEqual(r["reason"], "AUDIO_TOO_LARGE")
        self.assertEqual(r["engine"], "asr-too-large")

    def test_just_under_limit_is_not_rejected_by_guard(self):
        """低于上限不做拦截（后续可能因不是真图片而降级，但 reason 不应是 TOO_LARGE）。"""
        code, r = media_api.handle_ocr({"image": "A" * 100, "text": "fb"})
        self.assertEqual(code, 200)
        self.assertNotEqual(r.get("reason"), "IMAGE_TOO_LARGE")


class TestMalformedPayloadTypes(unittest.TestCase):
    """非字符串的媒体字段必须降级，不能抛异常（fuzz 发现过 AttributeError → 500）。"""

    def test_image_wrong_types_never_raise(self):
        for bad in ({"a": 1}, [1, 2], 12345, True, 3.14):
            with self.subTest(bad=bad):
                code, r = media_api.handle_ocr({"image": bad, "text": "fb",
                                                "confidence": 0.4})
                self.assertEqual(code, 200)
                self.assertEqual(r["text"], "fb")
                code, r = media_api.handle_formula({"image": bad})
                self.assertEqual(code, 200)
                self.assertEqual(r["count"], 0)

    def test_audio_wrong_types_never_raise(self):
        for bad in ({"a": 1}, [1], 999):
            with self.subTest(bad=bad):
                code, r = media_api.handle_asr({"audio": bad, "text": "fb"})
                self.assertEqual(code, 200)
                self.assertEqual(r["engine"], "asr-postponed")

    def test_ref_wrong_types_never_raise(self):
        for bad in ({"a": 1}, [1], 42):
            with self.subTest(bad=bad):
                code, r = media_api.handle_ocr({"ref": bad, "text": "fb"})
                self.assertEqual(code, 200)
                self.assertEqual(r["source"], "")   # 非 str 的 ref 不当作来源

    def test_nan_confidence_is_default_not_one(self):
        """NaN 不能被钳成 1.0（min(1.0, nan) 在 Python 里返回 1.0）。"""
        code, r = media_api.handle_ocr({"text": "t", "confidence": float("nan")})
        self.assertEqual(code, 200)
        self.assertEqual(r["confidence"], 0.5)

    def test_inf_confidence_clamped(self):
        code, r = media_api.handle_ocr({"text": "t", "confidence": float("inf")})
        self.assertLessEqual(r["confidence"], 1.0)


class TestDataUrlMalformed(unittest.TestCase):
    """畸形 data URL 不能抛（fuzz 抓到过 data:image/png;base64 缺逗号 → IndexError）。"""

    def test_data_url_without_comma(self):
        code, r = media_api.handle_ocr({"image": "data:image/png;base64",
                                        "text": "fb"})
        self.assertEqual(code, 200)
        self.assertEqual(r["text"], "fb")

    def test_data_url_empty_body(self):
        code, r = media_api.handle_ocr({"image": "data:image/png;base64,",
                                        "text": "fb"})
        self.assertEqual(code, 200)

    def test_audio_data_url_without_comma(self):
        code, r = media_api.handle_asr({"audio": "data:audio/wav;base64"})
        self.assertEqual(code, 200)
        self.assertEqual(r["engine"], "asr-postponed")

    def test_ref_data_url_without_comma(self):
        code, r = media_api.handle_ocr({"ref": "data:image/png;base64", "text": "fb"})
        self.assertEqual(code, 200)


class TestDegradedKeyConsistency(unittest.TestCase):
    """第 4 轮评估：三个接口的**成功路径**都要显式带 degraded=False。

    原先 /ocr、/asr 的成功返回没有 degraded 键，而 /formula 有 ——
    调用方得靠「没有这个键」推断成功。统一成显式字段。
    """

    def test_success_paths_include_degraded_false(self):
        from unittest import mock

        class Fake:
            def ocr_image(self, *a, **k):
                return {"text": "x", "confidence": 0.9, "engine": "qwen:fake", "latencyMs": 1}

            def asr_audio(self, *a, **k):
                return {"text": "x", "confidence": 0.9, "engine": "qwen:fake", "latencyMs": 1}

            def formula_latex(self, *a, **k):
                return {"latex": "x", "items": ["x"], "count": 1,
                        "engine": "qwen:fake", "latencyMs": 1}

        with mock.patch.object(media_api.llm, "default_client", lambda *a, **k: Fake()):
            for fn, payload in ((media_api.handle_ocr, {"image": "QUJD"}),
                                (media_api.handle_asr, {"audio": "QUJD"}),
                                (media_api.handle_formula, {"image": "QUJD"})):
                code, body = fn(payload)
                self.assertEqual(code, 200)
                self.assertIn("degraded", body, f"{fn.__name__} 成功路径缺 degraded 键")
                self.assertFalse(body["degraded"])

    def test_degraded_true_always_has_reason(self):
        for fn, payload in ((media_api.handle_ocr, {}),
                            (media_api.handle_asr, {}),
                            (media_api.handle_formula, {})):
            code, body = fn(payload)
            if body.get("degraded"):
                self.assertTrue(body.get("reason"), f"{fn.__name__} degraded 但无 reason")


class TestDependencyFailuresNever500(unittest.TestCase):
    """第 5 轮故障注入：依赖抛异常时，handler 不得把异常抛给 HTTP 层。"""

    def test_default_client_raises(self):
        from unittest import mock
        def boom(*a, **k):
            raise RuntimeError("boom")
        with mock.patch.object(media_api.llm, "default_client", boom):
            for fn, payload in ((media_api.handle_ocr, {"image": "QUJD"}),
                                (media_api.handle_asr, {"audio": "QUJD"}),
                                (media_api.handle_formula, {"image": "QUJD"})):
                code, body = fn(payload)
                self.assertEqual(code, 200, f"{fn.__name__} 依赖异常应仍返回 200")
                self.assertTrue(body.get("degraded"))
                self.assertIn("INTERNAL_ERROR", body.get("reason", ""))

    def test_client_method_raises(self):
        from unittest import mock

        class Raising:
            def ocr_image(self, *a, **k):
                raise RuntimeError("x")

            def asr_audio(self, *a, **k):
                raise RuntimeError("x")

            def formula_latex(self, *a, **k):
                raise RuntimeError("x")

        with mock.patch.object(media_api.llm, "default_client", lambda *a, **k: Raising()):
            for fn, payload in ((media_api.handle_ocr, {"image": "QUJD"}),
                                (media_api.handle_asr, {"audio": "QUJD"}),
                                (media_api.handle_formula, {"image": "QUJD"})):
                code, body = fn(payload)
                self.assertEqual(code, 200)
                self.assertTrue(body.get("degraded"))

    def test_ocr_local_raises(self):
        from unittest import mock
        with mock.patch.object(media_api.ocr_local, "ocr_local",
                               side_effect=RuntimeError("local boom")):
            code, body = media_api.handle_ocr({"image": "QUJD", "mode": "local"})
            self.assertEqual(code, 200)
            self.assertIn("engine", body)

    def test_malformed_client_return_no_keyerror(self):
        """客户端返回畸形（缺 engine / items 不是 list）→ 不得 KeyError。"""
        from unittest import mock

        class Weird:
            def ocr_image(self, *a, **k):
                return {"text": None, "confidence": "high", "engine": None, "latencyMs": "x"}

            def asr_audio(self, *a, **k):
                return {"text": 123}

            def formula_latex(self, *a, **k):
                return {"latex": None, "items": "not-a-list", "count": "many"}

        with mock.patch.object(media_api.llm, "default_client", lambda *a, **k: Weird()):
            for fn, payload in ((media_api.handle_ocr, {"image": "QUJD"}),
                                (media_api.handle_asr, {"audio": "QUJD"}),
                                (media_api.handle_formula, {"image": "QUJD"})):
                code, body = fn(payload)
                self.assertEqual(code, 200)
                self.assertIn("engine", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
