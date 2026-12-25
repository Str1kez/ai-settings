// Minimal OpenAI-compatible chat completions server for sandbox load checks.
// It records request bodies without headers so no credentials can leak into the
// capture, and always answers with a fixed text.
import http from "node:http";
import fs from "node:fs";

const capturePath = process.argv[2] || "/var/eval/capture.json";
const port = Number(process.argv[3] || "18080");
const requests = [];

function writeCapture() {
  fs.writeFileSync(capturePath, JSON.stringify({ requests }));
}

function completionChunk(content, finishReason, usage) {
  return {
    id: "chatcmpl-eval-stub",
    object: "chat.completion.chunk",
    created: 0,
    model: "stub",
    choices: [
      {
        index: 0,
        delta: finishReason ? {} : { role: "assistant", content },
        finish_reason: finishReason,
      },
    ],
    ...(usage ? { usage } : {}),
  };
}

const server = http.createServer((req, res) => {
  let raw = "";
  req.setEncoding("utf8");
  req.on("data", (chunk) => {
    raw += chunk;
  });
  req.on("end", () => {
    if (req.method === "GET" && req.url && req.url.endsWith("/models")) {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ object: "list", data: [{ id: "stub", object: "model" }] }));
      return;
    }
    let body = null;
    try {
      body = raw ? JSON.parse(raw) : null;
    } catch {
      body = null;
    }
    requests.push({ method: req.method || "", path: req.url || "", body });
    writeCapture();
    const content = "EVAL-STUB-OK";
    const usage = { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 };
    if (body && body.stream === true) {
      res.writeHead(200, {
        "content-type": "text/event-stream",
        "cache-control": "no-cache",
        connection: "keep-alive",
      });
      res.write(`data: ${JSON.stringify(completionChunk(content, null, null))}\n\n`);
      res.write(`data: ${JSON.stringify(completionChunk("", "stop", usage))}\n\n`);
      res.end("data: [DONE]\n\n");
      return;
    }
    res.writeHead(200, { "content-type": "application/json" });
    res.end(
      JSON.stringify({
        id: "chatcmpl-eval-stub",
        object: "chat.completion",
        created: 0,
        model: "stub",
        choices: [
          {
            index: 0,
            message: { role: "assistant", content },
            finish_reason: "stop",
          },
        ],
        usage,
      }),
    );
  });
});

server.listen(port, "127.0.0.1");
