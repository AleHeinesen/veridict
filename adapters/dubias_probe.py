#!/usr/bin/env python3
"""Dubias / lm-detector 适配器（MIT，Ikaleio/lm-detector）

让模型写 1–355 的整数，比对分布指纹：
  * 参考库覆盖 83 个参考身份（库修订 2026-12-14）
  * 闭集排序 + 校准过的置信度（留出集 154/168 完全命中）
  * 四种协议：Anthropic Messages / OpenAI Chat Completions / Responses / Gemini generateContent
  * 可选分词器探测

上游形态：npm `lmfpd`、CLI `fpd`、Web lm.ikale.io、多语言 SDK。
这里用 PyPI 的 `lmfpd` 包（`pip install lmfpd`），它本身不带命令行入口，
所以包一层，输出和本仓库其它适配器一致的 JSON。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

try:
    import lmfpd
except ImportError:                                              # pragma: no cover
    sys.exit("缺少 lmfpd：./.venv/bin/pip install lmfpd")

API_MAP = {
    "anthropic": "messages",
    "openai": "chat_completions",
    "responses": "responses",
    "gemini": "gemini",
}


def _norm(x: str) -> str:
    return str(x or "").lower().replace(".", "-").replace("_", "-")


def summarize(result: dict, model: str, built_at: str | None = None) -> dict:
    """把 SDK 结果压成一张能读的表。"""
    analysis = result.get("analysis") or {}
    candidates = (analysis.get("results") or analysis.get("candidates")
                  or analysis.get("ranking") or [])
    target = _norm(model)
    named = None
    for i, c in enumerate(candidates):
        ident = c.get("identity") or c.get("model") or c.get("name") or ""
        hit = _norm(ident)
        if hit == target or (hit and (target.startswith(hit + "-") or hit.startswith(target + "-"))):
            named = (i, c)
            break

    top = candidates[0] if candidates else None
    return {
        "built_at": built_at or result.get("built_at") or analysis.get("built_at"),
        "candidates": [
            {"identity": c.get("identity") or c.get("model"),
             "confidence": c.get("confidence") or c.get("probability"),
             "score": c.get("score")}
            for c in candidates[:5]
        ],
        "top": (top or {}).get("identity") or (top or {}).get("model"),
        "top_confidence": (top or {}).get("confidence") or (top or {}).get("probability"),
        "claimed_rank": (named[0] + 1) if named else None,
        "claimed_confidence": (named[1].get("confidence") or named[1].get("probability")) if named else None,
        "evidence": analysis.get("evidence") or analysis.get("status"),
        "raw_keys": sorted(result.keys()),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Dubias/lm-detector 渠道指纹检测")
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--api-key", default=None, help="也可用 --api-key-env 指定的环境变量")
    ap.add_argument("--api-key-env", default="DUBIAS_KEY")
    ap.add_argument("--model", required=True)
    ap.add_argument("--api", default="anthropic", choices=sorted(API_MAP))
    ap.add_argument("--count", type=int, default=3, help="样本组数（上游上限 3）")
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--stream", action="store_true", help="用 SSE 流式请求（默认非流式）")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    if not a.api_key:
        a.api_key = os.environ.get(a.api_key_env, "")
    if not a.api_key:
        raise SystemExit(f"缺少 API key（--api-key 或环境变量 {a.api_key_env}）")

    t0 = time.time()
    det = lmfpd.load()
    result = det.detect(
        a.base_url, a.api_key, a.model,
        api=API_MAP[a.api], count=a.count, parallel=a.count,
        timeout=a.timeout, stream=a.stream,
    )
    payload = {
        "ok": True,
        "tool": "Dubias / lm-detector (lmfpd)",
        "model": a.model,
        "api": API_MAP[a.api],
        "elapsed_s": round(time.time() - t0, 1),
        "library_built_at": getattr(det, "built_at", None),
        "result": result,
        "summary": summarize(result, a.model, det.built_at),
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(text, encoding="utf-8")

    s = payload["summary"]
    print(f"[dubias] 库 {s.get('built_at')} · top={s.get('top')} "
          f"({s.get('top_confidence')}) · 声称模型排名 {s.get('claimed_rank')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
