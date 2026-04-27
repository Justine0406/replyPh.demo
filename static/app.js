/* ReplyPH demo — vanilla JS, no build step.
   Calls the FastAPI backend on the same origin. */

const API_BASE = "";

const state = {
  sessionId: null,
  userMessageCount: 0,
  briefingGenerated: false,
};

const WELCOME = "Hi po! Welcome sa TechFinds PH 👋 Ako po ang AI assistant ni Kuya Marlon. Anong product po ang hinahanap niyo?";

// --- Generic API helper. Throws an Error with .status on non-2xx. ---
async function api(path, options = {}) {
  const res = await fetch(API_BASE + path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    const msg = data.error || data.detail || `HTTP ${res.status}`;
    const err = new Error(msg);
    err.status = res.status;
    throw err;
  }
  return res.json();
}

// --- Session boot: start a session, populate the business card, drop welcome. ---
async function initSession() {
  appendMessage("assistant", WELCOME);
  try {
    const data = await api("/api/session/start", { method: "POST" });
    state.sessionId = data.session_id;
    setText("bc-name", data.business_name);
    setText("bc-owner", data.owner_name);
    setText("bc-products", data.products_preview.join(", "));
  } catch (err) {
    console.error("Session start failed", err);
    showChatError(`Couldn't start a session — ${err.message}. Reload to retry.`);
    document.getElementById("chat-input").disabled = true;
    document.getElementById("chat-send").disabled = true;
  }
}

// --- Render a chat bubble in the messenger area and scroll to bottom. ---
function appendMessage(role, content) {
  const ts = Date.now();
  const area = document.getElementById("chat-area");

  const wrapper = document.createElement("div");
  wrapper.className = `bubble-wrapper ${role}`;

  const bubble = document.createElement("div");
  bubble.className = `bubble ${role}`;
  bubble.textContent = content;

  const time = document.createElement("div");
  time.className = "bubble-time";
  time.textContent = "just now";
  time.dataset.ts = String(ts);

  wrapper.appendChild(bubble);
  wrapper.appendChild(time);
  area.appendChild(wrapper);
  scrollChatToBottom();
}

function scrollChatToBottom() {
  const area = document.getElementById("chat-area");
  area.scrollTop = area.scrollHeight;
}

// --- Show/hide the 3-dot typing indicator while the AI is thinking. ---
function showTypingIndicator() {
  if (document.getElementById("typing-indicator")) return;
  const area = document.getElementById("chat-area");
  const wrapper = document.createElement("div");
  wrapper.className = "bubble-wrapper assistant";
  wrapper.id = "typing-indicator";
  wrapper.innerHTML =
    '<div class="bubble assistant typing">' +
    '<div class="typing-dots"><span></span><span></span><span></span></div>' +
    "</div>";
  area.appendChild(wrapper);
  scrollChatToBottom();
}

function hideTypingIndicator() {
  const el = document.getElementById("typing-indicator");
  if (el) el.remove();
}

// --- Inline error inside the chat, auto-dismisses after 5s. ---
function showChatError(msg) {
  const area = document.getElementById("chat-area");
  const el = document.createElement("div");
  el.className = "chat-error";
  el.textContent = msg;
  area.appendChild(el);
  scrollChatToBottom();
  setTimeout(() => el.remove(), 5000);
}

// --- Handle a user-sent chat message: optimistic render, call API, show reply. ---
async function sendChat(message) {
  const trimmed = (message || "").trim();
  if (!trimmed) return;
  if (!state.sessionId) {
    showChatError("Session not ready yet — please wait a moment.");
    return;
  }

  const input = document.getElementById("chat-input");
  const sendBtn = document.getElementById("chat-send");

  appendMessage("user", trimmed);
  state.userMessageCount += 1;
  updateBriefingButton();

  input.value = "";
  input.disabled = true;
  sendBtn.disabled = true;
  showTypingIndicator();

  try {
    const data = await api("/api/chat", {
      method: "POST",
      body: JSON.stringify({ session_id: state.sessionId, message: trimmed }),
    });
    hideTypingIndicator();
    appendMessage("assistant", data.reply);
  } catch (err) {
    hideTypingIndicator();
    if (err.status === 429) {
      showChatError("Sandali lang po, ang dami ng buyer ngayon!");
    } else if (err.status === 400) {
      showChatError(`Hmm, ${err.message}`);
    } else {
      showChatError("Hmm, may problema. Try again?");
    }
  } finally {
    input.disabled = false;
    sendBtn.disabled = false;
    input.focus();
  }
}

