[English](./README.md) | 简体中文

# Veridict · 四路交叉的中转站模型验判

> 指纹、能力、协议、计费四套独立证据，回答一个可复核的问题：**它给的是不是它宣称的那个模型。**

一条命令跑完，报告里同时给出结论、置信区间和原始证据。

单靠任何一家都容易误判：指纹类方法会说「像」，协议类方法分不清档位，能力类方法抓不到降级。这里把四种互补的信号串起来，互相校验。

```bash
./veridict --base-url https://your-relay.example.com --model claude-opus-5-5 --key sk-xxx
```

---

## 四个引擎，各回答一件事

| 引擎 | 回答 | 方法 | 形态 |
|---|---|---|---|
| **Dubias**（lm-detector） | **到底是哪个模型** | 让模型写 ~300 个 1–355 的整数，与 83 个参考身份的分布做闭集排序，输出校准概率 | npm CLI / Python SDK |
| **hlwy-ai-checker** | 像不像我买的那一档 | 逐次采样单个数，与官方基线的分布比对（余弦 × exp(−JS散度)） | 本地（本仓库移植为 CLI） |
| **ccfingerprint** | 有没有降智 / 掉能力 | 难度分级能力题 + 知识截止 + 接口元数据，离线确定性评分 | Node CLI |
| **veridrop** | 字段、协议、计费有没有被动过 | 11 个协议级探测器：签名、token 计费、长上下文、结构化输出 | Python CLI |

四家都在本地跑，API key 只发给你填的那个 endpoint。

---

## 快速开始

```bash
git clone https://github.com/AleHeinesen/veridict && cd veridict
./setup.sh            # 装 venv、veridrop、lmfpd、node 依赖（只需一次）

# 1) 先确认渠道上这个模型叫什么（多半带自定义后缀）
./veridict --list-models --base-url https://your-relay.example.com --key sk-xxx

# 2) 正式检测
./veridict --base-url https://your-relay.example.com \
            --model claude-opus-5-5 --key sk-xxx
```

默认参数：`--rounds 300 --runs 3`，四路全开。一次约 4–5 分钟、¥2–4。

---

## 怎么读结果

报告 `reports/<时间戳>-<域名>/report.md` 分四段：

**〇、模型支持预检** —— 四家认不认识你给的模型名。不认识的那家会标明「会跳过什么」，避免把「没测」当成「通过」。

**一、四家结果** —— 一行一家。

**二、判读** —— 交叉结论：

| 身份（Dubias） | 行为（hlwy） | 结论 |
|---|---|---|
| 第 1 名且概率 ≥90% | ≥96% 且区间不含阈值 | 身份与行为都正常 |
| 第 1 名且概率 ≥90% | 92–96%，区间跨阈值 | 真权重 + 轻微降智/注入 |
| 第 1 名且概率 ≥90% | <92% | 疑似灰度掺水 |
| 非第 1 名 | 任意 | 疑似换模型 |

**三、明细** —— 每家的候选排名、置信区间、未达标项。

**四、原始文件** —— 四个 JSON + 每步完整日志。

---

## 设计上的几个关键取舍

**1. 给区间，不给点估计。**
hlwy 的判定阈值是 96%，但 100 个样本的标准误约 ±1.7pp——单次点估计卡在阈值附近时，「一致」和「少许降智」会来回跳。所以每次都会对样本做重采样（bootstrap），报告里给 95% 区间和 `P(≥96%)`，并据此给判定，而不是拿点估计比大小。样本 ≥300 时区间宽度约 ±0.8pp。

**2. 退化基线自动排除。**
指纹比对依赖官方基线。如果某条基线在采集时退化了（比如 200 次采样全是同一个数字），它就没有分辨力——任何偏爱那个数字的渠道都会「很像」它。加载基线时会检查取值多样性和单一取值占比，退化的那条自动排除、在报告里标 ⚠️，不参与「是否被替换」的判定。

**3. skip 不等于 pass。**
veridrop 遇到不认识的模型会跳过部分探测器（例如 25% 权重的思维签名）。跳过既不是通过也不是失败，报告里单列出来，总分里也不含它。

**4. key 不进日志。**
key 只通过环境变量传给子进程，不落命令行参数；所有日志在写盘前统一脱敏，任何 `sk-...` 都会被替换成 `sk-abc…xyz`。报告里也只有脱敏形式。

**5. 模型名不对时，先列模型。**
渠道常用自定义命名（后缀、分组名）。请求打不通时返回的往往是 503 `model_not_found`，四家会一起失败、看起来像「全都不通过」。所以提供 `--list-models`，并在检测到该错误时直接提示。

**6. 协议自动探测。**
先试 Anthropic Messages，再试 OpenAI Chat Completions；都失败才按模型名推断，并在报告里写明推断理由。

