#!/usr/bin/env python3
"""run_detect.py —— 中转站「是不是真·宣称模型」组合检测。

一次输入 base_url + key + model，顺序跑三套互补的检测：

  1. hlwy-ai-checker  → 随机数分布指纹（是不是同一个模型权重）
  2. ccfingerprint    → 能力/知识截止/接口元数据（有没有降智）
  3. veridrop         → 协议字段/签名/计费/长上下文（字段级真伪证据）

每家结果单独落盘，最后合成一份 report.md + summary.json。

用法：
  ./run_detect.py --base-url https://api.example.com --model claude-opus-4-7 --key sk-xxx
  ./run_detect.py ... --official-key sk-ant-xxx     # 额外拿官方端点做基线对比
"""

from __future__ import annotations

import argparse
import json
import os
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
RELAY_DETECTOR = ROOT / ".venv" / "bin" / "relay-detector"
HLWY = ROOT / "adapters" / "hlwy_fingerprint.py"
DUBIAS = ROOT / "adapters" / "dubias_probe.py"
CCFP = ROOT / "tools" / "ccfingerprint" / "bin" / "ccfp.js"
VERIDROP_DIR = ROOT / "tools" / "veridrop"
VERIDROP_BASELINES = VERIDROP_DIR / "data" / "baselines"
VERIDROP_SRC = VERIDROP_DIR / "src"
# ediable 安装的 .pth 在这台机器上时灵时不灵，显式给 PYTHONPATH 更可靠
VERIDROP_ENV = {"PYTHONPATH": str(VERIDROP_SRC)}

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
def probe_protocol(base_url: str, key: str, model: str, timeout: float = 30) -> tuple[str, str]:
    import httpx
    base = base_url.rstrip("/")
    try:
        with httpx.Client(timeout=timeout) as c:
            r = c.post(base + "/v1/messages",
                       headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                       json={"model": model, "max_tokens": 1,
                             "messages": [{"role": "user", "content": "hi"}]})
            if r.status_code == 200 and ("content" in r.text or "type" in r.text):
                return "anthropic", "探测 /v1/messages 成功"
            r2 = c.post(base + "/v1/chat/completions",
                        headers={"Authorization": f"Bearer {key}"},
                        json={"model": model, "max_tokens": 1,
                              "messages": [{"role": "user", "content": "hi"}]})
            if r2.status_code == 200 and "choices" in r2.text:
                return "openai", "探测 /v1/chat/completions 成功"
            return ("anthropic" if "claude" in model.lower() else "openai",
                    f"两种协议都未探通（{r.status_code}/{r2.status_code}），按模型名推断")
    except Exception as e:                                        # noqa: BLE001
        return ("anthropic" if "claude" in model.lower() else "openai",
                f"探测异常（{type(e).__name__}），按模型名推断")


