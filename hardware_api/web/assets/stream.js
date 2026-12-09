const END_OF_EVENT = /\r?\n\r?\n/;

/**
 * Надсилає питання з наявним контекстом і повертає термінальну подію або HTTP-помилку.
 * Передає етапи в onProgress, а при обриві або пошкодженому потоці відхиляє запит.
 */
export async function askStream(question, { provider, csrf, history = [] }, onProgress) {
  const body = { question, provider };
  if (history.length) body.history = history;
  const response = await fetch("/ask/stream", {
    method: "POST",
    headers: {
      "Accept": "text/event-stream",
      "Content-Type": "application/json",
      "X-CSRF-Token": csrf,
    },
    body: JSON.stringify(body),
  });

  const traceId = response.headers.get("X-Trace-ID");
  if (!response.ok) {
    return {
      event: "error",
      data: await response.json().catch(() => null),
      status: response.status,
      retryAfter: response.headers.get("Retry-After"),
      traceId,
    };
  }
  if (!response.headers.get("Content-Type")?.startsWith("text/event-stream") || !response.body) {
    throw new Error("Очікувався потік подій API.");
  }

  const result = await readEvents(response.body, onProgress);
  return { ...result, traceId };
}

/**
 * Читає SSE-кадри з довільно розбитих байтів UTF-8, ігнорує keep-alive
 * та завершує читання після першої події answer або error.
 */
async function readEvents(body, onProgress) {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let pending = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      pending += decoder.decode(value, { stream: !done });
      let separator;
      while ((separator = END_OF_EVENT.exec(pending)) !== null) {
        const frame = pending.slice(0, separator.index);
        pending = pending.slice(separator.index + separator[0].length);
        const result = parseEvent(frame);
        if (result?.event === "progress") {
          onProgress(result.data);
        } else if (result) {
          return result;
        }
      }
      if (done) {
        throw new Error("Потік закрився без остаточної відповіді.");
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

/** Читає назву та JSON із SSE-кадру і пропускає сторонні події. */
function parseEvent(frame) {
  let event = "";
  const lines = [];
  for (const line of frame.split(/\r?\n/)) {
    if (line.startsWith("event:")) {
      event = line.slice(6).trim();
    } else if (line.startsWith("data:")) {
      lines.push(line.slice(5).replace(/^ /, ""));
    }
  }
  if (["progress", "answer", "error"].includes(event)) {
    return { event, data: JSON.parse(lines.join("\n")) };
  }
  return null;
}
