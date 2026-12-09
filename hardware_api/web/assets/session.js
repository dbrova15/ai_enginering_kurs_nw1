const loginForm = document.querySelector("#login-form");
const agentForm = document.querySelector("#agent-form");
const username = document.querySelector("#username");
const password = document.querySelector("#password");
const loginButton = document.querySelector("#login-submit");
const loginStatus = document.querySelector("#login-status");
const providerSelect = document.querySelector("#provider");
const cloudNotice = document.querySelector("#cloud-notice");
const logoutButton = document.querySelector("#logout");
const sessionStatus = document.querySelector("#session-status");
const labels = { ollama: "Ollama", openai: "OpenAI", openrouter: "OpenRouter" };
let token;
let clearResult;

/** Повертає вибраного провайдера й CSRF чинної сесії без збереження в сховищі. */
export function requestSession() {
  return { provider: providerSelect.value, csrf: token };
}

/** Показує форму входу й очищає результати закритої сесії. */
export function showLogin(message = "") {
  token = undefined;
  clearResult();
  agentForm.hidden = true;
  loginForm.hidden = false;
  loginStatus.textContent = message;
  password.value = "";
  username.focus();
}

/** Відображає конфігурацію поточної сесії без автоматичного вибору хмари. */
function showAgent(data) {
  token = data.csrf_token;
  providerSelect.replaceChildren(new Option("Оберіть провайдера", "", true, true));
  for (const provider of data.providers) {
    providerSelect.add(new Option(labels[provider], provider));
  }
  if (data.providers.includes("ollama")) providerSelect.value = "ollama";
  loginForm.hidden = true;
  agentForm.hidden = false;
  sessionStatus.textContent = "";
  updateNotice();
}

/** Показує наслідок явного вибору хмарного провайдера. */
function updateNotice() {
  cloudNotice.hidden = !["openai", "openrouter"].includes(providerSelect.value);
}

/** Читає безпечне повідомлення з HTTP-відповіді та час повтору. */
async function errorText(response) {
  const data = await response.json().catch(() => null);
  const retry = response.headers.get("Retry-After");
  return (data?.message || "Перевірте доступність агента.") +
    (/^\d+$/.test(retry) ? ` Повторіть через ${retry} с.` : "");
}

/** Передає пароль лише під час входу й очищає його після відповіді. */
async function login(event) {
  event.preventDefault();
  loginButton.disabled = true;
  loginStatus.textContent = "";
  try {
    const response = await fetch("/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: username.value.trim(), password: password.value }),
    });
    if (response.ok) showAgent(await response.json());
    else loginStatus.textContent = await errorText(response);
  } catch {
    loginStatus.textContent = "Не вдалося підключитися до агента.";
  } finally {
    password.value = "";
    loginButton.disabled = false;
  }
}

/** Відкликає сесію на сервері, перш ніж очистити стан інтерфейсу. */
async function logout() {
  logoutButton.disabled = true;
  sessionStatus.textContent = "";
  try {
    const response = await fetch("/auth/logout", {
      method: "POST", headers: { "X-CSRF-Token": token },
    });
    if (response.ok || response.status === 401) showLogin();
    else sessionStatus.textContent = await errorText(response);
  } catch {
    sessionStatus.textContent = "Не вдалося завершити сесію. Спробуйте ще раз.";
  } finally {
    logoutButton.disabled = false;
  }
}

/** З’єднує форму з маршрутами авторизації і відновлює сесію після оновлення. */
export async function startSession(onClear) {
  clearResult = onClear;
  loginForm.addEventListener("submit", login);
  logoutButton.addEventListener("click", logout);
  providerSelect.addEventListener("change", updateNotice);
  try {
    const response = await fetch("/auth/session", { cache: "no-store" });
    if (response.ok) showAgent(await response.json());
    else showLogin(response.status === 401 ? "" : await errorText(response));
  } catch {
    showLogin("Не вдалося перевірити сесію.");
  }
}
