#!/usr/bin/env python3
"""本地假中转站：把某份官方基线里的随机数原样吐回去，用于零成本演练。

  python tests/mock_relay.py --baseline claude-opus-5-5 --port 8931

然后另一个终端：
  .venv/bin/python run_detect.py --base-url http://127.0.0.1:8931 \
      --model claude-opus-5-5 --key sk-test --rounds 198 --skip ccfp,veridrop

预期 hlwy 判定「模型一致」，匹配度 100%。把 --baseline 换成
claude-sonnet-5-5 再跑，应该变成「模型可能被替换为 claude-sonnet-5-5」。
"""

import argparse
import json
import random
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE_DIR = ROOT / "tools" / "hlwy-ai-checker" / "baselines"

NUMBERS: list[int] = []
WEIGHTS: list[float] = []
CURSOR = {"i": 0}


def next_number() -> int:
    n = NUMBERS[CURSOR["i"] % len(NUMBERS)]
    CURSOR["i"] += 1
    return n


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):        # 安静一点
        pass

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):                    # noqa: N802
        if self.path.rstrip("/") in ("/v1/models", "/models"):
            self._json(200, {"data": [{"id": "mock-model", "object": "model"}]})
        else:
            self._json(404, {"error": {"message": "not found"}})

    def do_POST(self):                   # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        try:
            req = json.loads(self.rfile.read(length) or b"{}")
        except Exception:                # noqa: BLE001
            req = {}
        prompt = ""
        try:
            msgs = req.get("messages") or []
            for m in msgs:
                c = m.get("content")
                if isinstance(c, str):
                    prompt += c
                elif isinstance(c, list):
                    prompt += " ".join(str(b.get("text", "")) for b in c if isinstance(b, dict))
        except Exception:                                            # noqa: BLE001
            pass
        # Dubias 要求一次写 292–332 个 1-355 的整数；认出这种请求就吐长列表
        if "355" in prompt and len(prompt) > 120:
            # 按基线分布独立采样，而不是循环原值——否则会被 Dubias 判成"程序生成"
            text = " ".join(str(n) for n in random.choices(range(1, 356), weights=WEIGHTS, k=300))
        else:
            text = str(next_number())

        if self.path.rstrip("/").endswith("/messages"):
            self._json(200, {
                "id": "msg_mock1234567890",
                "type": "message",
                "role": "assistant",
                "model": req.get("model", "mock-model"),
                "content": [{"type": "text", "text": text}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 40, "output_tokens": 1},
            })
        elif "chat/completions" in self.path:
            self._json(200, {
                "id": "chatcmpl-mock",
                "object": "chat.completion",
                "model": req.get("model", "mock-model"),
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": text}}],
                "usage": {"prompt_tokens": 40, "completion_tokens": 1, "total_tokens": 41},
            })
        else:
            self._json(404, {"error": {"message": f"unknown path {self.path}"}})


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--baseline", default="claude-opus-5-5")
    p.add_argument("--port", type=int, default=8931)
    a = p.parse_args()

    f = BASELINE_DIR / f"{a.baseline}.json"
    if not f.exists():
        raise SystemExit(f"没有这份基线：{f}\n可选：{[x.stem for x in BASELINE_DIR.glob('*.json')]}")
    data = json.loads(f.read_text(encoding="utf-8"))
    entry = data[0] if isinstance(data, list) else data
    NUMBERS[:] = entry["rawData"]
    WEIGHTS[:] = entry["distribution"]
    print(f"mock relay on http://127.0.0.1:{a.port}  baseline={a.baseline}  n={len(NUMBERS)}")
    ThreadingHTTPServer(("127.0.0.1", a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
