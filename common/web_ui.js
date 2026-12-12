"use strict";

const service = document.body.dataset.service;
const byId = id => document.getElementById(id);

async function request(url, options, result) {
  try {
    const headers = {"X-Ukagaka-Request": "1", ...(options.headers || {})};
    const response = await fetch(url, {...options, headers});
    result.textContent = `${response.status} ${response.statusText}\n${await response.text()}`;
  } catch (error) {
    result.textContent = `通信に失敗しました: ${error}`;
  }
}

async function withBusy(button, task) {
  if (!button || button.disabled) return;
  button.disabled = true;
  try {
    await task();
  } finally {
    button.disabled = false;
  }
}

for (const el of document.querySelectorAll("[data-listen-port]")) {
  el.textContent = location.port ? `(:${location.port})` : "";
}

const chip = byId("state-chip");
if (chip) {
  const pollState = async () => {
    try {
      const response = await fetch("/health");
      const body = await response.json().catch(() => ({}));
      const ok = response.ok && body.status === "running";
      chip.textContent = ok ? `稼働中（${body.status}）`
                            : `停止中（${body.status || response.status}）`;
      chip.className = ok ? "chip-ok" : "chip-ng";
    } catch {
      chip.textContent = "応答なし";
      chip.className = "chip-unknown";
    }
  };
  pollState();
  setInterval(pollState, 5000);
}

byId("send").addEventListener("click", () => withBusy(byId("send"), async () => {
  if (service === "sstp") {
    await request("/v1/events", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        sender: byId("send-sender")?.value ?? "",
        script: byId("send-value").value
      })
    }, byId("send-result"));
    return;
  }
  const key = {hub: "text", voice: "text", irc: "line"}[service];
  const body = {[key]: byId("send-value").value};
  if (service === "voice") {
    const modelId = byId("voice-model-id")?.value;
    if (!modelId || !Number.isInteger(Number(modelId)) || Number(modelId) < 0) {
      byId("send-result").textContent = "モデルIDを0以上の整数で入力してください。";
      return;
    }
    body.model_id = Number(modelId);
  }
  await request(service === "irc" ? "/v1/command" : "/v1/send", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body)
  }, byId("send-result"));
}));

if (service === "hub") {
  byId("event").addEventListener("click", () => withBusy(byId("event"), () =>
    request("/v1/events/irc", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: byId("event-value").value
    }, byId("event-result"))));
  byId("sstp-event")?.addEventListener("click", () => withBusy(byId("sstp-event"), () =>
    request("/v1/events/sstp", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: byId("sstp-event-value").value
    }, byId("sstp-event-result"))));
}

if (service === "irc" || service === "sstp" || service === "voice") {
  byId("plain-send").addEventListener("click", () => withBusy(byId("plain-send"), async () => {
    const name = String(Date.now()).padStart(16, "0") + "-" +
      Math.random().toString(16).slice(2, 8) + ".txt";
    await request(`/files/api/text.d/${name}`, {
      method: "PUT", body: byId("plain-value").value
    }, byId("plain-result"));
  }));
}

byId("files").innerHTML = `
  <h2>ファイル</h2>
  <p><code>web/</code> はこの画面として配信し、<code>log/</code> は読み取り専用。
  <code>api/</code> は拡張子 <code>.txt</code> のファイルだけ読み書きできます。
  書き込み内容は検査しません。サブディレクトリは先に作成してください。
  画面からの操作は読み取りと追記だけです（作成・上書きと削除は画面に出しません。API自体は残ります）。</p>
  <p><a href="/files/api/">APIファイル一覧</a> · <a href="/files/log/">ログ一覧</a> · <a href="/log.html">ログを見る</a></p>
  <pre>GET /files/{api|log}/ファイル名
PUT /files/api/ファイル名.txt     新規作成・上書き
POST /files/api/ファイル名.txt    追記
DELETE /files/api/ファイル名.txt  削除</pre>
  <label>対象<select id="file-area"><option value="api">api/</option><option value="log">log/</option></select></label>
  <label>ファイル名<input id="file-name" placeholder="example.txt"></label>
  <label>一覧から選ぶ<select id="file-pick"></select></label>
  <p id="file-queue-hint" aria-live="polite"></p>
  <label>内容<textarea id="file-value" rows="5"></textarea></label>
  <button id="file-read">読み取り</button>
  <button id="file-append">追記</button>
  <pre id="file-result" aria-live="polite"></pre>
  <p>認証はありません。公開する場合は別途アクセス制限してください。</p>`;

