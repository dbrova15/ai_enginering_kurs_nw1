import { askStream } from "./stream.js";
import { requestSession, showLogin, startSession } from "./session.js";
import { beginQuestion, clearConversation, questionHistory, rememberAnswer, showAnswer, showDuration,
  showError, showTrace } from "./conversation.js";

const progressText = {
  accepted: "Запит прийнято",
  execution: "Агент обробляє запит",
  model_attempt: "Модель готує відповідь",
  tool_attempt: "Агент звертається до інструмента",
  retrieval: "Пошук у документації завершено",
};

const form = document.querySelector("#agent-form");
const question = document.querySelector("#question");
const send = document.querySelector("#send");
const logout = document.querySelector("#logout");
const providerSelect = document.querySelector("#provider");

/** Надсилає поточне питання і завершує його запис у незалежній історії вкладки. */
async function submitQuestion(event) {
  event.preventDefault();
  if (send.disabled) return;
  const text = question.value.trim();
  if (!text) {
    question.value = "";
    question.reportValidity();
    return;
  }

  const session = requestSession();
  const history = questionHistory();
  send.disabled = logout.disabled = providerSelect.disabled = true;
  const exchange = beginQuestion(text);
  const startedAt = performance.now();
  try {
    const response = await askStream(text, { ...session, history }, (data) => {
      exchange.progress.textContent = progressText[data.stage] || "Агент обробляє запит";
      showTrace(exchange, data.trace_id);
    });
    showDuration(exchange, performance.now() - startedAt, response.event === "answer");
    showTrace(exchange, response.data?.trace_id || response.traceId);
    if (response.event === "answer") {
      showAnswer(exchange, response.data);
      rememberAnswer(text, response.data);
      if (question.value.trim() === text) question.value = "";
    } else if (response.status === 401) {
      showLogin("Сесію завершено. Увійдіть знову.");
    } else {
      showError(exchange, response);
    }
  } catch {
    showDuration(exchange, performance.now() - startedAt, false);
    showError(exchange, { data: { message: "Не вдалося завершити запит. Перевірте з’єднання з агентом і спробуйте ще раз." } });
  } finally {
    exchange.progress.textContent = "";
    send.disabled = logout.disabled = providerSelect.disabled = false;
  }
}

form.addEventListener("submit", submitQuestion);
startSession(() => {
  clearConversation();
  question.value = "";
});
