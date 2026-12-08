"use strict";

const byId = id => document.getElementById(id);
const LINE = /^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) (DEBUG|INFO|WARNING|ERROR|CRITICAL) (.*)$/;

function query() {
  const params = new URLSearchParams();
  if (byId("log-level").value) params.set("level", byId("log-level").value);
  if (byId("log-tail").value) params.set("tail", byId("log-tail").value);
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
      lines.append(row(`${response.status} ${text}`));
      return;
    }
    const rows = text.split("\n");
    if (rows.at(-1) === "") rows.pop();
    lines.append(...(rows.length ? rows.map(row) : [row("(該当する行はありません)")]));
  } catch (error) {
    lines.replaceChildren(row(`通信に失敗しました: ${error}`));
  }
}

const initial = new URLSearchParams(location.search);
if (["server", "client", "system"].includes(initial.get("file"))) byId("log-file").value = initial.get("file");
if (initial.has("level")) byId("log-level").value = initial.get("level");
if (initial.has("tail")) byId("log-tail").value = initial.get("tail");
byId("log-fetch").addEventListener("click", fetchLog);
fetchLog();
