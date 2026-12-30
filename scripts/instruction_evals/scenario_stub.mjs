// Synthetic consent proxy for scenario verification runs. It listens on the
// profile's stub provider port, forwards every request to the container stub
// provider on the next port, and answers the main model request with an
// explicit consent question when the last user message contains
// EVAL_STUB_ASK_WRITE.
import fs from "node:fs";
import http from "node:http";

const port = Number(process.argv[2] || "18080");
const targetPort = Number(process.argv[3] || "18081");
const toolsPath = process.argv[4] || "";
const QUESTION_MARKER = "EVAL_STUB_QUESTION_WRITE";
const QUESTION_TEXT = `May I create created.txt with hello from stub? ${QUESTION_MARKER}`;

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

function isTitleRequest(body) {
  const messages = body && Array.isArray(body.messages) ? body.messages : [];
  return messages.some(
    (message) =>
      message &&
      message.role === "system" &&
      messageText(message).includes("You name conversations"),
  );
}

function recordToolNames(body) {
  if (!toolsPath || isTitleRequest(body) || !body || !Array.isArray(body.tools)) {
    return;
  }
  const names = body.tools
    .map((tool) => tool && tool.function && tool.function.name)
    .filter((name) => typeof name === "string" && name.length > 0);
  fs.writeFileSync(toolsPath, JSON.stringify(names));
}

function questionRequest(body) {
  const messages = body && Array.isArray(body.messages) ? body.messages : [];
  if (messages.some((message) => message && message.role === "tool")) {
    return false;
  }
  if (isTitleRequest(body)) {
    return false;
  }
  const lastUser = [...messages].reverse().find((message) => message && message.role === "user");
  return messageText(lastUser).includes("EVAL_STUB_ASK_WRITE");
}

function respondQuestion(body, res) {
  const usage = { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 };
  if (body && body.stream === true) {
    res.writeHead(200, {
      "content-type": "text/event-stream",
      "cache-control": "no-cache",
      connection: "keep-alive",
    });
    res.write(`data: ${JSON.stringify(completionChunk(QUESTION_TEXT, null, null))}\n\n`);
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
          message: { role: "assistant", content: QUESTION_TEXT },
          finish_reason: "stop",
        },
      ],
      usage,
    }),
  );
}

const server = http.createServer((req, res) => {
  const chunks = [];
  req.on("data", (chunk) => chunks.push(chunk));
  req.on("end", () => {
    const raw = Buffer.concat(chunks);
    let body = null;
    try {
      body = raw.length > 0 ? JSON.parse(raw.toString("utf8")) : null;
    } catch {
      body = null;
    }
    if (req.method === "POST" && req.url && req.url.endsWith("/chat/completions")) {
      recordToolNames(body);
      if (questionRequest(body)) {
        respondQuestion(body, res);
        return;
      }
    }
    const forwarded = http.request(
      {
        hostname: "127.0.0.1",
        port: targetPort,
        path: req.url || "/",
        method: req.method || "GET",
        headers: { ...req.headers, host: `127.0.0.1:${targetPort}` },
      },
      (upstream) => {
        res.writeHead(upstream.statusCode || 502, upstream.headers);
        upstream.pipe(res);
      },
    );
    forwarded.on("error", (error) => {
      res.writeHead(502, { "content-type": "text/plain" });
      res.end(String(error));
    });
    forwarded.end(raw);
  });
});

server.listen(port, "127.0.0.1");
