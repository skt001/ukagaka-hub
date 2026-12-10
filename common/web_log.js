"use strict";

const byId = id => document.getElementById(id);
const LINE = /^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) (DEBUG|INFO|WARNING|ERROR|CRITICAL) (.*)$/;
let lastText = "";
let timer = null;

function query() {
  const params = new URLSearchParams();
  if (byId("log-level").value) params.set("level", byId("log-level").value);
  if (byId("log-tail").value) params.set("tail", byId("log-tail").value);
  if (byId("log-q").value) params.set("q", byId("log-q").value);
  return params;
}

function row(text) {
  const div = document.createElement("div");
  const match = LINE.exec(text);
  if (!match) {
    div.className = "log-row log-continued";
    div.textContent = text;
    return div;
  }
  div.className = `log-row log-${match[2]}`;
  for (const [cls, value] of [["log-time", match[1]], ["log-level", match[2]], ["log-text", match[3]]]) {
    const span = document.createElement("span");
    span.className = cls;
    span.textContent = value;
    div.append(span);
  }
  return div;
}

async function fetchLog() {
  const params = query();
  const file = byId("log-file").value;
  const shown = new URLSearchParams(params);
  shown.set("file", file);
  history.replaceState(null, "", `?${shown}`);
  const url = `/files/log/${file}.log` + (params.size ? `?${params}` : "");
  byId("log-url").textContent = `GET ${url}`;
  const lines = byId("log-lines");
  try {
    const response = await fetch(url);
    const text = await response.text();
    lines.replaceChildren();
    if (!response.ok) {
      lastText = text;
      lines.append(row(`${response.status} ${text}`));
      return;
    }
    lastText = text;
    const rows = text.split("\n");
    if (rows.at(-1) === "") rows.pop();
    lines.append(...(rows.length ? rows.map(row) : [row("(該当する行はありません)")]));
  } catch (error) {
    lastText = "";
    lines.replaceChildren(row(`通信に失敗しました: ${error}`));
  }
}

function restartAuto() {
  if (timer !== null) clearInterval(timer);
  timer = byId("log-auto").checked
    ? setInterval(fetchLog, Number(byId("log-interval").value) * 1000)
    : null;
}

const initial = new URLSearchParams(location.search);
if (["server", "client", "system"].includes(initial.get("file"))) byId("log-file").value = initial.get("file");
if (initial.has("level")) byId("log-level").value = initial.get("level");
if (initial.has("tail")) byId("log-tail").value = initial.get("tail");
if (initial.has("q")) byId("log-q").value = initial.get("q");
byId("log-fetch").addEventListener("click", fetchLog);
byId("log-full").addEventListener("click", () => {
  byId("log-tail").value = "";
  fetchLog();
});
byId("log-copy").addEventListener("click", async event => {
  const button = event.currentTarget;
  try {
    await navigator.clipboard.writeText(lastText);
    button.textContent = "コピーしました";
  } catch {
    const area = document.createElement("textarea");
    area.value = lastText;
    document.body.append(area);
    area.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch { ok = false; }
    area.remove();
    button.textContent = ok ? "コピーしました" : "コピーに失敗しました";
  }
  setTimeout(() => { button.textContent = "コピー"; }, 1500);
});
byId("log-download").addEventListener("click", () => {
  const blob = new Blob([lastText], {type: "text/plain;charset=utf-8"});
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = `${byId("log-file").value}.log`;
  link.click();
  URL.revokeObjectURL(link.href);
});
byId("log-auto").addEventListener("change", restartAuto);
byId("log-interval").addEventListener("change", restartAuto);
fetchLog();