const examples = {
  hub: {file: "send.txt", body: {text: "こんにちは"}},
  sstp: {file: "events.txt", body: {sender: "", script: "\\0こんにちは\\e"}},
  voice: {file: "send.txt", body: {text: "こんにちは", model_id: 108}}
};
const queueHints = {
  hub: "キューの例は「追記」を使います。これは上のAPIと同じキューへの互換の追記です。1件につきJSONを1行、末尾に改行が必要です。",
  sstp: "キューの例は「追記」を使います。これは上の公開の入口POST /v1/eventsと同じeventsキューへの追記です。send.txtは受け渡しの口と同じキューで、ゴーストだけに届きます。1件につきJSONを1行、末尾に改行が必要です。",
  voice: "キューの例は「追記」を使います。これは上のAPIと同じキューへの互換の追記です。1件につきJSONを1行、末尾に改行が必要です。"
};
if (examples[service]) {
  byId("file-name").value = examples[service].file;
  byId("file-value").value = JSON.stringify(examples[service].body) + "\n";
  const queueHint = document.createElement("p");
  queueHint.textContent = queueHints[service];
  byId("file-result").after(queueHint);
}
const logHint = document.createElement("p");
logHint.textContent = `ログのファイル名（log/ を選んでコピー）: server.log（受信）· client.log（送信）· system.log（内部）`;
byId("file-result").after(logHint);

function fileUrl() {
  return `/files/${byId("file-area").value}/` +
    byId("file-name").value.split("/").map(encodeURIComponent).join("/");
}

function updateQueueHint() {
  const name = byId("file-name").value.split("/").pop();
  const hints = {
    hub: {
      "send.txt": "このファイルはキューです。上のPOST /v1/sendと同じキューへの互換の追記です。「追記」を使ってください。",
      "events.txt": "このファイルはキューです。上のPOST /v1/events/ircと同じキューへの互換の追記です。「追記」を使ってください。",
      "sstp_events.txt": "このファイルはキューです。上のPOST /v1/events/sstpと同じキューへの互換の追記です。「追記」を使ってください。"
    },
    sstp: {
      "send.txt": "このファイルはキューです。受け渡しの口POST /v1/sendと同じキューで、ゴーストだけに届きます。読み上げには上の公開の入口POST /v1/eventsを使ってください。",
      "events.txt": "このファイルはキューです。上の公開の入口POST /v1/eventsと同じキューへの追記です。use_hubが有効なときにHUB担当へ届きます。「追記」を使ってください。"
    },
    irc: {
      "command.txt": "このファイルはキューです。上のPOST /v1/commandと同じ宛先へ非同期で届く互換の追記です。「追記」を使ってください。"
    },
    voice: {
      "send.txt": "このファイルはキューです。上のPOST /v1/sendと同じキューへの互換の追記です。「追記」を使ってください。"
    }
  };
  const hint = hints[service]?.[name] || "";
  byId("file-append").classList.toggle("primary", Boolean(hint));
  byId("file-queue-hint").textContent = hint;
}

async function refreshFileList() {
  const area = byId("file-area").value;
  try {
    const response = await fetch(`/files/${area}/`);
    const body = await response.json().catch(() => ({}));
    const pick = byId("file-pick");
    pick.replaceChildren();
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "一覧から選ぶ…";
    pick.append(placeholder);
    for (const name of body.files || []) {
      const option = document.createElement("option");
      option.value = name;
      option.textContent = name;
      pick.append(option);
    }
  } catch {
    // The name field still works without the list.
  }
  updateQueueHint();
}

byId("file-area").addEventListener("change", refreshFileList);
byId("file-pick").addEventListener("change", event => {
  if (event.target.value) {
    byId("file-name").value = event.target.value;
    updateQueueHint();
  }
});
byId("file-name").addEventListener("input", updateQueueHint);
refreshFileList();

for (const [id, method] of [["file-read", "GET"], ["file-append", "POST"]]) {
  byId(id).addEventListener("click", () => withBusy(byId(id), async () => {
    const options = {method};
    if (method === "POST") options.body = byId("file-value").value;
    await request(fileUrl(), options, byId("file-result"));
  }));
}
