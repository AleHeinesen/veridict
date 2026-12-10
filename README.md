English | [简体中文](./README.zh-CN.md)

# Veridict · Cross-checked verification for AI API relays

> Fingerprints, capability, protocol, billing — four independent evidence streams answering one auditable question: **is this relay really serving the model it claims?**

One command. The report gives you the verdict, the confidence interval, and the raw evidence side by side.

Any single method misleads: fingerprint-based tools only say "looks like", protocol-level tools cannot tell model tiers apart, capability tests miss silent downgrades. Veridict runs four complementary signals and cross-checks them against each other.

```bash
./veridict --base-url https://your-relay.example.com --model claude-opus-5-5 --key sk-xxx
```

---

## Four engines, four different questions

| Engine | Answers | Method | Form |
|---|---|---|---|
| **Dubias** (lm-detector) | **Which model is it, really** | Asks for ~300 integers in 1–355, ranks the response distribution against 83 reference identities, returns a calibrated probability | npm CLI / Python SDK |
| **hlwy-ai-checker** | Does it look like the tier I paid for | Samples one integer per request and compares the distribution with official baselines (cosine × exp(−JSD)) | Local (ported to a CLI here) |
| **ccfingerprint** | Has it been downgraded | Graded capability probes + knowledge cutoff + response metadata, scored offline | Node CLI |
| **veridrop** | Were fields, protocol or billing tampered with | 11 protocol-level detectors: signatures, token billing, long context, structured output | Python CLI |

All four run locally. Your API key is only ever sent to the endpoint you specify.

---

## Quick start

```bash
git clone https://github.com/AleHeinesen/veridict && cd veridict
./setup.sh            # venv, veridrop, lmfpd, node deps — once

# 1) confirm the model id this relay actually exposes (it usually has a custom suffix)
./veridict --list-models --base-url https://your-relay.example.com --key sk-xxx

# 2) run the full check
./veridict --base-url https://your-relay.example.com \
           --model claude-opus-5-5 --key sk-xxx
```

Defaults: `--rounds 300 --runs 3`, all four engines. About 4–5 minutes and ¥2–4 (≈ USD 0.3–0.6).

---

## Reading the report

`reports/<timestamp>-<host>/report.md` has four parts:

**0 · Model support preflight** — does each engine recognise the model id you gave it. Anything it cannot handle is labelled with what will be skipped, so "not measured" never reads as "passed".

**1 · Four results** — one row per engine.

**2 · Verdict** — the cross-checked conclusion:

| Identity (Dubias) | Behaviour (hlwy) | Conclusion |
|---|---|---|
| Rank 1, probability ≥90% | ≥96%, interval above threshold | Identity and behaviour both normal |
| Rank 1, probability ≥90% | 92–96%, interval straddles threshold | Genuine weights, mild downgrade / prompt injection |
| Rank 1, probability ≥90% | <92% | Possible partial dilution |
| Not rank 1 | any | Possible model swap |

**3 · Details** — per-engine candidate rankings, confidence intervals, failed checks.

**4 · Raw files** — four JSON reports plus the full log of every step.

---

## Design decisions worth knowing

**1. Intervals, not point estimates.**
hlwy's pass threshold is 96%, but with 100 samples the standard error is about ±1.7pp — a point estimate sitting near the threshold flips between "match" and "mild downgrade" from run to run. So every run bootstraps its samples and reports a 95% interval plus `P(≥96%)`; the verdict follows the interval, not the point. At ≥300 samples the interval is roughly ±0.8pp.

**2. Degenerate baselines are excluded automatically.**
Fingerprint comparison depends on official baselines. If a baseline degenerated during collection (say 200 samples all returned the same number), it has no resolving power — any relay that likes that number "looks like" it. Baselines are checked for value diversity and single-value share on load; degenerate ones are dropped, flagged ⚠️ in the report, and never used to justify a "replaced" verdict.

**3. skip is not pass.**
veridrop skips detectors it cannot run for an unknown model (for example the signature check carrying 25% weight). A skip is neither a pass nor a failure: it is listed separately and excluded from the total score.

**4. Keys never reach a log.**
The key is passed to child processes through the environment, never as a command-line argument. Every log is redacted before it is written: anything matching `sk-...` becomes `sk-abc…xyz`. Reports only ever contain the masked form.

**5. List models before guessing.**
Relays usually rename models (suffixes, group names). A wrong id typically yields `503 model_not_found`, which makes all four engines fail at once and look like "everything failed". Hence `--list-models`, plus an explicit hint when that error is detected.

**6. Protocol auto-detection.**
Anthropic Messages first, OpenAI Chat Completions second; only if both fail does it fall back to guessing from the model name, and the report states why.

