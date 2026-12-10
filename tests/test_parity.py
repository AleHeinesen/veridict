#!/usr/bin/env python3
"""校验 hlwy 移植版与原 JS 实现数值一致（用 tests/parity_js.json 做基准）。

原版逻辑在 tools/hlwy-ai-checker/hlwy-ai-checker.html：
  calculateDistribution / calculateStats / calculateSimilarity
这里用 node 跑同一份函数产生参照值，再和我方 Python 实现逐项比对。
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "adapters"))

import hlwy_fingerprint as H  # noqa: E402


def close(a: float, b: float, eps: float = 1e-9) -> bool:
    return abs(a - b) <= eps * max(1.0, abs(a), abs(b))


def main() -> int:
    ref = json.loads((ROOT / "tests" / "parity_js.json").read_text(encoding="utf-8"))
    fails = 0

    for i, case in enumerate(ref):
        if "a" not in case:          # 最后一个 case 只有分布
            continue
        a, b = case["a"], case["b"]
        d1, d2 = H.calculate_distribution(a), H.calculate_distribution(b)
        s1, s2 = H.calculate_stats(a), H.calculate_stats(b)
        sim = H.calculate_similarity(d1, d2, s1, s2)

        checks = {
            "cosine": (sim["cosineSimilarity"], case["sim"]["cosineSimilarity"]),
            "js": (sim["jsDivergence"], case["sim"]["jsDivergence"]),
            "modeScore": (sim["modeScore"], case["sim"]["modeScore"]),
            "overall": (sim["overallScore"], case["sim"]["overallScore"]),
            "mean": (s1["mean"], case["s1"]["mean"]),
            "median": (s1["median"], case["s1"]["median"]),
            "stdDev": (s1["stdDev"], case["s1"]["stdDev"]),
            "mode": (s1["mode"], case["s1"]["mode"]),
            "modeCount": (s1["modeCount"], case["s1"]["modeCount"]),
            "unique": (s1["unique"], case["s1"]["unique"]),
        }
        bad = {k: v for k, v in checks.items() if not close(v[0], v[1])}
        status = "PASS" if not bad else f"FAIL {bad}"
        print(f"case {i}: {status}")
        fails += bool(bad)

    identical = ref[-1]["sim"]
    print(f"identical-case overall={identical['overallScore']} "
          f"(期望 1.0) -> {'PASS' if close(identical['overallScore'], 1.0) else 'FAIL'}")

    # 判定阈值
    print("verdict(0.99) =", H.get_purity_verdict(0.99))
    print("verdict(0.95) =", H.get_purity_verdict(0.95))
    print("verdict(0.80) =", H.get_purity_verdict(0.80))

    print("\nALL PASS" if fails == 0 else f"\n{fails} CASE(S) FAILED")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
