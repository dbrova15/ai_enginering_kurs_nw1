import { renderSources } from "./sources.js";

const starter = document.querySelector("#starter");
const history = document.querySelector("#history");
const template = document.querySelector("#exchange-template");
const seconds = new Intl.NumberFormat("uk-UA", { maximumFractionDigits: 2 });
const HISTORY_LIMIT = 6;
const HISTORY_ANSWER_LENGTH = 1200;
const completedExchanges = [];
const answerTitles = {
  answer: "Відповідь",
  direct: "Відповідь",
  clarify: "Потрібне уточнення",
  not_found: "У документації не знайдено відповіді",
  unavailable: "Відповідь недоступна",
};

/** Додає новий обмін у кінець історії та повертає посилання на його елементи. */
export function beginQuestion(text) {
  const exchange = template.content.firstElementChild.cloneNode(true);
  exchange.querySelector(".question").textContent = text;
  const progress = exchange.querySelector(".progress");
  progress.textContent = "Надсилання запиту…";
  starter.hidden = true;
  history.append(exchange);
  return {
    progress,
    result: exchange.querySelector(".result"),
    title: exchange.querySelector(".result-title"),
    notice: exchange.querySelector(".notice"),
    answer: exchange.querySelector(".answer"),
    sources: exchange.querySelector(".sources"),
    sourceCount: exchange.querySelector(".source-count"),
    sourceList: exchange.querySelector(".source-list"),
    diagnostics: exchange.querySelector(".diagnostics"),
    trace: exchange.querySelector(".trace"),
    duration: exchange.querySelector(".request-duration"),
  };
}

/** Очищає історію вкладки після завершення браузерної сесії. */
export function clearConversation() {
  history.replaceChildren();
  completedExchanges.length = 0;
  starter.hidden = false;
}

/** Повертає знімок останніх завершених пар перед надсиланням нового питання. */
export function questionHistory() {
  return completedExchanges.slice();
}

/** Зберігає придатну відповідь без джерел і службових метаданих. */
export function rememberAnswer(question, payload) {
  const { status, claims, message } = payload.answer;
  if (payload.partial || !["answer", "clarify", "not_found"].includes(status)) return;
  const text = status === "answer" ? answerSentences(claims).map(({ text }) => text).join(" ") : message;
  const answer = Array.from(text.trim()).slice(0, HISTORY_ANSWER_LENGTH).join("").trimEnd();
  if (!answer) return;
  completedExchanges.push({ question, answer });
  if (completedExchanges.length > HISTORY_LIMIT) completedExchanges.shift();
}

/** Виводить ідентифікатор для діагностики конкретного запиту. */
export function showTrace(exchange, traceId) {
  if (!traceId) return;
  exchange.trace.textContent = traceId;
  exchange.diagnostics.hidden = false;
}

/** Записує тривалість від надсилання до завершення клієнтського запиту. */
export function showDuration(exchange, elapsedMs, answered) {
  const value = Math.round(elapsedMs / 10) / 100;
  const label = exchange.duration.querySelector("span");
  const time = exchange.duration.querySelector("time");
  label.textContent = answered ? "Час відповіді" : "Тривалість запиту";
  time.dateTime = `PT${value}S`;
  time.textContent = `${seconds.format(value)} с`;
}

/** Повертає текст твердження для показу та пам’яті без цитат. */
function claimText(claim) {
  const fact = claim.fact;
  return fact
    ? `${fact.affirmed ? "" : "Не "}${fact.value} ${fact.unit}`.trim()
    : claim.text
        .replace(/(?<!\p{L})трансceiver(?!\p{L})/giu, "трансивер")
        .replace(/(?<!\p{L})((?:вбудованого|інтегрованого|зовнішнього)\s+трансивер)(?!\p{L})/giu, "$1а")
        .replace(/має підтримку(?=\s)/gu, "підтримує")
        .replace(/USB(?:\s+|[-‐‑])OTG для повної швидкості/gu, "повношвидкісний USB OTG");
}

/** Об’єднує однакові твердження та зберігає докази кожного з них. */
function answerSentences(claims) {
  const sentences = new Map();
  for (const claim of claims) {
    const text = claimText(claim).trim();
    const key = text.replace(/\s+/gu, " ");
    if (!sentences.has(key)) sentences.set(key, { text, chunkIds: new Set() });
    const { chunkIds } = sentences.get(key);
    for (const chunkId of claim.chunk_ids) chunkIds.add(chunkId);
  }
  return [...sentences.values()];
}

/** Додає посилання на докази твердження до спільного абзацу. */
function appendCitations(paragraph, exchange, chunkIds, citations) {
  for (const chunkId of chunkIds) {
    const citation = citations.get(chunkId);
    if (!citation) continue;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "citation";
    button.textContent = `[${citation.number}]`;
    button.setAttribute("aria-label", `Показати джерело для цитати ${citation.number}`);
    button.addEventListener("click", () => {
      exchange.sources.open = true;
      (citation.row.querySelector("a[href]") || citation.row).focus();
    });
    paragraph.append(" ", button);
  }
}

/** Показує перевірену відповідь, її джерела й ознаку частковості. */
export function showAnswer(exchange, payload) {
  exchange.title.textContent = answerTitles[payload.answer.status];
  exchange.result.hidden = false;
  if (payload.partial && payload.answer.status === "answer") {
    showNotice(exchange, "Часткова відповідь");
  }
  const citations = renderSources(payload.citations, exchange.sourceList);
  if (exchange.sourceList.childElementCount) {
    exchange.sourceCount.textContent = String(exchange.sourceList.childElementCount);
    exchange.sources.hidden = false;
  }
  if (payload.answer.status === "answer") {
    const paragraph = document.createElement("p");
    for (const { text, chunkIds } of answerSentences(payload.answer.claims)) {
      if (paragraph.hasChildNodes()) paragraph.append(" ");
      paragraph.append(text);
      appendCitations(paragraph, exchange, chunkIds, citations);
    }
    exchange.answer.append(paragraph);
  } else {
    exchange.answer.textContent = payload.answer.message;
  }
}

/** Показує коротке повідомлення в області результату запиту. */
function showNotice(exchange, message) {
  exchange.notice.hidden = false;
  exchange.notice.textContent = message;
}

/** Показує помилку запиту й доступний час повтору у відповідному обміні. */
export function showError(exchange, { data, retryAfter }) {
  exchange.title.textContent = "Не вдалося отримати відповідь";
  exchange.result.hidden = false;
  const message = data?.message || "Перевірте підключення до агента й повторіть запит.";
  const retry = /^\d+$/.test(retryAfter) ? ` Повторіть через ${retryAfter} с.` : "";
  showNotice(exchange, message + retry);
}