// --- Briefing button label/state reflects user message count. ---
function updateBriefingButton() {
  const btn = document.getElementById("briefing-btn");
  if (state.userMessageCount >= 3) {
    btn.disabled = false;
    btn.textContent = state.briefingGenerated
      ? "Regenerate briefing"
      : "Generate today's briefing";
  } else {
    btn.disabled = true;
    const remaining = 3 - state.userMessageCount;
    btn.textContent = `Send ${remaining} more message${remaining === 1 ? "" : "s"} to unlock`;
  }
}

// --- Generate the daily briefing from the conversation so far. ---
async function generateBriefing() {
  const btn = document.getElementById("briefing-btn");
  const output = document.getElementById("briefing-output");

  if (state.userMessageCount < 3) {
    output.innerHTML =
      '<div class="hint">Send at least 3 messages first to unlock the briefing.</div>';
    return;
  }

  const originalLabel = btn.textContent;
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span> Generating…';

  try {
    const data = await api("/api/briefing", {
      method: "POST",
      body: JSON.stringify({ session_id: state.sessionId }),
    });
    state.briefingGenerated = true;
    output.innerHTML = `<div class="card briefing-card fade-in"><pre></pre></div>`;
    output.querySelector("pre").textContent = data.briefing;
  } catch (err) {
    if (err.status === 429) {
      output.innerHTML = `<div class="error">Rate limited — wait a moment and try again.</div>`;
    } else {
      output.innerHTML = `<div class="error">${escapeHtml(err.message)}</div>`;
    }
  } finally {
    btn.disabled = false;
    btn.textContent = state.briefingGenerated
      ? "Regenerate briefing"
      : originalLabel;
  }
}

// --- Ask the AI Secretary a question about the day's activity. ---
async function askSecretary(question) {
  const trimmed = (question || "").trim();
  if (!trimmed) return;
  if (!state.sessionId) return;

  const output = document.getElementById("secretary-output");
  output.innerHTML = '<div class="hint"><span class="spinner"></span> Asking AI…</div>';

  try {
    const data = await api("/api/secretary", {
      method: "POST",
      body: JSON.stringify({ session_id: state.sessionId, question: trimmed }),
    });
    const card = document.createElement("div");
    card.className = "card secretary-card fade-in";
    const q = document.createElement("div");
    q.className = "card-q";
    q.textContent = `Q: ${trimmed}`;
    const a = document.createElement("div");
    a.className = "card-a";
    a.textContent = data.answer;
    card.appendChild(q);
    card.appendChild(a);
    output.innerHTML = "";
    output.appendChild(card);
  } catch (err) {
    if (err.status === 429) {
      output.innerHTML = `<div class="error">Rate limited — wait a moment and try again.</div>`;
    } else if (err.status === 400) {
      output.innerHTML = `<div class="error">${escapeHtml(err.message)}</div>`;
    } else {
      output.innerHTML = `<div class="error">Something went wrong. Try again?</div>`;
    }
  }
}

// --- Helpers ---
function setText(id, text) {
  const el = document.getElementById(id);
  if (el) el.textContent = text;
}

function escapeHtml(s) {
  const d = document.createElement("div");
  d.textContent = String(s);
  return d.innerHTML;
}

// Refresh "just now" / "Xm ago" labels on existing bubbles.
function refreshTimestamps() {
  const now = Date.now();
  document.querySelectorAll(".bubble-time").forEach((el) => {
    const ts = parseInt(el.dataset.ts || "0", 10);
    if (!ts) return;
    const diff = (now - ts) / 1000;
    let label;
    if (diff < 5) label = "just now";
    else if (diff < 60) label = `${Math.floor(diff)}s ago`;
    else if (diff < 3600) label = `${Math.floor(diff / 60)}m ago`;
    else label = `${Math.floor(diff / 3600)}h ago`;
    el.textContent = label;
  });
}

// --- Wire up DOM event handlers once the page is parsed. ---
function bindEvents() {
  document.getElementById("chat-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const input = document.getElementById("chat-input");
    sendChat(input.value);
  });

  document.querySelectorAll("#chat-pills .pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      const text = btn.textContent || "";
      document.getElementById("chat-input").value = text;
      sendChat(text);
    });
  });

  document.getElementById("briefing-btn").addEventListener("click", generateBriefing);

  document.getElementById("secretary-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const input = document.getElementById("secretary-input");
    askSecretary(input.value);
  });

  document.querySelectorAll("[data-secretary]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const text = btn.textContent || "";
      document.getElementById("secretary-input").value = text;
      askSecretary(text);
    });
  });

  setInterval(refreshTimestamps, 30000);
}

// --- Boot ---
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", () => {
    bindEvents();
    updateBriefingButton();
    initSession();
  });
} else {
  bindEvents();
  updateBriefingButton();
  initSession();
}
