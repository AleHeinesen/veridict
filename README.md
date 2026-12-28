English | [简体中文](./README.zh-CN.md)

# Veridict · Two-way verification for AI API relays

> Distribution fingerprints + capability / knowledge / reasoning effort, answering one auditable question: **is this relay really serving the model it claims, and has it weakened the reasoning effort?**

```bash
./veridict --base-url https://your-relay.example.com --model gpt-6.3-astra --key sk-xxx
```

---

## Two evidence streams

| Engine | Answers | Method |
|---|---|---|
| **Dubias** (lm-detector) | **Which model is it, really** (Astra / Sol / Luna…) | Asks for ~300 integers in 1–355 and ranks their distribution against 83 reference identities |
| **ccfingerprint** | Has it been downgraded, has reasoning effort been weakened | Graded reasoning tasks + knowledge/identity probes + reasoning_tokens + reasoning-effort comparison, scored offline |

Both run locally. Your API key is only ever sent to the endpoint you specify.

---

## Quick start

```bash
git clone https://github.com/AleHeinesen/veridict && cd veridict
./setup.sh            # venv, httpx/lmfpd, Node deps — once

# 1) confirm the model id this relay actually exposes (it usually has a custom suffix)
./veridict --list-models --base-url https://your-relay.example.com --key sk-xxx

# 2) run the full check (default: Dubias + ccfingerprint probe + ccfingerprint iq)
./veridict --base-url https://your-relay.example.com \
           --model gpt-6.3-astra --key sk-xxx
```

For GPT-6.3 Astra, use the Responses API and check reasoning effort:

```bash
./veridict --base-url https://your-relay.example.com/v1 \
           --model gpt-6.3-astra --key sk-xxx \
           --api responses --reasoning-effort high --effort-check --audio
```

`--audio` is ccfingerprint's experimental audio probe and only works with `--api responses` (GPT-6.3's audio input is one way to tell it apart from GPT-6.2).

Gemini 4 Neon uses the native Gemini protocol (`--api gemini`). Its official thinking levels are LOW / MEDIUM / HIGH (default) / XHIGH:

```bash
./veridict --base-url https://your-relay.example.com --model gemini-4-neon --key sk-xxx \
           --api gemini --reasoning-effort high --effort-check
```

---

## Reading the report

`reports/<timestamp>-<host>/report.md` has four parts:

**0 · Model support preflight** — does ccfingerprint recognise your model id; Dubias loads its reference library at run time.

**1 · Results** — one row each for Dubias, ccfingerprint probe, ccfingerprint iq.

**2 · Verdict** — the cross-checked reading. Look at:

- whether Dubias ranks the claimed model 1st and how high its confidence is;
- the ccfingerprint iq `verdict` (trustworthy / questionable / untrustworthy) and its strong flags;
- whether there is an `effort-ignored` flag: reasoning_tokens at the requested effort and at low are about the same.

**3 · Details** — Dubias candidate ranking; ccfingerprint capability ratio / knowledge cutoff / flags; ccfingerprint iq pass rates, reasoning_tokens, `effort_check` comparison.
**4 · Raw files** — JSON, Markdown and the complete log of every step.

---

## Options

