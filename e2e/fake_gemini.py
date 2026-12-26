"""可預測的本機 Gemini HTTP 回應，讓 E2E 經過真正的 SDK 與 agent。"""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

REPLY = "我收到你的訊息了。"
FACT = "我喜歡吃咖哩。"


@contextmanager
def gemini(
    *,
    extract: Callable[[dict], dict] | None = None,
    reply: Callable[[dict], list[dict]] | None = None,
) -> Iterator[tuple[str, list[dict]]]:
    """`extract` 拿記憶抽取的請求、回抽取結果的欄位；`reply` 拿主模型的請求、回 content parts。

    都不給時抽取固定回一條事實、主模型固定回 `REPLY`。
    """
    calls: list[dict] = []
    extract = extract or (lambda body: {"facts": [FACT]})
    reply = reply or (lambda body: [{"text": REPLY}])

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(body)
            if "/models/gemma-" in self.path:
                parts = [{"functionCall": {"name": "final_result", "args": extract(body)}}]
            else:
                parts = reply(body)
            response = json.dumps(
                {
                    "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 4, "totalTokenCount": 16},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, *_args) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True, name="e2e-gemini")
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            thread.join(timeout=5)