**7. 离线可复算。**
`./veridict --reparse reports/<dir>` 只用已保存的 JSON 重建报告，不重新请求 API、不花钱。解析逻辑升级后，已有报告也能重算。

---

## 模型支持矩阵

四家跟进新模型的速度不同，检测前会先做预检：

| 模型 | hlwy | Dubias | ccfingerprint | veridrop |
|---|---|---|---|---|
| `claude-opus-5-5` | ✅ 自带基线 | ✅ | ✅ | ⚠️ 未收录 |
| `claude-opus-5` | ✅ | ✅ | ✅ | ✅ |
| `claude-opus-4-8` | ⚠️ 无同名基线 | ✅ | ✅ | ✅ |
| `claude-opus-4-7` | ⚠️ 无同名基线 | ✅ | ✅ | ✅ |
| `claude-sonnet-5-5` | ✅ | ✅ | ✅ | ⚠️ 未收录 |

⚠️ 不代表不能用，但那一维的结论会弱化，报告里会说明。

---

## 参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `--base-url` | 必填 | 渠道地址，带不带 `/v1` 都行 |
| `--model` | 必填 | 渠道上的实际模型名 |
| `--key` | 环境变量 `DETECT_KEY` | 建议用低额度测试 key |
| `--api` | `auto` | `auto` / `anthropic` / `openai` |
| `--rounds` | **300** | hlwy 采样数，低于 150 结论不稳 |
| `--runs` | 3 | ccfingerprint 重复轮数（查轮换路由） |
| `--quick` | off | 快速模式：采样降到 120、ccfg 请求减半、veridrop 用 standard |
| `--long-context` | off | veridrop 追加长上下文探测（花钱多） |
| `--official-key` | — | 官方 key，用于 ccfingerprint 的「官方 vs 渠道」同题对比 |
| `--veridrop-baseline` | — | 指定 veridrop 的官方基线 JSON |
| `--skip` | — | `hlwy,dubias,ccfp,veridrop` 任选 |
| `--reparse DIR` | — | 不联网重建报告 |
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

## 成本

| 步骤 | 请求数 | 粗估 |
|---|---|---|
| hlwy | 300 次 × 短请求 | ¥1–2 |
| Dubias | 3 次 × ~300 数字 | ¥0.3–1 |
| ccfingerprint | 20–40 次 | ¥0.3–0.8 |
| veridrop full | ~13 次 | ¥0.1 |
| veridrop 长上下文（可选） | 3 次超长 | ¥3–50 |

默认合计 **¥2–4**（不含长上下文）。`--quick` 约减半。

---

## 已知边界

- **都是黑盒统计推断，不是密码学证明。** 任何工具给出的都是「证据强弱」，不是「真假判决」。
- **掺水常是灰度的**（只对部分请求调包），单次结果说明不了长期质量；同一渠道隔几天复测更有意义。
- **hlwy 的替换判定依赖其自带基线**，基线退化或过期会让该判定失效（程序会自动排除退化项，但不代表其余项仍然新鲜）。
- **veridrop 的签名项只证明「请求到了 Anthropic」，不证明具体档位**；且它默认只校验签名存在与格式，端到端验签需额外开关。
- **知识截止类探针噪声大**，单次读数不足以判定降级。

---

## 目录

```
veridict/
├── veridict                   # 一键入口（首次自动 setup）
├── setup.sh                   # 初始化依赖
├── run_detect.py              # 编排脚本
├── adapters/
│   ├── hlwy_fingerprint.py    # hlwy 方法的 CLI 实现（读其自带基线）
│   └── dubias_probe.py        # Dubias / lmfpd 的适配层
├── tests/
│   ├── mock_relay.py          # 假中转站，零成本演练
│   ├── test_parity.py         # 移植实现 vs 上游 JS 的数值对拍
│   ├── test_baselines.py      # 退化基线与置信区间回归
│   └── parity_math.js / parity_js.json
├── tools/                     # 三个上游项目（按各自许可分发，见 NOTICE）
│   ├── hlwy-ai-checker/
│   ├── ccfingerprint/
│   └── veridrop/
└── reports/                   # 检测输出（gitignore）
```

### 零成本演练

```bash
# 终端 A：吐官方基线里的数字，假装是个渠道
.venv/bin/python tests/mock_relay.py --baseline claude-opus-5-5 --port 8931

# 终端 B：应该得到「一致」
./veridict --base-url http://127.0.0.1:8931 --model claude-opus-5-5 \
           --key sk-test --rounds 200 --skip dubias,ccfp,veridrop
```

把 `--baseline` 换成 `claude-sonnet-5-5` 再跑，应该报「不像声称的模型」。

---

## 许可与上游

本仓库代码 MIT。`tools/` 下三个上游项目按各自许可分发（LGPL-2.1 / MIT / AGPL-3.0），详见 [NOTICE](./NOTICE)。Dubias 通过 `lmfpd` 包使用（MIT）。
