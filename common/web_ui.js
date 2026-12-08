"use strict";

const service = document.body.dataset.service;
const byId = id => document.getElementById(id);

async function request(url, options, result) {
  try {
    const response = await fetch(url, options);
    result.textContent = `${response.status} ${response.statusText}\n${await response.text()}`;
  } catch (error) {
    result.textContent = `通信に失敗しました: ${error}`;
  }
}

byId("send").addEventListener("click", () => {
  const key = {hub: "text", sstp: "script", voicevox: "text", irc: "line"}[service];
  const body = {[key]: byId("send-value").value};
  if (service === "voicevox") body.scope = Number(byId("voice-scope").value);
  request(service === "irc" ? "/v1/command" : "/v1/send", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body)
  }, byId("send-result"));
});

if (service === "hub") {
  byId("event").addEventListener("click", () => request("/v1/events/irc", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: byId("event-value").value
  }, byId("event-result")));
}

if (service === "irc" || service === "sstp" || service === "voicevox") {
  byId("plain-send").addEventListener("click", () => {
    const name = String(Date.now()).padStart(16, "0") + "-" +
      Math.random().toString(16).slice(2, 8) + ".txt";
    request(`/files/api/text.d/${name}`, {
      method: "PUT", body: byId("plain-value").value
    }, byId("plain-result"));
  });
}

byId("files").innerHTML = `
  <h2>ファイル</h2>
  <p><code>web/</code> はこの画面として配信し、<code>log/</code> は読み取り専用。
  <code>api/</code> は拡張子 <code>.txt</code> のファイルだけ読み書きできます。
  書き込み内容は検査しません。サブディレクトリは先に作成してください。</p>
  <p><a href="/files/api/">APIファイル一覧</a> · <a href="/files/log/">ログ一覧</a> · <a href="/log.html">ログを見る</a></p>
  <pre>GET /files/{api|log}/ファイル名
PUT /files/api/ファイル名.txt     新規作成・上書き
POST /files/api/ファイル名.txt    追記
DELETE /files/api/ファイル名.txt  削除</pre>
  <label>対象<select id="file-area"><option value="api">api/</option><option value="log">log/</option></select></label>
  <label>ファイル名<input id="file-name" placeholder="example.txt"></label>
  <label>内容<textarea id="file-value" rows="5"></textarea></label>
  <button id="file-read">読み取り</button>
  <button id="file-write">作成・上書き</button>
  <button id="file-append">追記</button>
  <button id="file-delete" class="danger">削除</button>
  <pre id="file-result" aria-live="polite"></pre>
  <p>認証はありません。公開する場合は別途アクセス制限してください。</p>`;

const examples = {
  hub: {file: "send.txt", body: {text: "こんにちは"}},
  sstp: {file: "send.txt", body: {script: "\\0こんにちは\\e"}},
  voicevox: {file: "send.txt", body: {text: "こんにちは", scope: 0}}
};
if (examples[service]) {
  byId("file-name").value = examples[service].file;
  byId("file-value").value = JSON.stringify(examples[service].body) + "\n";
  const queueHint = document.createElement("p");
  queueHint.textContent = "キューの例は「追記」を使います。1件につきJSONを1行、末尾に改行が必要です。上書き・削除すると未処理データを失う場合があります。";
  byId("file-result").after(queueHint);
}
const logHint = document.createElement("p");
logHint.textContent = `ログのファイル名（log/ を選んでコピー）: server.log（受信）· client.log（送信）· system.log（内部）`;
byId("file-result").after(logHint);

function fileUrl() {
  return `/files/${byId("file-area").value}/` +
    byId("file-name").value.split("/").map(encodeURIComponent).join("/");
}
for (const [id, method] of [["file-read", "GET"], ["file-write", "PUT"],
                             ["file-append", "POST"], ["file-delete", "DELETE"]]) {
  byId(id).addEventListener("click", () => {
    if (method === "DELETE" && !confirm("このファイルを削除しますか？")) return;
    const options = {method};
    if (method === "PUT" || method === "POST") options.body = byId("file-value").value;
    request(fileUrl(), options, byId("file-result"));
  });
}
