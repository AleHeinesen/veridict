#!/usr/bin/env python3
"""run_detect.py —— 中转站「是不是真·宣称模型」两路组合检测。

一次输入 base_url + key + model，跑两套互补的检测：

  1. Dubias / lm-detector → 数字分布指纹，83 个参考身份的闭集排序（到底是哪个模型）
  2. ccfingerprint        → 能力 / 知识 / 身份 + iq 降智检测和 reasoning effort
                              （有没有被降智 / 思考强度是不是被削）

每家结果单独落盘，最后合成一份 report.md + summary.json。

用法：
  ./run_detect.py --base-url https://api.example.com --model gpt-6.3-astra --key sk-xxx
  ./run_detect.py ... --api responses --reasoning-effort max --effort-check
  ./run_detect.py ... --official-key sk-xxx     # 额外拿官方端点做同题基线对比
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _load_dotenv(path: Path) -> None:
    """极简 .env：KEY=VALUE，已存在的环境变量优先。"""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv(ROOT / ".env")

# 报告目录：默认仓库内 reports/，可用 --out 或 RELAY_REPORTS_DIR 覆盖
REPORTS_HOME = Path(os.environ.get("RELAY_REPORTS_DIR") or (ROOT / "reports"))
VENV_PY = ROOT / ".venv" / "bin" / "python"
DUBIAS = ROOT / "adapters" / "dubias_probe.py"
CCFP = ROOT / "tools" / "ccfingerprint" / "bin" / "ccfp.js"

OFFICIAL_BASE_URLS = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com/v1",
    "responses": "https://api.openai.com/v1",
    "gemini": "https://generativelanguage.googleapis.com",
}

# 无论用哪个 python 启动，都自动切到本目录的 venv（依赖都在里面）
if VENV_PY.exists() and Path(sys.executable).resolve() != VENV_PY.resolve():
    os.execv(str(VENV_PY), [str(VENV_PY), str(Path(__file__).resolve()), *sys.argv[1:]])


# ------------------------------------------------------------------ 小工具
SECRETS: list[str] = []


def redact(text: str) -> str:
    """把命令与输出里的 key 抹掉，避免写进 *.log。"""
    if not text:
        return text
    for sec in SECRETS:
        if sec and len(sec) >= 12:
            text = text.replace(sec, mask(sec))
    return re.sub(r"\bsk-[A-Za-z0-9_-]{16,}", lambda m: m.group(0)[:6] + "…" + m.group(0)[-4:], text)


def mask(key: str) -> str:
    if not key:
        return "(none)"
    return key[:6] + "…" + key[-4:] if len(key) > 12 else "***"


def node_bin() -> str:
    for cand in (os.environ.get("NODE_BIN"), shutil.which("node")):
        if cand and Path(cand).exists():
            return cand
    for cand in ("/opt/homebrew/bin/node", "/usr/local/bin/node", "/usr/bin/node"):
        if Path(cand).exists():
            return cand
    sys.exit("找不到 node：装 Node 20+ 或设置 NODE_BIN=<path/to/node>")


def load_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:                                              # noqa: BLE001
        return None


def _stdout_json(text: str) -> dict | None:
    """ccfp --json prints one JSON object; tolerate a banner before it."""
    text = text or ""
    i = text.find("{")
    dec = json.JSONDecoder()
    while i >= 0:
        try:
            obj, _ = dec.raw_decode(text[i:])
            if isinstance(obj, dict):
                return obj
        except Exception:                                          # noqa: BLE001
            pass
        i = text.find("{", i + 1)
    return None


def step(name: str, cmd: list[str], *, cwd: Path | None = None,
         env_extra: dict | None = None, timeout: int = 900,
         out_dir: Path, quiet: bool = True) -> dict:
    env = os.environ.copy()
    env.update(env_extra or {})
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=str(cwd or ROOT), env=env, timeout=timeout,
                           capture_output=True, text=True)
        rc, out, err = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        rc, out, err = 124, "", f"超时（>{timeout}s）"
    dt = round(time.time() - t0, 1)
    (out_dir / f"{name}.log").write_text(
        redact(f"$ {' '.join(cmd)}\n\nexit={rc}  {dt}s\n\n--- stdout ---\n{out}\n\n--- stderr ---\n{err}"),
        encoding="utf-8")
    if not quiet:
        print(f"  [{name}] rc={rc} {dt}s")
    return {"name": name, "rc": rc, "stdout": out, "stderr": err, "seconds": dt}


# ------------------------------------------------------------------ 协议探测
def _fallback_api(model: str) -> str:
    m = (model or "").lower()
    if "claude" in m:
        return "anthropic"
    if "gemini" in m:
        return "gemini"
    return "openai"


def probe_protocol(base_url: str, key: str, model: str, timeout: float = 30) -> tuple[str, str]:
    import httpx
    base = base_url.rstrip("/")

    def joined(tail: str) -> str:
        if base.endswith(tail):
            return base
        if re.search(r"/v\d+(?:alpha|beta)?(?:/openai)?$", base):
            return base + tail
        return base + "/v1" + tail

    mid = (model or "").removeprefix("models/")
    if ":generateContent" in base:
        gemini_url = base
    elif re.search(r"/v\d+(?:alpha|beta)?$", base):
        gemini_url = f"{base}/models/{mid}:generateContent"
    else:
        gemini_url = f"{base}/v1beta/models/{mid}:generateContent"

    try:
        with httpx.Client(timeout=timeout) as c:
            r = c.post(joined("/messages"),
                       headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                       json={"model": model, "max_tokens": 1,
                             "messages": [{"role": "user", "content": "hi"}]})
            if r.status_code == 200 and ("content" in r.text or "type" in r.text):
                return "anthropic", "探测 /v1/messages 成功"
            r2 = c.post(joined("/chat/completions"),
                        headers={"Authorization": f"Bearer {key}"},
                        json={"model": model, "max_tokens": 1,
                              "messages": [{"role": "user", "content": "hi"}]})
            if r2.status_code == 200 and "choices" in r2.text:
                return "openai", "探测 /v1/chat/completions 成功"
            r3 = c.post(joined("/responses"),
                        headers={"Authorization": f"Bearer {key}"},
                        json={"model": model, "input": "hi",
                              "max_output_tokens": 16})
            if r3.status_code == 200 and ("output" in r3.text or "response" in r3.text):
                return "responses", "探测 /v1/responses 成功"
            r4 = c.post(gemini_url,
                        headers={"x-goog-api-key": key},
                        json={"contents": [{"parts": [{"text": "hi"}]}],
                              "generationConfig": {"maxOutputTokens": 16}})
            if r4.status_code == 200 and ("candidates" in r4.text or "promptFeedback" in r4.text):
                return "gemini", "探测 Gemini generateContent 成功"
            return (_fallback_api(model),
                    f"四种协议都未探通（{r.status_code}/{r2.status_code}/{r3.status_code}/{r4.status_code}），按模型名推断")
    except Exception as e:                                        # noqa: BLE001
        return (_fallback_api(model), f"探测异常（{type(e).__name__}），按模型名推断")


# ------------------------------------------------------------------ 模型认知预检
def preflight(a, api: str) -> dict:
    """开跑前先确认 ccfingerprint 认不认识你要测的模型（Dubias 用运行时参考库）。"""
    out: dict = {}

    # ccfingerprint：身份表里有没有
    try:
        p1 = subprocess.run([node_bin(), str(CCFP), "models", a.model],
                            capture_output=True, text=True, timeout=60)
        stdout = p1.stdout or ""
        first = stdout.strip().splitlines()[0][:80] if stdout.strip() else ""
        known = p1.returncode == 0 and "身份表里没有" not in stdout
        if not stdout.strip():
            first = f"预检命令失败（exit={p1.returncode}）{(p1.stderr or '').strip()[:100]}"
        out["ccfp"] = {"known": known, "detail": first}
    except Exception as e:                                          # noqa: BLE001
        out["ccfp"] = {"known": False, "detail": f"预检失败：{e}"}
    return out


# ------------------------------------------------------------------ 列模型
def list_models(base_url: str, key: str, timeout: float = 25) -> list[str]:
    import httpx
    base = base_url.rstrip("/")
    headers = {"Authorization": f"Bearer {key}", "x-api-key": key}
    for path in ("/v1/models", "/models"):
        try:
            r = httpx.get(base + path, headers=headers, timeout=timeout)
            if r.status_code == 200:
                data = r.json().get("data") or []
                return [m.get("id") for m in data if isinstance(m, dict) and m.get("id")]
        except Exception:                                          # noqa: BLE001
            continue
    return []


# ------------------------------------------------------------------ 运行步骤
def run_dubias(a, api, out_dir) -> dict:
    out = out_dir / "dubias.json"
    cmd = [str(VENV_PY), str(DUBIAS),
           "--base-url", a.base_url, "--model", a.model, "--api", api,
           "--api-key-env", "DUBIAS_KEY", "--count", "3", "--out", str(out)]
    r = step("dubias", cmd, env_extra={"DUBIAS_KEY": a.key}, out_dir=out_dir)
    return {"step": r, "data": load_json(out) or {}}


def official_target(a, api: str) -> tuple[str, str]:
    """官方端点的协议与地址；默认跟被检端点同协议。"""
    off_api = a.official_api or api
    if off_api not in OFFICIAL_BASE_URLS:
        off_api = "anthropic" if api == "anthropic" else "openai"
    off_base = a.official_base_url or OFFICIAL_BASE_URLS[off_api]
    return off_api, off_base


def run_ccfp(a, api, out_dir) -> dict:
    node = node_bin()
    env = {"CCFP_API_KEY": a.key}
    baseline = None

    if a.official_key:
        off_api, off_base = official_target(a, api)
        off_model = getattr(a, "official_model", None) or a.model
        base_rep = out_dir / "ccfp-official-baseline.json"
        cmd0 = [
            node, str(CCFP), "probe",
            "--api", off_api, "--base-url", off_base, "--model", off_model,
            "--api-key-env", "CCFP_OFFICIAL_KEY",
            "--report", str(base_rep),
            "--output", str(out_dir / "ccfp-official-verdict.md"),
        ]
        if a.quick:
            cmd0.append("--quick")
        if a.audio:
            cmd0.append("--audio")
        r0 = step("ccfp-official", cmd0,
                  env_extra={"CCFP_OFFICIAL_KEY": a.official_key}, out_dir=out_dir)
        if r0["rc"] == 0 and base_rep.exists():
            baseline = base_rep

    report = out_dir / "ccfp-report.json"
    cmd = [node, str(CCFP), "probe",
           "--api", api, "--base-url", a.base_url, "--model", a.model,
           "--api-key-env", "CCFP_API_KEY",
           "--runs", str(a.runs),
           "--report", str(report),
           "--output", str(out_dir / "ccfp-verdict.md"),
           "--json", "--lang", "zh"]
    if a.quick:
        cmd.append("--quick")
    if baseline:
        cmd += ["--baseline", str(baseline)]
    if a.audio:
        cmd.append("--audio")
    r = step("ccfp", cmd, env_extra=env, out_dir=out_dir)

    verdict = _stdout_json(r["stdout"])
    if verdict:
        (out_dir / "ccfp-verdict.json").write_text(
            json.dumps(verdict, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"step": r, "verdict": verdict, "report_file": report}


def run_ccfp_iq(a, api, out_dir, *, baseline: Path | None = None,
                official: bool = False) -> dict:
    """跑 ccfp iq：降智检测 / reasoning tokens / --effort-check。"""
    node = node_bin()
    name = "ccfp-iq-official" if official else "ccfp-iq"
    report = out_dir / ("ccfp-iq-official.json" if official else "ccfp-iq-report.json")
    md = out_dir / f"{name}.md"
    verdict_file = out_dir / f"{name}-verdict.json"

    if official:
        api2, base_url = official_target(a, api)
        model2 = getattr(a, "official_model", None) or a.model
        key_env = "CCFP_OFFICIAL_KEY"
        env_extra = {"CCFP_OFFICIAL_KEY": a.official_key}
    else:
        api2, base_url = api, a.base_url
        model2 = a.model
        key_env = "CCFP_API_KEY"
        env_extra = {"CCFP_API_KEY": a.key}

    cmd = [node, str(CCFP), "iq",
           "--api", api2, "--base-url", base_url, "--model", model2,
           "--api-key-env", key_env,
           "--level", a.iq_level,
           "--report", str(report),
           "--output", str(md),
           "--json", "--lang", "zh",
           "--rounds", str(a.iq_rounds)]
    if a.iq_seed is not None:
        cmd += ["--seed", str(a.iq_seed)]
    if a.reasoning_effort:
        cmd += ["--reasoning-effort", a.reasoning_effort]
    if a.effort_check:
        cmd.append("--effort-check")
    if baseline:
        cmd += ["--baseline", str(baseline)]

    r = step(name, cmd, env_extra=env_extra, out_dir=out_dir)
    verdict = _stdout_json(r["stdout"])
    if verdict:
        verdict_file.write_text(json.dumps(verdict, ensure_ascii=False, indent=2),
                                encoding="utf-8")
    return {"step": r, "verdict": verdict, "report": load_json(report) or {}}


# ------------------------------------------------------------------ 汇总
def summarize_dubias(d: dict | None, skipped: bool = False) -> dict:
    if skipped:
        return {"ok": False, "skipped": True, "line": "已跳过"}
    if not d:
        return {"ok": False, "line": "未产出结果（见 dubias.log）"}

    a = ((d.get("result") or {}).get("analysis") or {})
    ranking = a.get("results") or []
    if a.get("decision") != "scored" or not ranking:
        ev = a.get("evidence") or {}
        return {"ok": False,
                "line": ev.get("label") or (d.get("result") or {}).get("error") or "无排序结果",
                "note": ev.get("reason")}

    def norm(x: str) -> str:
        x = re.sub(r"[._]+", "-", (x or "").lower())
        return re.sub(r"-z$", "", x)

    top = ranking[0]
    target = norm(d.get("model"))
    names = [norm(r.get("model")) for r in ranking]
    mine = next((i for i, n in enumerate(names) if n == target), None)
    if mine is None:
        # 中转站常见的自定义后缀（如 gemini-4-neon-max / gpt-6.3-astra-max）
        mine = next((i for i, n in enumerate(names)
                     if n and target and (target.startswith(n + "-") or n.startswith(target + "-"))),
                    None)
    prob = float(top.get("probability") or 0)
    return {
        "ok": True,
        "score": round(prob * 100, 1),
        "verdict": f"最像 {top.get('model')}（{round(prob * 100, 1)}%）",
        "claimed_id": d.get("model"),
        "claimed_rank": (mine + 1) if mine is not None else None,
        "top": top.get("model"),
        "family": a.get("family_prediction_name"),
        "candidates": [{"identity": r.get("model"),
                        "confidence": round(float(r.get("probability") or 0) * 100, 2)}
                       for r in ranking[:5]],
        "built_at": d.get("library_built_at"),
        "note": (a.get("evidence") or {}).get("label"),
    }


def summarize_ccfp(v: dict | None, skipped: bool = False) -> dict:
    if skipped:
        return {"ok": False, "skipped": True, "line": "已跳过"}
    if not v:
        return {"ok": False, "line": "未拿到 JSON 结论（见 ccfp.log）"}
    cap = v.get("capability") or {}
    know = v.get("knowledge") or {}
    ratio = cap.get("ratio")
    api = v.get("api") or {}
    returned = ", ".join(str(m.get("value")) for m in (api.get("returnedModels") or [])
                         if isinstance(m, dict) and m.get("value"))
    return {
        "ok": True,
        "score": round(float(v.get("confidence") or 0), 1),
        "verdict": v.get("conclusion") or v.get("level"),
        "level": v.get("level"),
        "claimed": (v.get("claimed") or {}).get("model_id"),
        "cap": (round(float(ratio) * 100, 1) if isinstance(ratio, (int, float)) else None),
        "cap_label": cap.get("label"),
        "downgrade": cap.get("downgrade"),
        "cutoff": know.get("latest_known"),
        "cutoff_next": know.get("earliest_unknown"),
        "identity_mismatch": v.get("identity_mismatch"),
        "returned": returned or None,
        "audio": v.get("audio"),
        "flags": v.get("flags") or [],
    }


def _median(xs: list[float]) -> float | None:
    xs = sorted(x for x in xs if isinstance(x, (int, float)))
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def _iq_effort_check(report: dict | None) -> dict | None:
    """Recompute ccfp iq's effort_check stats from the raw report.

    `ccfp iq --json` 的摘要里没有 effort_check；原始 report 里有。
    这里按 ccfp 自己的定义算难题在选定 effort 与 low 下的 reasoning_tokens 差。
    """
    report = report or {}
    ec = report.get("effort_check") or {}
    if not ec:
        return None
    rounds = report.get("rounds") or []
    main = {}
    if rounds and isinstance(rounds[0], dict):
        for r in rounds[0].get("results") or []:
            if not isinstance(r, dict):
                continue
            meta = r.get("meta") or {}
            rt = meta.get("reasoning_tokens")
            if isinstance(rt, (int, float)) and not isinstance(rt, bool):
                main[r.get("id")] = rt

    pairs = []
    for r in ec.get("results") or []:
        if not isinstance(r, dict):
            continue
        meta = r.get("meta") or {}
        if meta.get("error"):
            continue
        low = meta.get("reasoning_tokens")
        high = main.get(r.get("id"))
        if isinstance(low, (int, float)) and isinstance(high, (int, float)):
            pairs.append((high, low))
    high = _median([p[0] for p in pairs])
    low = _median([p[1] for p in pairs])
    ratio = None
    if high is not None and low is not None:
        ratio = (round(high / low, 2) if low else (None if high == 0 else float("inf")))
    return {"effort": ec.get("compared_with"), "pairs": len(pairs),
            "high": high, "low": low, "ratio": ratio}


def summarize_ccfp_iq(v: dict | None, report: dict | None = None,
                      skipped: bool = False) -> dict:
    if skipped:
        return {"ok": False, "skipped": True, "line": "已跳过"}
    if not v:
        return {"ok": False, "line": "未拿到 iq 的 JSON 结论（见 ccfp-iq.log）"}
    out = {
        "ok": True,
        "score": v.get("score"),
        "verdict": v.get("verdict"),
        "label": v.get("label"),
        "level": v.get("level"),
        "seed": v.get("seed"),
        "pass_rate": v.get("pass_rate") or {},
        "reasoning": v.get("reasoning") or {},
        "tokens_per_second": v.get("tokens_per_second"),
        "flags": v.get("flags") or [],
        "baseline": v.get("baseline"),
        "context": v.get("context"),
        "long_output": v.get("long_output"),
    }
    ec = _iq_effort_check(report)
    if ec:
        out["effort_check"] = ec
    return out


def cross_check(du: dict, c: dict, iq: dict) -> list[str]:
    notes: list[str] = []

    for item, label in ((du, "Dubias"), (c, "ccfingerprint"), (iq, "ccfingerprint iq")):
        if item.get("skipped"):
            notes.append(f"{label} 已按参数跳过。")
        elif not item.get("ok") and not item.get("line"):
            notes.append(f"{label} 没跑出结果 —— 这一维缺失。")

    # 1) 身份：以 Dubias 的闭集排序为主
    if du.get("ok"):
        rank, conf, top = du.get("claimed_rank"), du.get("score") or 0, du.get("top")
        if rank == 1 and conf >= 90:
            notes.append(f"身份：Dubias 闭集排序第 1 名 `{top}`（{conf}%），支持宣称模型。")
        elif rank == 1:
            notes.append(f"身份：Dubias 最像 `{top}`，但置信度只有 {conf}%，证据偏弱。")
        elif rank is None:
            notes.append(f"身份：Dubias 参考库里没有与 `{du.get('claimed_id')}` 匹配的条目"
                         f"（可能名称/后缀不一致），无法按名称核对；最像 `{top}`（{conf}%）。")
        else:
            notes.append(f"⚠️ 【疑似换模型】Dubias 排序否认声称模型：最像 `{top}`，"
                         f"声称模型排第 {rank}。")

    # 2) ccfingerprint 的 probe 与 iq 是同一工具的两种证据，分开读
    if c.get("ok"):
        one = (f"ccfingerprint：可信度 {c.get('score')} → {c.get('verdict')}"
               f"，能力通过率 {c.get('cap')}%")
        if c.get("cutoff"):
            one += f"，推断知识截止 {c.get('cutoff')}"
        notes.append(one + "。")
        for f in (c.get("flags") or [])[:3]:
            if isinstance(f, str):
                notes.append(f"ccfp flag：{f}")

    if iq.get("ok"):
        notes.append(f"ccfingerprint iq：{iq.get('label')}（{iq.get('score')}/100，{iq.get('verdict')}）。")
        for f in iq.get("flags") or []:
            if isinstance(f, dict) and f.get("strong"):
                notes.append("⚠️ " + str(f.get("message") or f.get("kind") or ""))
        ec = iq.get("effort_check") or {}
        if ec.get("pairs"):
            ratio = ec.get("ratio")
            ratio_txt = f"{ratio}×" if isinstance(ratio, (int, float)) else "—"
            notes.append(f"思考强度对照（{ec.get('effort')} vs low）：难题 reasoning_tokens 中位数 "
                         f"{ec.get('high')} / {ec.get('low')}（{ratio_txt}，{ec.get('pairs')} 题）。")
            if ec.get("pairs", 0) >= 4 and isinstance(ratio, (int, float)) and ratio < 1.2:
                notes.append("⚠️ 两档 reasoning tokens 几乎相同 —— 接口可能忽略 reasoning effort。")

    return notes


def build_report(a, api, api_reason, c, du, iq, pre, out_dir) -> Path:
    notes = cross_check(du, c, iq)
    for name, info in (pre or {}).items():
        if not info.get("known"):
            notes.append(f"⚠️ {name} 不认识 `{a.model}`：{info.get('detail')}")

    def cell(x, k, suffix=""):
        val = x.get(k)
        return f"{val}{suffix}" if val not in (None, "") else "—"

    params = [f"runs={a.runs}", f"iq={getattr(a, 'iq_level', '—')}"]
    if a.quick:
        params.append("quick")
    if getattr(a, "reasoning_effort", None):
        params.append(f"effort={a.reasoning_effort}")
    if getattr(a, "effort_check", False):
        params.append("effort-check")
    if getattr(a, "audio", False):
        params.append("audio")
    if a.official_key:
        params.append("official-baseline")

    lines = [
        "# 中转站检测报告",
        "",
        f"- 目标：`{a.base_url}`",
        f"- 模型：`{a.model}`",
        f"- 协议：**{api}**（{api_reason}）",
        f"- 时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"- Key：`{getattr(a, 'key_masked', None) or mask(a.key)}`",
        f"- 参数：{' '.join(params)}",
        "",
        "## 〇、模型支持预检",
        "",
        "| 工具 | 认识这个模型？ | 说明 |",
        "|---|---|---|",
    ]
    for name, info in (pre or {}).items():
        lines.append(f"| {name} | {'✅' if info.get('known') else '⚠️ 否'} | {info.get('detail') or ''} |")
    lines.append("| dubias | ℹ️ | 参考库运行时加载（版本见结果），闭集排序给出最像的候选 |")
    lines += [
        "",
        "## 一、结果",
        "",
        "| 工具 | 关键分数 | 判定 | 覆盖的维度 |",
        "|---|---|---|---|",
        f"| Dubias 数字指纹 | {cell(du,'score')} | {cell(du,'verdict') if du.get('ok') else (du.get('line') or '—')} | 闭集排序：到底是哪个模型 |",
        f"| ccfingerprint | {cell(c,'score')} | {cell(c,'verdict')} | 能力/知识/接口元数据 |",
        f"| ccfingerprint iq | {cell(iq,'score')} | {cell(iq,'label') if iq.get('ok') else (iq.get('line') or '—')} | 降智 / 思考强度 |",
        "",
        "## 二、判读",
        "",
    ]
    lines += [f"- {n}" for n in notes] or ["- 两个维度的核心结果都正常返回，未见明显异常信号。"]

    lines += ["", "## 三、明细", "", "### 1. Dubias 数字指纹（闭集排序）", ""]
    if du.get("ok"):
        rank_txt = f"第 {du.get('claimed_rank')} 名" if du.get("claimed_rank") else "未知（参考库无同名条目）"
        lines += [f"- 声称模型排名 **{rank_txt}**，最像 `{du.get('top')}`，"
                  f"置信度 {du.get('score')}",
                  f"- 参考库修订：{du.get('built_at')}"]
        lines += ["", "| 候选 | 置信度 |", "|---|---|"]
        for cand in du.get("candidates", [])[:5]:
            lines.append(f"| {cand.get('identity')} | {cand.get('confidence')} |")
    else:
        lines.append(f"- 未给出排序：{du.get('line')}")
        if du.get("note"):
            lines.append(f"  - {du['note']}")

    lines += ["", "### 2. ccfingerprint", ""]
    if c.get("ok"):
        lines += [
            f"- 可信度 **{c['score']}** → **{c['verdict']}**（level={c.get('level')}）",
            f"- 声称：`{c.get('claimed')}`；实际返回：`{c.get('returned') or '—'}`",
            f"- 能力通过率：{c.get('cap')}%（{c.get('cap_label')}）；推断知识截止：{c.get('cutoff')}"
            f"（{c.get('cutoff_next')} 起未知）",
        ]
        audio = c.get("audio") or {}
        if audio:
            lines.append(f"- 音频探针（实验性）：{audio.get('status')}，"
                         f"{audio.get('passed')}/{audio.get('total')}")
        if c.get("flags"):
            lines.append(f"- flags：{', '.join(map(str, c['flags'][:8]))}")
    else:
        lines.append(f"- 失败：{c.get('line')}")

    lines += ["", "### 3. ccfingerprint iq（降智 / 思考强度）", ""]
    if iq.get("ok"):
        pr = iq.get("pass_rate") or {}
        rs = iq.get("reasoning") or {}
        lines += [
            f"- 结论：**{iq.get('label')}**（{iq.get('verdict')}），得分 **{iq.get('score')}/100**",
            f"- 正确率：easy {pr.get('easy')} · medium {pr.get('medium')} · hard {pr.get('hard')}",
            f"- 难题 reasoning_tokens 中位数：{rs.get('median_hard')}"
            f"（reported={rs.get('reported')}, zero_share={rs.get('zero_share')}）",
            f"- seed：{iq.get('seed')} · level：{iq.get('level')}",
        ]
        ec = iq.get("effort_check")
        if ec:
            lines.append(f"- 思考强度对照（{ec.get('effort')} vs low）："
                         f"reasoning_tokens 中位数 {ec.get('high')} / {ec.get('low')}"
                         f"（ratio={ec.get('ratio')}，{ec.get('pairs')} 题）")
        if iq.get("baseline"):
            lines.append("- 已使用同 seed 的官方基线做对比。")
        if iq.get("flags"):
            lines.append("- flags：")
            for f in iq["flags"][:12]:
                if isinstance(f, dict):
                    tag = "**强** " if f.get("strong") else ("备注 " if f.get("note") else "")
                    lines.append(f"  - {tag}{f.get('message') or f.get('kind')}")
                else:
                    lines.append(f"  - {f}")
    else:
        lines.append(f"- {iq.get('line') or '已跳过'}")

    lines += ["", "## 四、原始文件", ""]
    for f in sorted(out_dir.iterdir()):
        if f.is_file() and f.name not in ("report.md", "summary.json", "meta.json"):
            lines.append(f"- `{f.name}`")

    lines += ["", "---", "",
              "**边界说明**：Dubias 是分布指纹的闭集排序，ccfingerprint 是能力/知识/思考强度探针；"
              "两者都是黑盒统计推断，不是密码学证明。单次异常请换时段复测；"
              "有官方 key 时用同请求、同 seed 的官方对照。若模型不在 Dubias 的参考库里，"
              "排序仍可能给出某个 top 候选 —— 别只凭一次结果定罪。", ""]

    path = out_dir / "report.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def ccfp_verify_offline(report: Path) -> dict | None:
    """用 ccfp verify 对已保存的报告做离线评分（不联网、不算 API 费）。"""
    try:
        r = subprocess.run([node_bin(), str(CCFP), "verify", str(report), "--json", "--lang", "zh"],
                           capture_output=True, text=True, timeout=120)
        out = (r.stdout or "").strip()
        i = out.find("{")
        return json.loads(out[i:]) if i >= 0 else None
    except Exception:                                              # noqa: BLE001
        return None


def reparse(a) -> int:
    """不重新请求 API，只用已保存的 JSON 重建 report.md / summary.json。"""
    d = Path(a.reparse)
    if not d.is_dir():
        sys.exit(f"目录不存在：{d}")
    meta = load_json(d / "meta.json") or {}
    head = (d / "report.md").read_text(encoding="utf-8", errors="ignore") \
        if (d / "report.md").exists() else ""

    def grab(lbl: str) -> str | None:
        m = re.search(rf"- {lbl}：`([^`]+)`", head)
        return m.group(1) if m else None

    class A:
        pass

    aa = A()
    aa.base_url = a.base_url or meta.get("base_url") or grab("目标") or "?"
    aa.model = a.model or meta.get("model") or grab("模型") or "?"
    aa.key = ""
    aa.key_masked = meta.get("key_masked") or grab("Key")
    aa.runs = meta.get("runs", "?")
    aa.quick = meta.get("quick", False)
    aa.official_key = meta.get("official_key")
    aa.official_model = meta.get("official_model")
    aa.iq = meta.get("iq", True)
    aa.iq_level = meta.get("iq_level") or ("quick" if aa.quick else "standard")
    aa.iq_rounds = meta.get("iq_rounds", 1)
    aa.iq_seed = meta.get("iq_seed")
    aa.reasoning_effort = meta.get("reasoning_effort")
    aa.effort_check = meta.get("effort_check", False)
    aa.audio = meta.get("audio", False)

    api = meta.get("api") or (re.search(r"- 协议：\*\*([a-z]+)\*\*", head).group(1)
                             if re.search(r"- 协议：\*\*([a-z]+)\*\*", head) else "anthropic")
    api_reason = "从已有产物重算"

    verdict_file = d / "ccfp-verdict.json"
    ccfp_v = load_json(verdict_file)
    if ccfp_v is None and (d / "ccfp-report.json").exists():
        ccfp_v = ccfp_verify_offline(d / "ccfp-report.json")
        if ccfp_v:
            verdict_file.write_text(json.dumps(ccfp_v, ensure_ascii=False, indent=2), encoding="utf-8")

    iq_v = load_json(d / "ccfp-iq-verdict.json")
    iq_report = load_json(d / "ccfp-iq-report.json") or {}
    iq_skipped = not (d / "ccfp-iq-verdict.json").exists() and not (d / "ccfp-iq-report.json").exists()

    pre = preflight(aa, api)
    du = summarize_dubias(load_json(d / "dubias.json"))
    c = summarize_ccfp(ccfp_v)
    iq = summarize_ccfp_iq(iq_v, iq_report, iq_skipped)
    report = build_report(aa, api, api_reason, c, du, iq, pre, d)
    (d / "summary.json").write_text(json.dumps(
        {"target": aa.base_url, "model": aa.model, "api": api,
         "model_support": pre, "dubias": du, "ccfp": c, "ccfp_iq": iq},
        ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已重算：{report}")
    print(f"  dubias {du.get('verdict')} · ccfp {c.get('score')} · ccfp iq {iq.get('score')}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(
        description="Veridict：中转站模型验判（Dubias 数字指纹 + ccfingerprint 能力/降智/思考强度）")
    p.add_argument("--base-url")
    p.add_argument("--model")
    p.add_argument("--key", default=os.environ.get("DETECT_KEY"))
    p.add_argument("--api", choices=["auto", "anthropic", "openai", "responses", "gemini"], default="auto",
                   help="接口协议；GPT-6.3 Astra 的官方路径是 responses")
    p.add_argument("--runs", type=int, default=3, help="ccfingerprint probe 重复轮数（查轮换路由）")
    p.add_argument("--quick", action="store_true",
                   help="快速模式：ccfp probe 减半，ccfp iq 用 quick 档")
    p.add_argument("--audio", action="store_true",
                   help="ccfp probe 加实验性音频探针（需要 --api responses）")
    p.add_argument("--official-key", default=None, help="官方 key，用于 ccfp 官方 vs 渠道基线对比")
    p.add_argument("--official-base-url", default=None)
    p.add_argument("--official-api", choices=["anthropic", "openai", "responses", "gemini"], default=None)
    p.add_argument("--official-model", default=None,
                   help="官方 endpoint 的模型 id（默认同 --model；中转站加了 -max 等后缀时用它）")
    p.add_argument("--iq", action=argparse.BooleanOptionalAction, default=True,
                   help="跑 ccfp iq 降智 / 思考强度检测（默认开；--no-iq 关）")
    p.add_argument("--iq-level", choices=["quick", "standard", "full"], default=None,
                   help="ccfp iq 题量；默认 standard（--quick 时 quick）")
    p.add_argument("--iq-rounds", type=int, default=1, help="ccfp iq 轮数，抓间歇性降智")
    p.add_argument("--iq-seed", type=int, default=None,
                   help="ccfp iq 出题 seed；有官方基线时用同一个 seed")
    p.add_argument("--iq-baseline", default=None, metavar="REPORT",
                   help="ccfp iq 的官方基线报告 JSON（与 --iq-seed 同题）")
    p.add_argument("--reasoning-effort", default=None,
                   help="思考强度（如 low/medium/high/xhigh/max）；发给 ccfp iq")
    p.add_argument("--effort-check", action="store_true",
                   help="用 low 复跑难题，检测中转是否忽略 reasoning effort（需 high/xhigh/max）")
    p.add_argument("--skip", default="", help="逗号分隔：dubias,ccfp,iq")
    p.add_argument("--reparse", default=None, metavar="DIR",
                   help="不联网，仅用该目录里已保存的 JSON 重建报告")
    p.add_argument("--list-models", action="store_true",
                   help="只查询该 key 可用的模型列表并退出（排查 model_not_found）")
    p.add_argument("--out", default=None,
                   help="报告输出目录（默认 reports/<时间戳>-<域名>，可用 RELAY_REPORTS_DIR 覆盖）")
    a = p.parse_args()

    if a.reparse:
        return reparse(a)

    if a.list_models:
        if not a.base_url or not a.key:
            sys.exit("--list-models 需要 --base-url 和 --key")
        ids = list_models(a.base_url, a.key)
        print(f"该 key 可见 {len(ids)} 个模型：")
        for i in ids:
            print(" ", i)
        return 0 if ids else 1

    if not a.base_url or not a.model:
        sys.exit("缺少 --base-url / --model")
    if not a.key:
        sys.exit("缺少 --key（或环境变量 DETECT_KEY）")

    if a.iq_level is None:
        a.iq_level = "quick" if a.quick else "standard"
    if a.effort_check and a.reasoning_effort not in ("high", "xhigh", "max"):
        sys.exit("--effort-check 需要 --reasoning-effort 为 high / xhigh / max")
    if not a.iq and (a.reasoning_effort or a.effort_check or a.iq_baseline):
        sys.exit("--reasoning-effort / --effort-check / --iq-baseline 需要 --iq（你可能传了 --no-iq）")
    iq_baseline: Path | None = None
    if a.iq_baseline:
        iq_baseline = Path(a.iq_baseline).expanduser().resolve()
        if not iq_baseline.is_file():
            sys.exit(f"--iq-baseline 文件不存在：{iq_baseline}")
        if a.iq_seed is None:
            bdata = load_json(iq_baseline) or {}
            if isinstance(bdata.get("seed"), int):
                a.iq_seed = bdata["seed"]
                print(f"▶ 用基线里的 seed={a.iq_seed} 出题")
    if a.iq and a.official_key and a.iq_seed is None and not a.iq_baseline:
        a.iq_seed = random.randint(1, 2147483647)

    SECRETS.append(a.key)
    if a.official_key:
        SECRETS.append(a.official_key)

    host = re.sub(r"^https?://", "", a.base_url).split("/")[0]
    host = re.sub(r"[^0-9A-Za-z.\-]", "_", host)   # 去掉冒号等，Finder 里不会显示成斜杠
    out_dir = Path(a.out) if a.out else REPORTS_HOME / f"{datetime.now():%Y%m%d-%H%M%S}-{host}"
    out_dir.mkdir(parents=True, exist_ok=True)

    (out_dir / "meta.json").write_text(json.dumps({
        "base_url": a.base_url, "model": a.model, "api": None,
        "key_masked": mask(a.key), "runs": a.runs, "quick": a.quick,
        "iq": a.iq, "iq_level": a.iq_level, "iq_rounds": a.iq_rounds, "iq_seed": a.iq_seed,
        "reasoning_effort": a.reasoning_effort, "effort_check": a.effort_check,
        "audio": a.audio, "official_key": bool(a.official_key),
        "official_api": a.official_api, "official_base_url": a.official_base_url,
        "official_model": a.official_model,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    api = a.api
    api_reason = "用户指定"
    if api == "auto":
        api, api_reason = probe_protocol(a.base_url, a.key, a.model)
    meta = load_json(out_dir / "meta.json") or {}
    meta["api"] = api
    (out_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"▶ 目标 {a.base_url} · 模型 {a.model} · 协议 {api}（{api_reason}）")
    print(f"▶ 输出目录 {out_dir}")

    if a.audio and api != "responses":
        sys.exit("--audio 需要 --api responses（当前协议 %s）：GPT-6.3 的音频探针走 Responses API" % api)

    pre = preflight(a, api)
    for name, info in pre.items():
        mark = "✅" if info.get("known") else "⚠️ "
        print(f"   {mark} {name:<12} {info.get('detail')}")

    skip = {s.strip() for s in a.skip.split(",") if s.strip()}
    run_iq = a.iq and "ccfp" not in skip and "iq" not in skip
    if a.iq and not run_iq:
        print("▶ ccfingerprint iq 已跳过（--skip）")
    elif not a.iq:
        print("▶ ccfingerprint iq 已跳过（--no-iq）")

    res: dict = {}
    if "dubias" not in skip:
        print("▶ Dubias 数字指纹 ...")
        res["dubias"] = run_dubias(a, api, out_dir)
    if "ccfp" not in skip:
        print("▶ ccfingerprint 能力/知识/身份 ...")
        res["ccfp"] = run_ccfp(a, api, out_dir)

    if run_iq and iq_baseline is None and a.official_key:
        print("▶ ccfp iq 官方基准（同 seed）...")
        off = run_ccfp_iq(a, api, out_dir, official=True)
        cand = out_dir / "ccfp-iq-official.json"
        if cand.exists():
            iq_baseline = cand
        else:
            print("   ⚠️ 官方 iq 基线没跑出来，本次不做 iq 对照")

    if run_iq:
        print("▶ ccfingerprint iq 降智 / 思考强度 ...")
        res["ccfp_iq"] = run_ccfp_iq(a, api, out_dir, baseline=iq_baseline)

    res.setdefault("dubias", {"data": None})
    res.setdefault("ccfp", {"verdict": None})
    res.setdefault("ccfp_iq", {"verdict": None, "report": None})

    du = summarize_dubias(res["dubias"].get("data"), "dubias" in skip)
    c = summarize_ccfp(res["ccfp"].get("verdict"), "ccfp" in skip)
    iq = summarize_ccfp_iq(res["ccfp_iq"].get("verdict"), res["ccfp_iq"].get("report"),
                           not run_iq)
    report = build_report(a, api, api_reason, c, du, iq, pre, out_dir)

    summary = {"target": a.base_url, "model": a.model, "api": api,
               "model_support": pre, "dubias": du, "ccfp": c, "ccfp_iq": iq}
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                          encoding="utf-8")

    found_not_found = False
    for logfile in sorted(out_dir.glob("*.log")):
        if "model_not_found" in logfile.read_text(encoding="utf-8", errors="ignore"):
            found_not_found = True
            break
    if found_not_found:
        print("\n⚠️  渠道报 model_not_found：模型名不对。用 --list-models 查实际 id 再重跑。")

    print("\n" + "=" * 62)
    for label, s, unit in (("dubias 指纹", summary["dubias"], ""),
                           ("ccfingerprint", summary["ccfp"], ""),
                           ("ccfingerprint iq", summary["ccfp_iq"], "/100")):
        if s.get("skipped"):
            print(f"  {label:<20} {'跳过':<8}")
        elif s.get("ok"):
            tail = s.get("label") or s.get("verdict") or ""
            print(f"  {label:<20} {str(s.get('score')) + unit:<8} {tail}")
        else:
            print(f"  {label:<20} {'失败':<8} {s.get('line') or ''}")
    print("=" * 62)
    print(f"报告：{report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
