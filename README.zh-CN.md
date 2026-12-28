[English](./README.md) | 简体中文

# Veridict · 两路交叉的中转站模型验判

> 数字指纹 + 能力/知识/思考强度，回答一个可复核的问题：**它给的是不是它宣称的那个模型，思考强度有没有被削。**

```bash
./veridict --base-url https://your-relay.example.com --model gpt-6.3-astra --key sk-xxx
```

---

## 两路证据

| 引擎 | 回答 | 方法 |
|---|---|---|
| **Dubias**（lm-detector） | **到底是哪个型号**（Astra / Sol / Luna…） | 让模型写 ~300 个 1–355 的整数，和 83 个参考身份的分布做闭集排序，输出置信度 |
| **ccfingerprint** | 有没有降智、思考强度有没有被削 | 分级推理题 + 知识/身份探针 + reasoning_tokens + reasoning effort 对照，离线确定性评分 |

两个引擎都在本地跑，API key 只发给你填的那个 endpoint。

---

## 快速开始

```bash
git clone https://github.com/AleHeinesen/veridict && cd veridict
./setup.sh            # venv、httpx/lmfpd、Node 依赖（只需一次）

# 1) 先确认渠道上这个模型叫什么（多半带自定义后缀）
./veridict --list-models --base-url https://your-relay.example.com --key sk-xxx

# 2) 正式检测（默认：Dubias + ccfingerprint probe + ccfingerprint iq）
./veridict --base-url https://your-relay.example.com \
           --model gpt-6.3-astra --key sk-xxx
```

GPT-6.3 Astra 要走 Responses API、并验思考强度时可以这样：

```bash
./veridict --base-url https://your-relay.example.com/v1 \
           --model gpt-6.3-astra --key sk-xxx \
           --api responses --reasoning-effort high --effort-check --audio
```

`--audio` 是 ccfingerprint 的实验性音频探针，只能和 `--api responses` 一起用（GPT-6.3 的音频输入是它和 GPT-6.2 的一个区分点）。

Gemini 4 Neon 走 Gemini 原生协议（`--api gemini`），官方支持的 thinking level 是 LOW / MEDIUM / HIGH（默认）/ XHIGH：

```bash
./veridict --base-url https://your-relay.example.com --model gemini-4-neon --key sk-xxx \
           --api gemini --reasoning-effort high --effort-check
```

---

## 怎么读结果

报告 `reports/<时间戳>-<域名>/report.md` 分四段：

**〇、模型支持预检** —— ccfingerprint 认不认识你给的模型名；Dubias 的参考库在运行时加载。

**一、结果** —— Dubias、ccfingerprint probe、ccfingerprint iq 各一行。

**二、判读** —— 交叉结论。重点看：

- Dubias 的 `claimed_rank` 是不是第 1，`score` 的置信度有多高；
- ccfingerprint iq 的 `verdict`（trustworthy / questionable / untrustworthy）和强 flag；
- 有没有 `effort-ignored`：选定的 effort 和 low 的 reasoning_tokens 几乎一样。

**三、明细** —— Dubias 候选排名；ccfingerprint 的能力通过率 / 知识截止 / flags；ccfingerprint iq 的正确率、reasoning_tokens、`effort_check` 对照。
**四、原始文件** —— JSON、Markdown 和每一步的完整日志。

---