**7. Offline recomputation.**
`./veridict --reparse reports/<dir>` rebuilds the report from the saved JSON — no API calls, no cost. Improved parsing can be applied to older runs.

---

## Model support matrix

The four engines track new models at different speeds; the preflight step makes this explicit:

| Model | hlwy | Dubias | ccfingerprint | veridrop |
|---|---|---|---|---|
| `claude-opus-5-5` | ✅ bundled baseline | ✅ | ✅ | ⚠️ not listed |
| `claude-opus-5` | ✅ | ✅ | ✅ | ✅ |
| `claude-opus-4-8` | ⚠️ no baseline | ✅ | ✅ | ✅ |
| `claude-opus-4-7` | ⚠️ no baseline | ✅ | ✅ | ✅ |
| `claude-sonnet-5-5` | ✅ | ✅ | ✅ | ⚠️ not listed |

⚠️ does not mean unusable — that dimension is simply weaker, and the report says so.

---

## Options

| Flag | Default | Description |
|---|---|---|
| `--base-url` | required | Relay base URL; with or without `/v1` |
| `--model` | required | The model id as the relay exposes it |
| `--key` | env `DETECT_KEY` | Use a low-quota test key |
| `--api` | `auto` | `auto` / `anthropic` / `openai` |
| `--rounds` | **300** | hlwy sample count; below 150 the verdict is unstable |
| `--runs` | 3 | ccfingerprint repetitions (catches rotating routing) |
| `--quick` | off | Fast mode: 120 samples, half the ccfp requests, veridrop `standard` |
| `--long-context` | off | veridrop long-context probes (expensive) |
| `--official-key` | — | Official key for ccfingerprint's same-task official-vs-relay comparison |
| `--veridrop-baseline` | — | Explicit veridrop baseline JSON |
| `--skip` | — | Any of `hlwy,dubias,ccfp,veridrop` |
| `--reparse DIR` | — | Rebuild a report offline |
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

## Cost

| Step | Requests | Rough cost |
|---|---|---|
| hlwy | 300 short requests | ¥1–2 |
| Dubias | 3 × ~300 integers | ¥0.3–1 |
| ccfingerprint | 20–40 | ¥0.3–0.8 |
| veridrop full | ~13 | ¥0.1 |
| veridrop long context (optional) | 3 very long | ¥3–50 |

Default total: **¥2–4** (≈ USD 0.3–0.6), excluding long context. `--quick` roughly halves it.

---

## Known limits

- **All four are black-box statistical inference, not cryptographic proof.** Every tool reports evidence strength, not a verdict of guilt.
- **Dilution is often gradual** (a fraction of requests routed elsewhere); a single run says little about long-term quality. Re-testing the same relay days apart is more informative.
- **hlwy's replacement verdict depends on its bundled baselines.** Degenerate or stale baselines invalidate it (degenerate ones are dropped automatically, but the rest are not guaranteed fresh).
- **veridrop's signature check only proves the request reached Anthropic**, not which tier answered; and by default it only validates signature presence and format — end-to-end verification needs an extra flag.
- **Knowledge-cutoff probes are noisy.** A single reading is not enough to declare a downgrade.

---

## Layout

```
veridict/
├── veridict                   # one-command entry (bootstraps setup on first run)
├── setup.sh                   # dependency bootstrap
├── run_detect.py              # orchestrator
├── adapters/
│   ├── hlwy_fingerprint.py    # CLI port of the hlwy method (reads its baselines)
│   └── dubias_probe.py        # Dubias / lmfpd adapter
├── tests/
│   ├── mock_relay.py          # fake relay for zero-cost rehearsals
│   ├── test_parity.py         # port vs upstream JS, numerically
│   ├── test_baselines.py      # degenerate-baseline and CI regressions
│   └── parity_math.js / parity_js.json
├── tools/                     # three upstream projects, under their own licences (see NOTICE)
│   ├── hlwy-ai-checker/
│   ├── ccfingerprint/
│   └── veridrop/
└── reports/                   # output (gitignored)
```

### Zero-cost rehearsal

```bash
# terminal A: replay an official baseline's numbers, pretending to be a relay
.venv/bin/python tests/mock_relay.py --baseline claude-opus-5-5 --port 8931

# terminal B: should report a match
./veridict --base-url http://127.0.0.1:8931 --model claude-opus-5-5 \
           --key sk-test --rounds 200 --skip dubias,ccfp,veridrop
```

Switch `--baseline` to `claude-sonnet-5-5` and it should report a mismatch.

---

## Licence and upstream

This repository is MIT licensed. The three projects under `tools/` are distributed under their own licences (LGPL-2.1 / MIT / AGPL-3.0); see [NOTICE](./NOTICE). Dubias is used through the `lmfpd` package (MIT).
