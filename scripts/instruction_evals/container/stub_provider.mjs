// Minimal OpenAI-compatible chat completions server for sandbox load checks and
// verification scenarios. It records request bodies without headers so no
// credentials can leak into the capture, and answers with a fixed text unless a
// verification prompt explicitly asks the stub to call a tool.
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

function toolCallChunk(name, args, finishReason, usage) {
  const delta = finishReason
    ? {}
    : {
        role: "assistant",
        tool_calls: [
          {
            index: 0,
            id: "call_1",
            type: "function",
            function: { name, arguments: JSON.stringify(args) },
          },
        ],
      };
  return {
    id: "chatcmpl-eval-stub",
    object: "chat.completion.chunk",
    created: 0,
    model: "stub",
    choices: [{ index: 0, delta, finish_reason: finishReason }],
    ...(usage ? { usage } : {}),
  };
}

function messageText(message) {
  if (!message || typeof message !== "object") {
    return "";
  }
  if (typeof message.content === "string") {
    return message.content;
  }
  if (Array.isArray(message.content)) {
    return message.content
      .map((part) => (part && typeof part.text === "string" ? part.text : ""))
      .join("\n");
  }
  return "";
}

function stubToolCall(body) {
  const messages = body && Array.isArray(body.messages) ? body.messages : [];
  if (messages.some((message) => message && message.role === "tool")) {
    return null;
  }
  const lastUser = [...messages].reverse().find((message) => message && message.role === "user");
  const text = messageText(lastUser);
  if (text.includes("EVAL_STUB_TOOL_SHELL")) {
    return {
      name: "shell",
      args: { command: "printf 'hello from stub\\n' > created.txt" },
    };
  }
  if (text.includes("EVAL_STUB_TOOL_WRITE")) {
    return {
      name: "write",
      args: { path: "created.txt", content: "hello from stub\n" },
    };
  }
  return null;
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
    const toolCall = stubToolCall(body);
    const usage = { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 };
    if (toolCall) {
      if (body && body.stream === true) {
        res.writeHead(200, {
          "content-type": "text/event-stream",
          "cache-control": "no-cache",
          connection: "keep-alive",
        });
        res.write(
          `data: ${JSON.stringify(toolCallChunk(toolCall.name, toolCall.args, null, null))}\n\n`,
        );
        res.write(
          `data: ${JSON.stringify(toolCallChunk(toolCall.name, toolCall.args, "tool_calls", usage))}\n\n`,
        );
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
              message: {
                role: "assistant",
                content: null,
                tool_calls: [
                  {
                    id: "call_1",
                    type: "function",
                    function: { name: toolCall.name, arguments: JSON.stringify(toolCall.args) },
                  },
                ],
              },
              finish_reason: "tool_calls",
            },
          ],
          usage,
        }),
      );
      return;
    }
    const content = "EVAL-STUB-OK";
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