# ------------------------------------------------------------------ 模型认知预检
def preflight(a, api: str) -> dict:
    """开跑前先确认：这三家到底认不认识你要测的模型。

    认不认识直接决定结论强度——比如 veridrop 的模型表只到 4-8，
    遇到 5.5 会静默跳过「思维签名」这一项（占 25% 权重），不提示的话
    用户会以为那 25 分是"通过了"。
    """
    out: dict = {}

    # hlwy：有没有同名官方基线
    try:
        sys.path.insert(0, str(ROOT / "adapters"))
        import hlwy_fingerprint as H
        b = H.pick_baseline(H.load_baselines(), a.model)
        out["hlwy"] = {
            "known": bool(b),
            "detail": (f"官方基线 {b['name']}（{b.get('iterations')} 样本，"
                       f"{str(b.get('timestamp'))[:10]}）" if b else "无同名基线，只能和别的模型比"),
        }
    except Exception as e:                                          # noqa: BLE001
        out["hlwy"] = {"known": False, "detail": f"预检失败：{e}"}

    # ccfingerprint：身份表里有没有
    try:
        p1 = subprocess.run([node_bin(), str(CCFP), "models", a.model],
                            capture_output=True, text=True, timeout=60)
        first = (p1.stdout or "").strip().splitlines()[0][:60] if p1.stdout.strip() else ""
        out["ccfp"] = {"known": "身份表里没有" not in p1.stdout, "detail": first}
    except Exception as e:                                          # noqa: BLE001
        out["ccfp"] = {"known": False, "detail": f"预检失败：{e}"}

    # veridrop：Anthropic 模型表
    if api == "anthropic":
        try:
            code = ("import json,sys;"
                    "from relay_detector.protocols.anthropic.config import lookup_model;"
                    "print(json.dumps({'known': bool(lookup_model(sys.argv[1]))}))")
            p2 = subprocess.run([str(VENV_PY), "-c", code, a.model],
                                capture_output=True, text=True, timeout=60,
                                env={**os.environ, **VERIDROP_ENV})
            known = json.loads(p2.stdout.strip().splitlines()[-1])["known"]
            out["veridrop"] = {
                "known": known,
                "detail": ("已收录" if known else
                           "模型表未收录 → 「思维签名」等按模型派发参数的项目会跳过，"
                           "且没有同名基线可比"),
            }
        except Exception as e:                                      # noqa: BLE001
            out["veridrop"] = {"known": False, "detail": f"预检失败：{e}"}
    else:
        out["veridrop"] = {"known": True, "detail": "非 Anthropic 协议，按用户提供模型名直接跑"}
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


# ------------------------------------------------------------------ 三个步骤
def run_hlwy(a, api, out_dir) -> dict:
    out = out_dir / "hlwy.json"
    cmd = [str(VENV_PY), str(HLWY),
           "--base-url", a.base_url, "--model", a.model, "--api", api,
           "--rounds", str(a.rounds), "--anti-target",
           "--out", str(out)]
    r = step("hlwy", cmd, env_extra={"HLWY_KEY": a.key}, out_dir=out_dir)
    data = load_json(out) or {}
    return {"step": r, "data": data}


def run_dubias(a, api, out_dir) -> dict:
    out = out_dir / "dubias.json"
    cmd = [str(VENV_PY), str(DUBIAS),
           "--base-url", a.base_url, "--model", a.model, "--api", api,
           "--api-key-env", "DUBIAS_KEY", "--count", "3", "--out", str(out)]
    r = step("dubias", cmd, env_extra={"DUBIAS_KEY": a.key}, out_dir=out_dir)
    return {"step": r, "data": load_json(out) or {}}


