// ВАЖНО: замените домен на ваш домен API Gateway, например:
// https://d5d...apigw.yandexcloud.net/api
const API_BASE = "https://d5dcg59l59u0n6fencp9.laqt4bj7.apigw.yandexcloud.net/api";

function $(id) {
  return document.getElementById(id);
}

function toIsoUtcFromLocalDatetime(value) {
  // input datetime-local -> "YYYY-MM-DDTHH:mm"
  // Будем трактовать как UTC, чтобы проще в учебной работе.
  // Если хотите по локальному — пересчитайте смещение.
  return value ? `${value}:00Z` : "";
}

async function api(path, opts = {}) {
  const url = `${API_BASE}${path}`;
  const controller = new AbortController();
  const t = setTimeout(() => controller.abort(), 15000);
  try {
    const res = await fetch(url, {
      ...opts,
      signal: controller.signal,
      headers: {
        "Content-Type": "application/json",
        ...(opts.headers || {}),
      },
    });
    const text = await res.text();
    let data = null;
    try {
      data = JSON.parse(text);
    } catch {
      data = { raw: text };
    }
    return { ok: res.ok, status: res.status, data, url };
  } catch (e) {
    const msg =
      e && typeof e === "object" && "name" in e && e.name === "AbortError"
        ? "timeout (15s)"
        : String(e);
    return { ok: false, status: 0, data: { error: msg }, url };
  } finally {
    clearTimeout(t);
  }
}

function fmtTs(ts) {
  const d = new Date(ts * 1000);
  return d.toISOString().replace("T", " ").replace("Z", " UTC");
}

function setMsg(el, text) {
  el.textContent = text || "";
}

function apiOkMsg(r) {
  if (r && r.ok) return "Готово";
  const status = r ? r.status : 0;
  const err =
    r && r.data && typeof r.data === "object" && r.data
      ? r.data.error || r.data.message || r.data.raw || "Ошибка"
      : "Ошибка";
  return `Ошибка (${status || "?"}): ${err}`;
}

function renderEvents(list) {
  const root = $("events");
  root.innerHTML = "";
  if (!list || list.length === 0) {
    root.innerHTML = `<div class="hint">Нет мероприятий в выбранном диапазоне.</div>`;
    return;
  }
  for (const e of list) {
    const div = document.createElement("div");
    div.className = "event";
    div.innerHTML = `
      <div class="t">${e.title}</div>
      <div class="m">${fmtTs(e.event_ts)} • ${e.location || "—"}</div>
      <div class="m">${e.description || ""}</div>
    `;
    root.appendChild(div);
  }
}

async function refreshEvents() {
  const msg = $("evMsg");
  setMsg(msg, "Загружаю список…");
  const r = await api("/events?days=30", { method: "GET" });
  setMsg(msg, apiOkMsg(r));
  if (r.ok && r.data && r.data.events) {
    renderEvents(r.data.events);
  }
}

window.addEventListener("DOMContentLoaded", () => {
  $("btnSubscribe").addEventListener("click", async () => {
    const msg = $("subMsg");
    setMsg(msg, "Отправляю…");
    const payload = { name: $("subName").value, email: $("subEmail").value };
    const r = await api("/subscribe", { method: "POST", body: JSON.stringify(payload) });
    setMsg(msg, apiOkMsg(r));
  });

  $("btnAddEvent").addEventListener("click", async () => {
    const msg = $("evMsg");
    setMsg(msg, "Добавляю мероприятие…");
    const payload = {
      title: $("evTitle").value,
      event_time: toIsoUtcFromLocalDatetime($("evTime").value),
      location: $("evLocation").value,
      description: $("evDesc").value,
    };
    const token = $("adminToken").value;
    const r = await api("/events", {
      method: "POST",
      headers: { "X-Admin-Token": token },
      body: JSON.stringify(payload),
    });
    setMsg(msg, r.ok ? "Мероприятие добавлено" : apiOkMsg(r));
    if (r.ok) await refreshEvents();
  });

  $("btnRefresh").addEventListener("click", refreshEvents);

  $("btnDispatch").addEventListener("click", async () => {
    const msg = $("dispatchMsg");
    setMsg(msg, "Запускаю рассылку…");
    const token = $("adminToken").value;
    const daysAhead = parseInt($("daysAhead").value || "7", 10);
    const r = await api("/dispatch", {
      method: "POST",
      headers: { "X-Admin-Token": token },
      body: JSON.stringify({ days_ahead: daysAhead }),
    });
    if (r.ok && r.data && typeof r.data === "object") {
      setMsg(msg, `Рассылка выполнена. Отправлено: ${r.data.sent || 0}`);
    } else {
      setMsg(msg, apiOkMsg(r));
    }
  });

  refreshEvents();
});


