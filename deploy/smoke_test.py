"""部署冒烟测试 —— 部署完跑一次，不是只 ping 一下

用法：
    python deploy/smoke_test.py --base http://127.0.0.1:8000

默认 11 项是**只读（不写库）、不发媒体**的检查（无图/无音频 → 走降级路径），
同时验证「无 Key 时正确降级而不是 500」这一契约。
加 `--image <路径>` / `--audio <路径>` 才会真的发媒体（会调用云端、产生费用）。
默认**不写库**；加 `--write` 才跑 `/socratic/start`、`/assignment/start` 两项写库检查（建议只对测试库用）。

⚠️ 不是零云端调用：配置了 Key 时 `/search`（embedding）与 `/structure`（LLM）仍各可能发
少量云端请求（产生极少量费用）；要完全离线请清空 Key 再跑（S3，2026-12-18 复核）。

M10（2026-12-18 审核）：以前有个 `--deep` 参数只打印一句话，其实什么也不发 —— 已删掉，
换成真正会发请求的 `--image` / `--audio`。

退出码：0 全通过；1 有失败。
"""
from __future__ import annotations

import argparse
import base64
import json
import sys
import urllib.error
import urllib.request

OK = "\u2713"
NG = "\u2717"


def _request(req: urllib.request.Request, timeout: int):
    """统一请求 + 统一错误形状（get/post 共用，避免两份 try/except 漂移）。"""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, {"_err": e.read().decode("utf-8", "replace")[:200]}
    except Exception as e:  # noqa: BLE001
        return -1, {"_err": f"{type(e).__name__}: {e}"}