def run_ccfp(a, api, out_dir) -> dict:
    node = node_bin()
    env = {"CCFP_API_KEY": a.key}
    baseline = None

    if a.official_key:
        off_api = a.official_api or ("anthropic" if api == "anthropic" else "openai")
        off_base = a.official_base_url or (
            "https://api.anthropic.com" if off_api == "anthropic" else "https://api.openai.com/v1")
        base_rep = out_dir / "ccfp-official-baseline.json"
        r0 = step("ccfp-official", [
            node, str(CCFP), "probe",
            "--api", off_api, "--base-url", off_base, "--model", a.model,
            "--api-key-env", "CCFP_OFFICIAL_KEY",
            "--report", str(base_rep),
            "--output", str(out_dir / "ccfp-official-verdict.md"),
        ], env_extra={"CCFP_OFFICIAL_KEY": a.official_key}, out_dir=out_dir)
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
    r = step("ccfp", cmd, env_extra=env, out_dir=out_dir)

    verdict = None
    for line in (r["stdout"] or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                verdict = json.loads(r["stdout"][r["stdout"].index(line):])
                break
            except Exception:                                      # noqa: BLE001
                continue
    if verdict:
        (out_dir / "ccfp-verdict.json").write_text(
            json.dumps(verdict, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"step": r, "verdict": verdict, "report_file": report}


def run_veridrop(a, api, out_dir) -> dict:
    rep = out_dir / "veridrop.json"
    key_env = "ANTHROPIC_API_KEY" if api == "anthropic" else "OPENAI_API_KEY"
    cmd = [str(RELAY_DETECTOR), "detect",
           "--base-url", a.base_url, "--model", a.model,
           "--protocol", api, "--mode", "full" if not a.quick else "standard",
           "--output", str(rep)]
    if a.long_context:
        cmd.append("--long-context")
    r = step("veridrop", cmd, cwd=VERIDROP_DIR,
             env_extra={**VERIDROP_ENV, key_env: a.key}, out_dir=out_dir)
    data = load_json(rep) or {}

    cmp_data = None
    cmp_note = None
    if data:
        cmp_out = out_dir / "veridrop-compare.json"
        cmd2 = [str(RELAY_DETECTOR), "compare", str(rep)]
        if a.veridrop_baseline:
            cmd2 += ["--baseline", str(Path(a.veridrop_baseline).resolve())]
        else:
            cmd2 += ["--baseline-dir", str(VERIDROP_BASELINES)]
        r2 = step("veridrop-compare", cmd2 + ["-o", str(cmp_out)],
                  cwd=VERIDROP_DIR, env_extra=VERIDROP_ENV, out_dir=out_dir)
        cmp_data = load_json(cmp_out)
        if cmp_data is None:
            avail = sorted(x.stem.replace("_full", "") for x in VERIDROP_BASELINES.glob("*_full.json"))
            cmp_note = (f"没有 `{a.model}` 的同名官方基线，字段级对比跳过。"
                        f"自带基线：{', '.join(avail)}；"
                        f"自采：tools/veridrop/bench.sh，或用 --veridrop-baseline 指定")
    return {"step": r, "data": data, "compare": cmp_data, "cmp_note": cmp_note}


# ------------------------------------------------------------------ 汇总
def _degenerate_map() -> dict:
    try:
        sys.path.insert(0, str(ROOT / "adapters"))
        import hlwy_fingerprint as H
        return {b.get("name"): bool(b.get("_degenerate")) for b in H.load_baselines()}
    except Exception:                                              # noqa: BLE001
        return {}


def summarize_hlwy(d: dict | None, skipped: bool = False) -> dict:
    if skipped:
        return {"ok": False, "skipped": True, "line": "已跳过"}
    if not d or not d.get("ok"):
        return {"ok": False, "line": (d or {}).get("error") or "无结果"}

    deg = _degenerate_map()
    bad = [m["baseline"] for m in (d.get("matches") or []) if deg.get(m["baseline"])]
    replaced = d.get("replaced_by")
    verdict = (d.get("verdict") or {}).get("text")
    pct = d.get("verdict_pct")

    # 防御：任何来源的数据若把退化基线当作替换判据，这里统一纠正
    if replaced and deg.get(replaced):
        replaced = None
        verdict = ("模型一致" if (pct or 0) >= 96
                   else "模型有少许降智" if (pct or 0) >= 92
                   else "模型严重降智或者被偷换为其他模型")

    ci = d.get("ci")
    if not ci and (d.get("samples") and len(d["samples"]) >= 30 and d.get("claimed_baseline")):
        try:
            sys.path.insert(0, str(ROOT / "adapters"))
            import hlwy_fingerprint as H
            base = next((b for b in H.load_baselines()
                         if b.get("name") == d["claimed_baseline"]), None)
            if base:
                ci = H.bootstrap_ci(d["samples"], base)
        except Exception:                                          # noqa: BLE001
            ci = None

    return {
        "ok": True,
        "score": pct,
        "verdict": verdict,
        "level": (d.get("verdict") or {}).get("level"),
        "claimed_baseline": d.get("claimed_baseline"),
        "top": (d.get("matches") or [{}])[0].get("baseline"),
        "samples": d.get("samples_valid"),
        "replaced_by": replaced,
        "degenerate": bad,
        "ci": ci,
        "note": d.get("noise_warning"),
    }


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
    mine = next((i for i, r in enumerate(ranking)
                 if norm(r.get("model")) == norm(d.get("model"))), None)
    prob = float(top.get("probability") or 0)
    return {
        "ok": True,
        "score": round(prob * 100, 1),
        "verdict": f"最像 {top.get('model')}（{round(prob * 100, 1)}%）",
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
        "flags": v.get("flags") or [],
    }


def summarize_veridrop(d: dict | None, cmp_d: dict | None, skipped: bool = False,
                       note: str | None = None) -> dict:
    if skipped:
        return {"ok": False, "skipped": True, "line": "已跳过"}
    if not d:
        return {"ok": False, "line": "未产出报告（见 veridrop.log）", "note": note}
    total = round(float(d.get("total_score") or 0), 1)
    verdict = d.get("verdict")
    bad = [r for r in (d.get("results") or [])
           if isinstance(r, dict) and r.get("status") in ("fail", "error", "warn")]
    out = {
        "ok": True,
        "note": note,
        "score": total,
        "verdict": verdict,
        "tier": d.get("tier_title") or d.get("tier"),
        "failed": [{"name": r.get("display_name") or r.get("name"),
                    "score": r.get("score"), "status": r.get("status")} for r in bad],
        "skipped_detectors": [r.get("display_name") or r.get("name")
                    for r in (d.get("results") or [])
                    if isinstance(r, dict) and r.get("status") == "skip"],
        "summary": d.get("summary"),
    }
    if cmp_d:
        out["baseline_total"] = (cmp_d.get("baseline_meta") or {}).get("total_score")
        out["relay_total"] = (cmp_d.get("relay_meta") or {}).get("total_score")
        out["severity"] = cmp_d.get("overall_severity")
        out["compare_summary"] = cmp_d.get("summary")
        out["baseline_total"] = round(float(out["baseline_total"]), 1)
        out["relay_total"] = round(float(out["relay_total"]), 1)
    return out


def cross_check(h: dict, c: dict, v: dict, du: dict | None = None) -> list[str]:
    du = du or {}
    notes: list[str] = []

    for item, label in ((h, "hlwy"), (c, "ccfingerprint"), (v, "veridrop"), (du, "dubias")):
        if item.get("skipped"):
            notes.append(f"{label} 已按参数跳过。")
        elif not item.get("ok") and not item.get("line"):
            notes.append(f"{label} 没跑出结果 —— 这一维缺失。")

    # 1) 身份：以 Dubias 的闭集排序为主
    identity = None
    if du.get("ok"):
        rank, conf = du.get("claimed_rank"), du.get("score") or 0
        if rank == 1 and conf >= 90:
            identity = f"权重吻合 `{du.get('top')}`（闭集概率 {conf}%，第 1 名）"
        elif rank == 1:
            identity = f"最像 `{du.get('top')}` 但置信度只有 {conf}%，证据偏弱"
        else:
            identity = f"排序否认声称模型：最像 `{du.get('top')}`，声称模型排第 {rank}"

    # 2) 行为：hlwy 的分布匹配度
    beh = None
    if h.get("ok"):
        pct = h.get("score") or 0
        if pct >= 96:
            beh = f"分布与官方基线一致（{pct}%）"
        elif pct >= 92:
            beh = f"分布轻度偏移（{pct}%，低于 96% 阈值）"
        else:
            beh = f"分布明显偏离（{pct}%）"

    # 3) 能力：ccfp
    cap = None
    if c.get("ok"):
        cap = f"能力通过率 {c.get('cap')}%，可信度 {c.get('score')}"

    if identity and "吻合" in identity and beh and "轻度偏移" in beh:
        notes.append(f"身份成立而行为偏移：{identity}，{beh} —— 更像【真权重 + 注入/降智】，不是被换成别的模型。")
    elif identity and "吻合" in identity and beh and "一致" in beh:
        notes.append(f"身份与行为都正常：{identity}；{beh}。")
    elif identity and "否认" in identity:
        notes.append(f"⚠️ 【疑似换模型】{identity}。")
    elif beh and "明显偏离" in beh and identity and "吻合" in identity:
        notes.append(f"⚠️ 权重像 {du.get('top')} 但分布明显偏离 —— 可能灰度掺水或注入较重。")

    if cap:
        notes.append(cap + "。")
    if v.get("ok") and v.get("failed"):
        names = "、".join(f"{f['name']}({f.get('score')})" for f in v["failed"][:4])
        notes.append(f"veridrop 未达标项：{names}。")
    if v.get("skipped_detectors"):
        notes.append(f"veridrop 跳过（不计分）：{'、'.join(v['skipped_detectors'])}。")
    return notes


def build_report(a, api, api_reason, res, h, c, v, du, pre, out_dir) -> Path:
    notes = cross_check(h, c, v, du)
    for name, info in (pre or {}).items():
        if not info.get("known"):
            notes.append(f"⚠️ {name} 不认识 `{a.model}`：{info.get('detail')}")

    def cell(x, k, suffix=""):
        val = x.get(k)
        return f"{val}{suffix}" if val not in (None, "") else "—"

    lines = [
        "# 中转站检测报告",
        "",
        f"- 目标：`{a.base_url}`",
        f"- 模型：`{a.model}`",
        f"- 协议：**{api}**（{api_reason}）",
        f"- 时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"- Key：`{getattr(a, 'key_masked', None) or mask(a.key)}`",
        f"- 参数：rounds={a.rounds} runs={a.runs} "
        f"{'quick ' if a.quick else ''}{'long-context ' if a.long_context else ''}"
        f"{'official-baseline ' if a.official_key else ''}",
        "",
        "## 〇、模型支持预检",
        "",
        "| 工具 | 认识这个模型？ | 说明 |",
        "|---|---|---|",
    ]
    for name, info in (pre or {}).items():
        lines.append(f"| {name} | {'✅' if info.get('known') else '⚠️ 否'} | {info.get('detail') or ''} |")
    lines.append("| dubias | ℹ️ | 参考库运行时加载（修订版本见结果行），闭集排序会给出最像的候选 |")
    lines += [
        "",
        "## 一、四家结果",
        "",
        "| 工具 | 关键分数 | 判定 | 覆盖的维度 |",
        "|---|---|---|---|",
        f"| hlwy 随机数指纹 | {cell(h,'score','%')} | {cell(h,'verdict') if h.get('ok') else (h.get('line') or '—')} | 是否同一模型权重 |",
        f"| Dubias 数字指纹 | {cell(du,'score')} | {cell(du,'verdict') if du.get('ok') else (du.get('line') or '—')} | 闭集排序：到底是哪个模型 |",
        f"| ccfingerprint | {cell(c,'score')} | {cell(c,'verdict')} | 能力/知识截止/接口元数据 |",
        f"| veridrop | {cell(v,'score','/100')} | {cell(v,'verdict')} | 协议字段/签名/计费/上下文 |",
        "",
        "## 二、判读",
        "",
    ]
    lines += [f"- {n}" for n in notes] or ["- 三个维度都正常返回，未见明显异常信号。"]

    lines += ["", "## 三、明细", "", "### 1. hlwy 随机数分布指纹", ""]
    if h.get("ok"):
        d = res["hlwy"]["data"]
        lines += [
            f"- 有效样本：{h['samples']}，比对基线：`{h.get('claimed_baseline')}`",
            f"- 综合匹配度 **{h['score']}%** → **{h['verdict']}**",
        ]
        ci = h.get("ci")
        if ci:
            lines.append(f"- 重采样（{ci['iters']} 次）：中位 **{ci['median']}%**，"
                         f"95% 区间 **[{ci['low']}, {ci['high']}]**；"
                         f"P(≥96%判一致)={ci['p_ge_96']}%，P(<92%判严重)={ci['p_lt_92']}%")
            if ci["p_ge_96"] < 70:
                lines.append("- ⚠️ 结论正好压在 96% 阈值附近，**单次不要下死结论**，看区间和多次中位数")
        if h.get("note"):
            lines.append(f"- ⚠️ {h['note']}")
        lines += ["", "| 基线 | 余弦 | JS散度 | 模式一致 | 综合匹配度 |", "|---|---|---|---|---|"]
        deg_map = _degenerate_map()
        for m in (d.get("matches") or [])[:6]:
            mark = " ⚠️退化" if deg_map.get(m["baseline"]) else ""
            lines.append(f"| {m['baseline']}{mark} | {m['cosine']} | {m['js']} | "
                         f"{'✅' if m['modeMatch'] else '❌'} | {m['pct']}% |")
        if deg_map and any(deg_map.get(m["baseline"]) for m in (d.get("matches") or [])[:6]):
            lines.append("\n- ⚠️ `退化` 指该官方基线只有 1–3 个取值（单一数值占比 ≥95%），"
                         "任何偏爱某个数字的渠道都会「像」它，不能作为替换证据。")
        if h.get("replaced_by"):
            lines.append(f"\n- 🚨 另一基线高出 ≥0.5 个百分点：**{h['replaced_by']}**")
        if h.get("degenerate"):
            lines.append(f"- 已排除的退化基线：{', '.join(h['degenerate'])}（不作为替换判据）")
    else:
        lines.append(f"- 失败：{h.get('line')}")

    lines += ["", "### 2. ccfingerprint", ""]
    if c.get("ok"):
        lines += [
            f"- 可信度 **{c['score']}** → **{c['verdict']}**（level={c.get('level')}）",
            f"- 声称：`{c.get('claimed')}`；实际返回：`{c.get('returned')}`",
            f"- 能力通过率：{c.get('cap')}%（{c.get('cap_label')}）；推断知识截止：{c.get('cutoff')}"
            f"（{c.get('cutoff_next')} 起未知）",
        ]
        if c.get("flags"):
            lines.append(f"- flags：{', '.join(map(str, c['flags'][:8]))}")
    else:
        lines.append(f"- 失败：{c.get('line')}")

    lines += ["", "### 3. Dubias 数字指纹（闭集排序）", ""]
    if du.get("ok"):
        lines += [f"- 声称模型排名 **第 {du.get('claimed_rank')}**，最像 `{du.get('top')}`，"
                  f"置信度 {du.get('score')}",
                  f"- 参考库修订：{du.get('built_at')}"]
        lines += ["", "| 候选 | 置信度 |", "|---|---|"]
        for c_ in du.get("candidates", [])[:5]:
            lines.append(f"| {c_.get('identity')} | {c_.get('confidence')} |")
    else:
        lines.append(f"- 未给出排序：{du.get('line')}")
        if du.get("note"):
            lines.append(f"  - {du['note']}")

    lines += ["", "### 4. veridrop", ""]
    if v.get("ok"):
        lines += [
            f"- 总分 **{v['score']}/100** → **{v['verdict']}**（{v.get('tier') or ''}）",
        ]
        if v.get("baseline_total") is not None:
            lines.append(f"- 官方基线 {v['baseline_total']} vs 渠道 {v['relay_total']}，"
                         f"最高严重度：`{v.get('severity')}`")
        if v.get("failed"):
            lines.append("- 未达标项：")
            lines += [f"  - {f['name']}：{f['score']}（{f.get('status')}）" for f in v["failed"]]
        if v.get("skipped_detectors"):
            lines.append("- 跳过（不计分，既不是通过也不是失败）："
                         + "、".join(v["skipped_detectors"]))
        if v.get("compare_summary"):
            lines.append(f"- 对比摘要：{v['compare_summary']}")
        if v.get("note"):
            lines.append(f"- ℹ️ {v['note']}")
    else:
        lines.append(f"- 失败：{v.get('line')}")

    lines += ["", "## 四、原始文件", ""]
    for name in ("hlwy.json", "dubias.json", "ccfp-report.json", "ccfp-verdict.json", "ccfp-verdict.md",
                 "veridrop.json", "veridrop-compare.json",
                 "hlwy.log", "ccfp.log", "veridrop.log", "veridrop-compare.log"):
        if (out_dir / name).exists():
            lines.append(f"- `{name}`")

    lines += ["", "---", "",
              "**边界说明**：四路都是黑盒统计推断，不是密码学证明。"
              "hlwy 的判定依赖官方基线、ccfp 依赖内置知识表、veridrop 的签名项只证明"
              "「请求到了 Anthropic」而非具体档位。单次异常请换时段复测。", ""]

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
    aa.rounds = meta.get("rounds", "?")
    aa.runs = meta.get("runs", "?")
    aa.quick = meta.get("quick", False)
    aa.long_context = meta.get("long_context", False)
    aa.official_key = meta.get("official_key")

    api = meta.get("api") or (re.search(r"- 协议：\*\*([a-z]+)\*\*", head).group(1)
                             if re.search(r"- 协议：\*\*([a-z]+)\*\*", head) else "anthropic")
    api_reason = "从已有产物重算"

    verdict_file = d / "ccfp-verdict.json"
    ccfp_v = load_json(verdict_file)
    if ccfp_v is None and (d / "ccfp-report.json").exists():
        ccfp_v = ccfp_verify_offline(d / "ccfp-report.json")
        if ccfp_v:
            verdict_file.write_text(json.dumps(ccfp_v, ensure_ascii=False, indent=2), encoding="utf-8")

    res = {
        "hlwy": {"data": load_json(d / "hlwy.json")},
        "dubias": {"data": load_json(d / "dubias.json")},
        "ccfp": {"verdict": ccfp_v},
        "veridrop": {"data": load_json(d / "veridrop.json"),
                     "compare": load_json(d / "veridrop-compare.json"),
                     "cmp_note": None},
        "_skip": set(),
    }
    pre = preflight(aa, api)
    h = summarize_hlwy(res["hlwy"].get("data"))
    du = summarize_dubias(res["dubias"].get("data"))
    c = summarize_ccfp(ccfp_v)
    v = summarize_veridrop(res["veridrop"].get("data"), res["veridrop"].get("compare"))
    report = build_report(aa, api, api_reason, res, h, c, v, du, pre, d)
    (d / "summary.json").write_text(json.dumps(
        {"target": aa.base_url, "model": aa.model, "api": api,
         "model_support": pre, "hlwy": h, "dubias": du, "ccfp": c, "veridrop": v},
        ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已重算：{report}")
    print(f"  hlwy {h.get('score')}% · dubias {du.get('verdict')} · "
          f"ccfp {c.get('score')} · veridrop {v.get('score')}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(
        description="Veridict：四路交叉的中转站模型验判（Dubias + hlwy + ccfingerprint + veridrop）")
    p.add_argument("--base-url")
    p.add_argument("--model")
    p.add_argument("--key", default=os.environ.get("DETECT_KEY"))
    p.add_argument("--api", choices=["auto", "anthropic", "openai"], default="auto")
    p.add_argument("--rounds", type=int, default=300,
                   help="hlwy 采样数。默认 300；低于 150 结论不稳")
    p.add_argument("--runs", type=int, default=3, help="ccfp 重复轮数（查轮换路由）")
    p.add_argument("--quick", action="store_true", help="快速模式：ccfp 减半、veridrop standard")
    p.add_argument("--long-context", action="store_true", help="veridrop 追加长上下文探测（贵）")
    p.add_argument("--veridrop-baseline", default=None,
                   help="veridrop 比对用的官方基线 JSON（默认在 data/baselines 里按模型名找）")
    p.add_argument("--official-key", default=None, help="官方 key，用于 ccfp 基线对比")
    p.add_argument("--official-base-url", default=None)
    p.add_argument("--official-api", choices=["anthropic", "openai"], default=None)
    p.add_argument("--skip", default="", help="逗号分隔：hlwy,dubias,ccfp,veridrop")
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
    if a.quick and a.rounds == 300:
        a.rounds = 120
    if not a.key:
        sys.exit("缺少 --key（或环境变量 DETECT_KEY）")
    SECRETS.append(a.key)
    if a.official_key:
        SECRETS.append(a.official_key)

    host = re.sub(r"^https?://", "", a.base_url).split("/")[0]
    host = re.sub(r"[^0-9A-Za-z.\-]", "_", host)   # 去掉冒号等，Finder 里不会显示成斜杠
    out_dir = Path(a.out) if a.out else REPORTS_HOME / f"{datetime.now():%Y%m%d-%H%M%S}-{host}"
    out_dir.mkdir(parents=True, exist_ok=True)

    (out_dir / "meta.json").write_text(json.dumps({
        "base_url": a.base_url, "model": a.model, "api": None,
        "key_masked": mask(a.key), "rounds": a.rounds, "runs": a.runs,
        "quick": a.quick, "long_context": a.long_context,
        "official_key": bool(a.official_key),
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

    pre = preflight(a, api)
    for name, info in pre.items():
        mark = "✅" if info.get("known") else "⚠️ "
        print(f"   {mark} {name:<12} {info.get('detail')}")

    skip = {s.strip() for s in a.skip.split(",") if s.strip()}
    res: dict = {}

    if "hlwy" not in skip:
        print("▶ [1/4] hlwy 随机数指纹 ...")
        res["hlwy"] = run_hlwy(a, api, out_dir)
    if "dubias" not in skip:
        print("▶ [2/4] Dubias 数字指纹 ...")
        res["dubias"] = run_dubias(a, api, out_dir)
    if "ccfp" not in skip:
        print("▶ [3/4] ccfingerprint ...")
        res["ccfp"] = run_ccfp(a, api, out_dir)
    if "veridrop" not in skip:
        print("▶ [4/4] veridrop ...")
        res["veridrop"] = run_veridrop(a, api, out_dir)

    res["_skip"] = skip
    res.setdefault("hlwy", {"data": None})
    res.setdefault("dubias", {"data": None})
    res.setdefault("ccfp", {"verdict": None})
    res.setdefault("veridrop", {"data": None, "compare": None})

    h = summarize_hlwy(res["hlwy"].get("data"), "hlwy" in skip)
    c = summarize_ccfp(res["ccfp"].get("verdict"), "ccfp" in skip)
    v = summarize_veridrop(res["veridrop"].get("data"), res["veridrop"].get("compare"),
                           "veridrop" in skip, res["veridrop"].get("cmp_note"))
    du = summarize_dubias(res["dubias"].get("data"), "dubias" in skip)
    report = build_report(a, api, api_reason, res, h, c, v, du, pre, out_dir)

    summary = {"target": a.base_url, "model": a.model, "api": api,
               "model_support": pre, "hlwy": h, "dubias": du, "ccfp": c, "veridrop": v}
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                          encoding="utf-8")

    hlwy_log = (out_dir / "hlwy.log")
    if hlwy_log.exists() and "model_not_found" in hlwy_log.read_text(encoding="utf-8", errors="ignore"):
        print("\n⚠️  渠道报 model_not_found：模型名不对。用 --list-models 查实际 id 再重跑。")

    print("\n" + "=" * 62)
    for label, s, unit in (("hlwy 指纹", summary["hlwy"], "%"),
                           ("dubias 指纹", summary["dubias"], ""),
                           ("ccfingerprint", summary["ccfp"], ""),
                           ("veridrop", summary["veridrop"], "/100")):
        if s.get("skipped"):
            print(f"  {label:<16} {'跳过':<8}")
        elif s.get("ok"):
            print(f"  {label:<16} {str(s.get('score')) + unit:<8} {s.get('verdict') or ''}")
        else:
            print(f"  {label:<16} {'失败':<8} {s.get('line') or ''}")
    print("=" * 62)
    print(f"报告：{report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
