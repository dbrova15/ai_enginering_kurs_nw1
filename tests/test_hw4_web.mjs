import assert from "node:assert/strict";
import { test } from "node:test";

import { askStream } from "../hardware_api/web/assets/stream.js";
import { groupCitations } from "../hardware_api/web/assets/sources.js";

const browserSession = { provider: "openrouter", csrf: "local-test-token" };

test("уривки з одного URL мають спільний документ і зберігають номери цитат та сторінки", () => {
  const title = "Посібник";
  const url = "https://example.org/manual";
  const revisionUrl = "https://example.org/manual?rev=2";
  const documents = [...groupCitations([
    { chunk_id: "c1", title, url, page: 5 },
    { chunk_id: "c2", title, url: revisionUrl, page: null },
    { chunk_id: "c3", title, url, page: 8 },
    { chunk_id: "c4", title, url, page: 5 },
  ])];

  assert.deepEqual(documents, [
    { title, url, references: [{ chunkId: "c1", number: 1 }, { chunkId: "c3", number: 3 },
      { chunkId: "c4", number: 4 }], pages: new Set([5, 8]) },
    { title, url: revisionUrl, references: [{ chunkId: "c2", number: 2 }], pages: new Set() },
  ]);
});

/** Імітує передачу SSE побайтово, включно з розділеними символами UTF-8. */
function byteStream(text) {
  const bytes = new TextEncoder().encode(text);
  return new ReadableStream({
    start(controller) {
      for (const byte of bytes) {
        controller.enqueue(Uint8Array.of(byte));
      }
      controller.close();
    },
  });
}

test("POST передає провайдера й CSRF, читає побайтові SSE та ігнорує keep-alive", async (context) => {
  const onProgress = context.mock.fn();
  const finalData = { answer: { message: "Підтримує Wi-Fi" }, trace_id: "local-trace" };
  const frames = [
    "event: progress\r\ndata: {\"stage\":\"accepted\"}\r\n\r\n",
    ": keep-alive\n\n",
    `event: answer\ndata: ${JSON.stringify(finalData)}\n\n`,
  ];
  context.mock.method(globalThis, "fetch", async (url, request) => {
    assert.equal(url, "/ask/stream");
    assert.equal(request.method, "POST");
    assert.equal(request.headers["X-CSRF-Token"], browserSession.csrf);
    assert.equal(request.headers["X-API-Key"], undefined);
    assert.deepEqual(JSON.parse(request.body), { question: "Чи є Wi-Fi?", provider: "openrouter" });
    return new Response(byteStream(frames.join("")), {
      headers: { "Content-Type": "text/event-stream", "X-Trace-ID": "local-trace" },
    });
  });

  assert.deepEqual(await askStream("Чи є Wi-Fi?", browserSession, onProgress),
    { event: "answer", data: finalData, traceId: "local-trace" });
  assert.deepEqual(onProgress.mock.calls.map((call) => call.arguments[0]), [{ stage: "accepted" }]);
});

test("клієнт розрізняє HTTP-помилку квоти й термінальну помилку SSE", async (context) => {
  const quota = { code: "rate_limit", message: "Вичерпано ліміт запитів." };
  const unavailable = { code: "provider_unavailable", message: "Модель недоступна." };
  const respond = context.mock.method(globalThis, "fetch", async () => new Response(JSON.stringify(quota), {
    status: 429,
    headers: { "Retry-After": "12" },
  }));
  assert.deepEqual(await askStream("USB", browserSession, () => {}), {
    event: "error", data: quota, status: 429, retryAfter: "12", traceId: null,
  });

  respond.mock.mockImplementation(async () => new Response(
    byteStream(`event: error\ndata: ${JSON.stringify(unavailable)}\n\n`),
    { headers: { "Content-Type": "text/event-stream" } },
  ));
  assert.deepEqual(await askStream("USB", browserSession, () => {}),
    { event: "error", data: unavailable, traceId: null });
});

test("після progress потік без термінальної події завершується помилкою", async (context) => {
  context.mock.method(globalThis, "fetch", async () => new Response(
    byteStream("event: progress\ndata: {\"stage\":\"accepted\"}\n\n"),
    { headers: { "Content-Type": "text/event-stream" } },
  ));
  const onProgress = context.mock.fn();
  await assert.rejects(askStream("USB", browserSession, onProgress), /без остаточної відповіді/);
  assert.equal(onProgress.mock.callCount(), 1);
});

test("уточнення передає попередню пару в браузерному SSE", async (context) => {
  const history = [{ question: "Що відомо про ESP32-S3?", answer: "Це мікроконтролер." }];
  context.mock.method(globalThis, "fetch", async (_url, request) => {
    assert.deepEqual(JSON.parse(request.body), {
      question: "А USB підтримує?", provider: browserSession.provider, history,
    });
    return new Response(byteStream('event: answer\ndata: {"answer":{}}\n\n'),
      { headers: { "Content-Type": "text/event-stream" } });
  });
  const result = await askStream("А USB підтримує?", { ...browserSession, history }, () => {});
  assert.equal(result.event, "answer");
});