def post(base: str, path: str, body: dict, timeout: int = 60):
    req = urllib.request.Request(
        base + path, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    return _request(req, timeout)


def get(base: str, path: str, timeout: int = 30):
    return _request(urllib.request.Request(base + path), timeout)


def _check_health(base: str, check) -> bool:
    try:
        with urllib.request.urlopen(base + "/health", timeout=10) as r:
            st, body = r.status, json.loads(r.read())
    except Exception as e:  # noqa: BLE001
        print(f"  {NG} /health 不可达：{e}")
        print("     请确认服务已启动、端口和地址正确")
        return False
    check("/health 200 且 ok=true", st == 200 and body.get("ok") is True,
          f"stats={body.get('stats')}")
    return True


def _check_core(base: str, check) -> None:
    s, b = get(base, "/stats")
    check("/stats 200", s == 200 and isinstance(b, dict), f"keys={list(b)[:5]}")

    s, b = get(base, "/search?q=%E7%BA%A2%E9%BB%91%E6%A0%91&k=3")
    # /search 返回的是**列表**（有时外面包一层 dict），两种都接住
    if isinstance(b, list):
        n = len(b)
    elif isinstance(b, dict):
        n = sum(len(v) for v in b.values() if isinstance(v, list))
    else:
        n = -1
    check("/search 200 且有候选列表", s == 200 and n > 0, f"返回 {n} 条")

    s, b = post(base, "/structure", {"segments": []})
    check("/structure 200 且有 sections",
          s == 200 and isinstance(b.get("sections"), list), f"engine={b.get('engine')}")


def _check_media(base: str, check) -> None:
    """无媒体输入时必须**降级**，不能 500（并按引擎名区分是哪种降级）。"""
    s, b = post(base, "/ocr", {"text": "smoke"})
    ok = s == 200 and b.get("engine") in ("cloud-ocr-stub",) and b.get("text") == "smoke"
    check("/ocr 无图 → 降级(200, stub)", ok, f"engine={b.get('engine')}")

    s, b = post(base, "/asr", {"text": "smoke"})
    ok = s == 200 and b.get("engine") == "asr-postponed" and b.get("degraded") is True
    check("/asr 无音频 → 降级(200, postponed)", ok, f"engine={b.get('engine')}")

    s, b = post(base, "/formula", {})
    ok = s == 200 and b.get("engine") == "formula-no-image" and b.get("count") == 0
    check("/formula 无图 → 降级(200, no-image)", ok, f"engine={b.get('engine')}")

    # 超大输入守卫（不真的发 12MB，发个 13MB 的 —— 服务端应直接拒而不解码）
    big = "A" * (13 * 1024 * 1024)
    s, b = post(base, "/ocr", {"image": big})
    ok = s == 200 and b.get("reason") == "IMAGE_TOO_LARGE"
    check("/ocr 超大输入 → 守卫(IMAGE_TOO_LARGE)", ok, f"reason={b.get('reason')}")

    # 未授权路径不应 500
    s, b = post(base, "/ocr", {})
    check("/ocr 空 body 不 5xx", s < 500, f"HTTP {s}")


def _check_study(base: str, check, write: bool = False) -> None:
    """苏格拉底四步 / 四级作业模式 / 漏洞卡 / 出题排序。

    R7（2026-12-18 复核）：/socratic/start 与 /assignment/start 会**写库**
    （socratic_session / assignment_session）。默认**只读**，只在 `--write`
    时才跑这两项 —— 否则按 README 每跑一次冒烟就往生产 DB 里多一批会话。
    """
    if write:
        s, b = post(base, "/socratic/start",
                    {"course": "冒烟课", "kp_name": "冒烟点", "n": 3})
        ok = s == 200 and b.get("step") == "diagnose" and len(b.get("questions") or []) == 3
        check("/socratic/start 3 个诊断题", ok, f"step={b.get('step')}")

        s, b = post(base, "/assignment/start", {"question": "冒烟题"})
        ok = s == 200 and b.get("mode") in ("A", "B", "C")
        check("/assignment/start 默认 A/B/C", ok, f"mode={b.get('mode')}")

    s, b = get(base, "/hole_cards")
    ok = s == 200 and isinstance(b.get("cards"), list)
    check("/hole_cards 返回列表", ok, f"count={b.get('count')}")

    s, b = get(base, "/review/ranking")
    ok = s == 200 and isinstance(b, dict)
    check("/review/ranking 200 不 5xx", ok, f"HTTP {s}")


def _read_b64(path: str) -> str | None:
    try:
        with open(path, "rb") as f:
            return base64.b64encode(f.read()).decode()
    except Exception:  # noqa: BLE001
        return None


def _check_deep_image(base: str, path: str, check) -> None:
    b64 = _read_b64(path)
    if b64 is None:
        check("--image 可读", False, path)
        return
    s, b = post(base, "/ocr", {"image": b64, "source": path})
    ok = s == 200 and b.get("degraded") is False and bool(b.get("text"))
    check("--image 真 OCR", ok, f"engine={b.get('engine')} chars={len(b.get('text') or '')}")


def _check_deep_audio(base: str, path: str, check) -> None:
    b64 = _read_b64(path)
    if b64 is None:
        check("--audio 可读", False, path)
        return
    s, b = post(base, "/asr", {"audio": b64, "source": path})
    ok = s == 200 and b.get("degraded") is False and bool(b.get("text"))
    check("--audio 真 ASR", ok, f"engine={b.get('engine')} chars={len(b.get('text') or '')}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--image", default="", help="真发一张图做 OCR（会调云端、产生费用）")
    ap.add_argument("--audio", default="", help="真发一段音频做 ASR（会调云端、产生费用）")
    ap.add_argument("--write", action="store_true",
                    help="额外跑写入类检查（/socratic/start、/assignment/start 会落库；建议只对测试库用）")
    args = ap.parse_args()
    base = args.base.rstrip("/")

    results = []

    def check(name, cond, detail=""):
        results.append((name, bool(cond), detail))
        print(f"  {OK if cond else NG} {name:<34} {detail}")

    print(f"  smoke test -> {base}")
    print("=" * 78)
    if not _check_health(base, check):
        return 1
    _check_core(base, check)
    _check_media(base, check)
    _check_study(base, check, write=args.write)
    if args.image:
        _check_deep_image(base, args.image, check)
    if args.audio:
        _check_deep_audio(base, args.audio, check)

    print("=" * 78)
    bad = [r for r in results if not r[1]]
    print(f"  {len(results) - len(bad)}/{len(results)} 通过"
          + ("  ✅" if not bad else f"  ❌ 失败 {len(bad)} 项"))
    for name, _, detail in bad:
        print(f"     - {name}: {detail}")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
