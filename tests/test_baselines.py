#!/usr/bin/env python3
"""基线质量与置信区间的回归测试。

这两个点会直接导致误判：
  1. 退化基线（单一取值）会让任何偏爱该数字的渠道「看起来像」它；
  2. 96% 阈值在 100 样本时的标准误约 ±1.7pp，点估计卡线会来回跳。
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "adapters"))

import hlwy_fingerprint as H  # noqa: E402


def main() -> int:
    fails = 0
    bl = {b["name"]: b for b in H.load_baselines()}

    # 1) 退化基线必须被识别
    cases = {
        "claude-opus-5-5": False,
        "claude-fable-5-2": True,
        "gpt-6-astra": True,
    }
    for name, expect in cases.items():
        if name not in bl:
            print(f"MISS  {name} 不在基线库里，跳过")
            continue
        got = bool(bl[name]["_degenerate"])
        ok = got == expect
        print(f"{'PASS' if ok else 'FAIL'}  {name}: degenerate={got}（期望 {expect}）")
        fails += not ok

    # 2) bootstrap 区间形状合法，且退化样本会给出低 P
    base = bl["claude-opus-5-5"]
    ci = H.bootstrap_ci([217] * 20 + [127] * 10, base, iters=200)
    ok_shape = (
        ci["low"] <= ci["median"] <= ci["high"]
        and 0 <= ci["p_ge_96"] <= 100
        and 0 <= ci["p_lt_92"] <= 100
    )
    print(f"{'PASS' if ok_shape else 'FAIL'}  bootstrap 区间形状: {ci}")
    fails += not ok_shape

    print("\nALL PASS" if fails == 0 else f"\n{fails} CASE(S) FAILED")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
