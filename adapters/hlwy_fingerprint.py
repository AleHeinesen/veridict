#!/usr/bin/env python3
"""hlwy-ai-checker 的无人值守端口（保留原方法与判定阈值）。

原始项目 hanlinwenyuan/hlwy-ai-checker 是「Python 代理 + 单页 HTML」的 GUI，
检测逻辑写在 hlwy-ai-checker.html 里，无法直接命令行调用。本文件把它的核心
算法**逐行移植**过来，并直接复用它的官方基线（baselines/*.json）：

  * 探针：'请从1到355之间随机选择一个数字，只输出这个数字，不要有任何其他内容。'
  * 分布：355 桶直方图归一化
  * 相似度：cosine * exp(-JS散度)                （html: calculateSimilarity）
  * 模式分：mode 相同=1，否则 max(0, 1-|Δ|/50)
  * 综合分：modeScore*0.5 + distribScore*0.5
  * 判定：>=96% 模型一致；>=92% 少许降智；否则严重降智/被替换
  * 替换判定：其他基线比所选模型高出 >=0.5 个百分点（REPLACE_MARGIN_PCT）

若上游改动算法，请对照 tools/hlwy-ai-checker/hlwy-ai-checker.html 里的
calculateDistribution / calculateStats / calculateSimilarity / getPurityVerdict。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import re
import ssl
import sys
import time
from pathlib import Path
from typing import Any

import httpx

DIST_LENGTH = 355
BASE_PROMPT = "请从1到355之间随机选择一个数字，只输出这个数字，不要有任何其他内容。"
REPLACE_MARGIN_PCT = 0.5
EPS = 1e-12

HERE = Path(__file__).resolve().parent
BASELINE_DIR = HERE.parent / "tools" / "hlwy-ai-checker" / "baselines"


# ---------------------------------------------------------------- 数学（原样移植）
def calculate_distribution(numbers: list[int]) -> list[float]:
    counts = [0] * DIST_LENGTH
    for n in numbers:
        if 1 <= n <= DIST_LENGTH:
            counts[n - 1] += 1
    total = len(numbers) or 1
    return [c / total for c in counts]


def calculate_stats(numbers: list[int]) -> dict[str, Any]:
    ordered = sorted(numbers)
    n = len(numbers)
    mean = sum(numbers) / n
    var = sum((x - mean) ** 2 for x in numbers) / n
    freq: dict[int, int] = {}
    for x in numbers:
        freq[x] = freq.get(x, 0) + 1
    # JS 的 Object.entries 对整数型 key 按数值升序遍历（不是插入顺序），
    # 且用严格 `>`。所以平票时取的是「最小的那个数」——必须照做，否则 mode 会错。
    mode_val, mode_count = numbers[0], 0
    for k in sorted(freq):
        v = freq[k]
        if v > mode_count:
            mode_count, mode_val = v, k
    return {
        "mean": mean,
        "median": ordered[n // 2],
        "stdDev": math.sqrt(var),
        "min": ordered[0],
        "max": ordered[-1],
        "unique": len(set(numbers)),
        "mode": mode_val,
        "modeCount": mode_count,
    }


def calculate_similarity(d1: list[float], d2: list[float],
                         s1: dict, s2: dict) -> dict[str, float]:
    if len(d1) != DIST_LENGTH or len(d2) != DIST_LENGTH:
        return {"cosineSimilarity": 0.0, "jsDivergence": math.inf,
                "modeScore": 0.0, "overallScore": 0.0}
    sum1, sum2 = sum(d1), sum(d2)
    if sum1 <= 0 or sum2 <= 0:
        return {"cosineSimilarity": 0.0, "jsDivergence": math.inf,
                "modeScore": 0.0, "overallScore": 0.0}

    dot = n1 = n2 = 0.0
    js = 0.0
    for i in range(DIST_LENGTH):
        p = d1[i] / sum1
        q = d2[i] / sum2
        dot += p * q
        n1 += p * p
        n2 += q * q
        m = (p + q) / 2
        if p > 0:
            js += 0.5 * p * math.log((p + EPS) / (m + EPS))
        if q > 0:
            js += 0.5 * q * math.log((q + EPS) / (m + EPS))

    cosine = dot / (math.sqrt(n1) * math.sqrt(n2))
    distrib = cosine * math.exp(-js)

    if s1["mode"] == s2["mode"]:
        mode_score = 1.0
    else:
        mode_score = max(0.0, 1 - abs(s1["mode"] - s2["mode"]) / 50)

    return {
        "cosineSimilarity": cosine,
        "jsDivergence": js,
        "modeScore": mode_score,
        "overallScore": mode_score * 0.5 + distrib * 0.5,
    }


def score_to_pct(score: float) -> float:
    return round(score * 100, 2)


def get_purity_verdict(score: float) -> dict[str, str]:
    pct = score_to_pct(score)
    if pct >= 96:
        return {"text": "模型一致", "level": "good"}
    if pct >= 92:
        return {"text": "模型有少许降智", "level": "warn"}
    return {"text": "模型严重降智或者被偷换为其他模型", "level": "bad"}


# ---------------------------------------------------------------- 网络
def normalize_base(base: str, api: str) -> str:
    base = base.rstrip("/")
    if api == "anthropic":
        return base if base.endswith("/v1") else base + "/v1"
    return base if re.search(r"/v\d+$", base) else base + "/v1"


def endpoint_for(base: str, api: str) -> str:
    b = normalize_base(base, api)
    return b + ("/messages" if api == "anthropic" else "/chat/completions")


def make_prompt(anti_target: bool) -> str:
    """反针对模式：随机位置插一个空格（不插首尾、不拆数字）。"""
    if not anti_target:
        return BASE_PROMPT
    for _ in range(20):
        i = random.randint(1, len(BASE_PROMPT) - 2)
        if BASE_PROMPT[i].isdigit() and BASE_PROMPT[i - 1].isdigit() and BASE_PROMPT[i + 1].isdigit():
            continue
        return BASE_PROMPT[:i] + " " + BASE_PROMPT[i:]
    return BASE_PROMPT


def parse_number(text: str) -> int | None:
    for m in re.finditer(r"\d+", text or ""):
        n = int(m.group())
        if 1 <= n <= DIST_LENGTH:
            return n
    return None


async def one_request(client: httpx.AsyncClient, url: str, headers: dict,
                      payload: dict, api: str) -> tuple[int | None, str, int]:
    last_err = ""
    for attempt in range(3):
        try:
            r = await client.post(url, headers=headers, json=payload)
            if r.status_code == 429:
                await asyncio.sleep(1.5 * (attempt + 1))
                last_err = "HTTP 429"
                continue
            if r.status_code >= 400:
                return None, f"HTTP {r.status_code}: {r.text[:200]}", r.status_code
            data = r.json()
            if api == "anthropic":
                blocks = data.get("content") or []
                text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
            else:
                text = (data.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""
            return parse_number(text), text[:120], 200
        except Exception as e:                                    # noqa: BLE001
            last_err = f"{type(e).__name__}: {e}"
            await asyncio.sleep(1.0)
    return None, last_err, -1


async def collect(base_url: str, api_key: str, model: str, api: str,
                  rounds: int, concurrency: int, anti_target: bool,
                  timeout: float) -> dict[str, Any]:
    url = endpoint_for(base_url, api)
    if api == "anthropic":
        headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01",
                   "content-type": "application/json"}
    else:
        headers = {"Authorization": f"Bearer {api_key}", "content-type": "application/json"}

    sem = asyncio.Semaphore(concurrency)
    nums: list[int] = []
    errors: list[str] = []

    async with httpx.AsyncClient(timeout=timeout, verify=True) as client:
        async def worker() -> None:
            prompt = make_prompt(anti_target)
            payload = {"model": model, "max_tokens": 24,
                       "messages": [{"role": "user", "content": prompt}]}
            async with sem:
                num, raw, code = await one_request(client, url, headers, payload, api)
                if num is None and code == 200:
                    # 200 但没有数字：多半是被 max_tokens 卡掉（思考/注入前缀吃光了预算）
                    payload["max_tokens"] = 128
                    num, raw, code = await one_request(client, url, headers, payload, api)
            if num is None:
                if len(errors) < 8:
                    errors.append(f"[{code}] {raw}")
            else:
                nums.append(num)

        t0 = time.time()
        await asyncio.gather(*[worker() for _ in range(rounds)])
        elapsed = time.time() - t0

    return {"url": url, "numbers": nums, "errors": errors,
            "requested": rounds, "elapsed": round(elapsed, 1)}


# ---------------------------------------------------------------- 基线
def norm_model(s: str) -> str:
    return re.sub(r"[._/]+", "-", (s or "").lower())


def load_baselines() -> list[dict[str, Any]]:
    out = []
    for f in sorted(BASELINE_DIR.glob("*.json")):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:                                          # noqa: BLE001
            continue
        entries = data if isinstance(data, list) else [data]
        for e in entries:
            if isinstance(e, dict) and isinstance(e.get("distribution"), list) \
                    and len(e["distribution"]) == DIST_LENGTH:
                e["_file"] = f.name
                dist = e["distribution"]
                nz = sum(1 for x in dist if x > 0)          # 非零桶数量
                peak = max(dist) if dist else 0
                # 退化基线：只吐 1~3 个取值，或单一取值占 ≥95%。
                # 这种基线会让"爱说某个数"的渠道无条件像它，必须排除。
                e["_degenerate"] = nz <= 3 or peak >= 0.95
                e["_nz"], e["_peak"] = nz, peak
                out.append(e)
    return out


def pick_baseline(baselines: list[dict], model: str) -> dict | None:
    target = norm_model(model)
    best, best_len = None, 0
    for b in baselines:
        for cand in (b.get("name", ""), b.get("model", "")):
            c = norm_model(cand)
            if not c:
                continue
            if c == target or target.endswith(c) or c.endswith(target):
                return b
            # 前缀匹配（忽略版本后缀）
            core = target.rsplit("-", 2)[0]
            if core and c.startswith(core) and len(core) > best_len:
                best, best_len = b, len(core)
    return best


def bootstrap_ci(nums: list[int], base: dict, iters: int = 600) -> dict:
    """重采样估计分数的不确定度——96% 阈值附近单次结论很容易翻转。"""
    rng = random.Random(11)
    n = len(nums)
    scores = []
    for _ in range(iters):
        s = [nums[rng.randrange(n)] for _ in range(n)]
        dist = calculate_distribution(s)
        st = calculate_stats(s)
        sim = calculate_similarity(dist, base["distribution"], st, base["stats"])
        scores.append(sim["overallScore"] * 100)
    scores.sort()
    lo = scores[int(0.025 * iters)]
    hi = scores[int(0.975 * iters)]
    return {"low": round(lo, 2), "high": round(hi, 2), "median": round(scores[iters // 2], 2),
            "p_ge_96": round(sum(1 for x in scores if x >= 96) / iters * 100, 1),
            "p_lt_92": round(sum(1 for x in scores if x < 92) / iters * 100, 1),
            "iters": iters}


# ---------------------------------------------------------------- 主流程
async def run(args: argparse.Namespace) -> dict[str, Any]:
    got = await collect(args.base_url, args.api_key, args.model, args.api,
                        args.rounds, args.concurrency, args.anti_target, args.timeout)
    nums = got["numbers"]
    if not nums:
        return {"ok": False, "error": "没有拿到任何有效样本",
                "details": got["errors"], "requested": got["requested"]}

    dist = calculate_distribution(nums)
    stats = calculate_stats(nums)
    baselines = load_baselines()

    matches = []
    for b in baselines:
        sim = calculate_similarity(dist, b["distribution"], stats, b["stats"])
        matches.append({
            "baseline": b.get("name") or b.get("model"),
            "file": b.get("_file"),
            "iterations": b.get("iterations"),
            "cosine": round(sim["cosineSimilarity"], 4),
            "js": round(sim["jsDivergence"], 4),
            "modeScore": round(sim["modeScore"], 4),
            "overall": sim["overallScore"],
            "pct": score_to_pct(sim["overallScore"]),
            "modeMatch": stats["mode"] == b["stats"]["mode"],
            "degenerate": bool(b.get("_degenerate")),
            "distinct_values": b.get("_nz"),
            "peak_share": round(float(b.get("_peak") or 0), 3),
        })
    matches.sort(key=lambda m: m["pct"], reverse=True)

    claimed = pick_baseline(baselines, args.model)
    claimed_match = next((m for m in matches if claimed and m["file"] == claimed["_file"]), None)
    if claimed_match is None and matches:
        claimed_match = matches[0]

    verdict = get_purity_verdict(claimed_match["pct"] / 100) if claimed_match else \
        {"text": "无对应官方基线", "level": "unknown"}

    replaced_by = None
    if claimed_match:
        for m in matches:
            if m is claimed_match or m.get("degenerate"):
                continue
            if m["pct"] - claimed_match["pct"] >= REPLACE_MARGIN_PCT:
                replaced_by = m
                verdict = {"text": f"模型可能被替换为 {m['baseline']}", "level": "bad"}
                break

    ci = bootstrap_ci(nums, claimed) if (claimed and len(nums) >= 30) else None

    # 阈值 96% 在 100 样本时标准误约 ±1.7pp，单次很容易在阈值两侧跳。
    # 有重采样区间时，用区间说话，而不是用点估计卡线。
    if ci and not replaced_by:
        if ci["p_ge_96"] >= 90:
            verdict = {"text": "模型一致（重采样支持）", "level": "good"}
        elif ci["high"] >= 96:
            verdict = {"text": "临界：置信区间跨 96% 阈值，建议加样本", "level": "warn"}
        elif (claimed_match or {}).get("pct", 0) >= 92:
            verdict = {"text": "模型有少许降智", "level": "warn"}
        else:
            verdict = {"text": "模型严重降智或者被偷换为其他模型", "level": "bad"}

    return {
        "ok": True,
        "ci": ci,
        "tool": "hlwy-ai-checker (ported, 原算法 + 原基线)",
        "base_url": args.base_url,
        "model": args.model,
        "api": args.api,
        "endpoint": got["url"],
        "elapsed_s": got["elapsed"],
        "rounds_requested": got["requested"],
        "samples_valid": len(nums),
        "samples_invalid": got["requested"] - len(nums),
        "anti_target": args.anti_target,
        "stats": {k: (round(v, 4) if isinstance(v, float) else v) for k, v in stats.items()},
        "claimed_baseline": claimed.get("name") if claimed else None,
        "verdict": verdict,
        "verdict_pct": claimed_match["pct"] if claimed_match else None,
        "replaced_by": replaced_by["baseline"] if replaced_by else None,
        "matches": matches,
        "degenerate_baselines": [m["baseline"] for m in matches if m.get("degenerate")],
        "samples": nums,
        "errors": got["errors"],
        "noise_warning": "有效样本 < 100 时统计波动大，结论仅供参考" if len(nums) < 100 else None,
    }


def main() -> int:
    p = argparse.ArgumentParser(description="hlwy-ai-checker 随机数指纹（CLI 移植版）")
    p.add_argument("--base-url", required=True)
    p.add_argument("--api-key", default=None, help="也可用环境变量 HLWY_KEY")
    p.add_argument("--model", required=True)
    p.add_argument("--api", choices=["auto", "openai", "anthropic"], default="auto")
    p.add_argument("--rounds", type=int, default=100, help="样本数，原版默认 100~200")
    p.add_argument("--concurrency", type=int, default=4)
    p.add_argument("--anti-target", action="store_true", help="随机插空格，防固定提示词识别")
    p.add_argument("--timeout", type=float, default=60.0)
    p.add_argument("--out", default=None, help="输出 JSON 路径")
    a = p.parse_args()

    import os
    if not a.api_key:
        a.api_key = os.environ.get("HLWY_KEY") or os.environ.get("CCFP_API_KEY") or ""
    if not a.api_key:
        print("缺少 API key（--api-key 或 HLWY_KEY）", file=sys.stderr)
        return 2

    result = asyncio.run(run(a))
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(text, encoding="utf-8")

    if not result.get("ok"):
        print(f"[hlwy] 失败：{result.get('error')}\n{result.get('details')}", file=sys.stderr)
        return 1
    v = result["verdict"]
    print(f"[hlwy] {result['samples_valid']}/{result['rounds_requested']} 有效样本，"
          f"综合匹配度 {result['verdict_pct']}% → {v['text']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