## 参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `--base-url` | 必填 | 渠道地址，带不带 `/v1` 都行 |
| `--model` | 必填 | 渠道上的实际模型名 |
| `--key` | 环境变量 `DETECT_KEY` | 建议用低额度测试 key |
| `--api` | `auto` | `auto` / `anthropic` / `openai` / `responses` / `gemini`；auto 依次探 Messages、Chat Completions、Responses、Gemini generateContent |
| `--runs` | 3 | ccfingerprint probe 重复轮数（查轮换路由） |
| `--quick` | off | 快速模式：probe 减半，ccfp iq 用 quick 档 |
| `--audio` | off | ccfp probe 的实验性音频探针（需要 `--api responses`） |
| `--official-key` | — | 官方 key：自动跑同题官方 probe 基线，并给 iq 跑同 seed 的官方基线 |
| `--official-base-url` / `--official-api` | 同被检端点 | 官方端点地址 / 协议，一般不用填 |
| `--official-model` | 同 `--model` | 官方 endpoint 的模型 id；中转站给模型加了后缀时用它（例如 `gemini-4-neon-max` → `gemini-4-neon`） |
| `--iq` / `--no-iq` | 开 | 是否跑 ccfingerprint iq 降智 / 思考强度检测 |
| `--iq-level` | standard | iq 题量：`quick`（12 题）/ `standard`（23）/ `full`（46） |
| `--iq-rounds` | 1 | iq 重复轮数，抓间歇性降智 |
| `--iq-seed` | 随机 | iq 出题 seed；有官方基线时两边用同一个 |
| `--iq-baseline REPORT` | — | 现成的 ccfp iq 官方报告 JSON（同 seed） |
| `--reasoning-effort LEVEL` | 接口默认 | 发给 ccfp iq 的思考强度，如 low / medium / high / xhigh / max |
| `--effort-check` | off | 用 low 复跑难题，检测中转是否忽略 reasoning effort（需 high/xhigh/max） |
| `--skip` | — | 逗号分隔：`dubias,ccfp,iq` 任选 |
| `--reparse DIR` | — | 不联网，用已保存的 JSON 重建报告 |
| `--list-models` | — | 只列该 key 可见的模型 |
| `--out DIR` | `reports/` | 报告目录（也可用 `RELAY_REPORTS_DIR`） |

### 环境变量

| 变量 | 说明 |
|---|---|
| `DETECT_KEY` | 代替 `--key`，避免 key 进 shell 历史 |
| `RELAY_REPORTS_DIR` | 报告根目录（默认 `./reports`） |
| `NODE_BIN` | node 不在 PATH 时显式指定，例如 `NODE_BIN=$(which node)` |

也可以写在仓库根目录的 `.env` 里（已 gitignore），脚本启动时会自动读取。

---

## 思考强度怎么验

`ccfp iq` 读接口返回的 `usage.completion_tokens_details.reasoning_tokens`（Responses 协议对应其 reasoning token 字段），并比较不同 reasoning effort 下的推理 token 量。

- 先加 `--reasoning-effort high`（或 xhigh / max），看 reasoning_tokens 是否正常；
- 再加 `--effort-check`：同一批难题用 `low` 复跑，若两档的 reasoning_tokens 中位数几乎相同（ratio < 1.2，至少 4 题），ccfingerprint 会报 **effort-ignored**（接口可能忽略了 reasoning effort）；
- 最可靠的是加 `--official-key` 或 `--iq-baseline`，用同 seed 的官方接口当基准：官方两档差 ≥2 倍时，这个 flag 才是强信号。

如果不加 `--reasoning-effort`，iq 只用接口默认值做绝对判断（前沿模型可判，mini/nano/flash 这类轻量模型只记录）。

---

## 已知边界

- **都是黑盒统计推断，不是密码学证明。** 任何工具给出的都是「证据强弱」，不是「真假判决」。
- **Dubias 是闭集排序**：它只在 83 个参考身份里排名，实际模型不在库里时仍可能给出某个 top 候选 —— 别只凭一次结果定罪；多轮复测、换时段再看。
- **ccfingerprint iq 有抽样误差**：题量越大越稳；间歇性降智用 `--iq-rounds` 或隔几天复测。
- **官方基线缺不得。** 没有官方对照时，`effort-ignored` 只是软疑点；返回的 reasoning_tokens 被中转剔掉也会让推理强度无法核实。
- **模型不在 ccfingerprint 身份表里时**，预检会标 ⚠️，那一维的结论会弱化。

---

## 目录

```
veridict/
├── veridict                   # 一键入口（首次自动 setup）
├── setup.sh                   # 初始化依赖
├── run_detect.py              # 编排脚本
├── adapters/
│   └── dubias_probe.py        # Dubias / lmfpd 的适配层
├── tools/
│   └── ccfingerprint/         # 上游项目，按 MIT 许可分发，见 NOTICE
└── reports/                   # 检测输出（gitignore）
```

## 许可与上游

本仓库代码 MIT。`tools/ccfingerprint` 按 MIT 许可分发；Dubias 通过 `lmfpd` 包使用（MIT），详见 [NOTICE](./NOTICE)。