| Flag | Default | Description |
|---|---|---|
| `--base-url` | required | Relay base URL; with or without `/v1` |
| `--model` | required | The model id as the relay exposes it |
| `--key` | env `DETECT_KEY` | Use a low-quota test key |
| `--api` | `auto` | `auto` / `anthropic` / `openai` / `responses` / `gemini`; auto tries Messages, Chat Completions, Responses, then Gemini generateContent |
| `--runs` | 3 | ccfingerprint probe repetitions (catches rotating routing) |
| `--quick` | off | Fast mode: halve the probe set, use iq quick level |
| `--audio` | off | ccfp probe experimental audio probe (requires `--api responses`) |
| `--official-key` | — | Official key: runs the official probe baseline and an official iq baseline with the same seed |
| `--official-base-url` / `--official-api` | same as target | Official endpoint; rarely needed |
| `--official-model` | same as `--model` | Model id on the official endpoint; needed when the relay adds a suffix (e.g. `gemini-4-neon-max` → `gemini-4-neon`) |
| `--iq` / `--no-iq` | on | Run ccfingerprint iq downgrade / reasoning-effort check |
| `--iq-level` | standard | iq task set: `quick` (12) / `standard` (23) / `full` (46) |
| `--iq-rounds` | 1 | Repeat the iq task set to catch intermittent downgrades |
| `--iq-seed` | random | iq seed; the same seed is used for official baselines |
| `--iq-baseline REPORT` | — | An existing ccfp iq official report (same seed) |
| `--reasoning-effort LEVEL` | endpoint default | Reasoning effort sent to ccfp iq, e.g. low / medium / high / xhigh / max |
| `--effort-check` | off | Re-run hard tasks at low to catch an endpoint that ignores reasoning effort (needs high/xhigh/max) |
| `--skip` | — | Comma separated: any of `dubias,ccfp,iq` |
| `--reparse DIR` | — | Rebuild the report offline from saved JSON |
| `--list-models` | — | List the models this key can see |
| `--out DIR` | `reports/` | Report directory (or `RELAY_REPORTS_DIR`) |

### Environment variables

| Variable | Description |
|---|---|
| `DETECT_KEY` | Alternative to `--key`, keeps the key out of shell history |
| `RELAY_REPORTS_DIR` | Report root (default `./reports`) |
| `NODE_BIN` | Point at node when it is not on `PATH`, e.g. `NODE_BIN=$(which node)` |

They can also live in a `.env` file at the repository root (gitignored); it is loaded on startup.

---

## How reasoning effort is checked

`ccfp iq` reads `usage.completion_tokens_details.reasoning_tokens` (the corresponding reasoning-token field for the Responses API) and compares the amount of reasoning at different reasoning-effort settings.

- First add `--reasoning-effort high` (or xhigh / max) and see whether reasoning_tokens look normal;
- Then add `--effort-check`: the same hard tasks are run again at `low`. If the median reasoning_tokens is almost the same at both levels (ratio < 1.2, at least 4 tasks), ccfingerprint flags **effort-ignored** (the endpoint may ignore reasoning effort);
- The strongest check is `--official-key` or `--iq-baseline`: compare against an official endpoint with the same seed. If the official endpoint differs by ≥2× between the two levels, the flag counts as a strong signal.

Without `--reasoning-effort`, iq only compares against absolute expectations using the endpoint default (frontier models only; mini/nano/flash-class names are just recorded).

---

## Known limits

- **All of it is black-box statistical inference, not cryptographic proof.**
- **Dubias is a closed-set ranker.** It only ranks the 83 reference identities. If the real model is missing from the library, some other top candidate can still rank first — do not convict from one run; repeat and check at different times.
- **ccfingerprint iq has sampling noise.** More tasks means a steadier read; use `--iq-rounds` or re-run on another day for intermittent downgrades.
- **You need an official baseline.** Without it, `effort-ignored` is only a soft suspicion; a relay stripping the reasoning_tokens field also makes effort unverifiable.
- **If ccfingerprint does not recognise the model id**, the preflight marks ⚠️ and that dimension is weaker.

---

## Layout

```
veridict/
├── veridict                   # one-command entry (bootstraps setup on first run)
├── setup.sh                   # dependency bootstrap
├── run_detect.py              # orchestrator
├── adapters/
│   └── dubias_probe.py        # Dubias / lmfpd adapter
├── tools/
│   └── ccfingerprint/         # upstream project, MIT, see NOTICE
└── reports/                   # output (gitignored)
```

## Licence and upstream

This repository is MIT licensed. `tools/ccfingerprint` is distributed under MIT; Dubias is used through the `lmfpd` package (MIT). See [NOTICE](./NOTICE).
