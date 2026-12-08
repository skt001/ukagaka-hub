# ukagaka-hub

IRCの発言を伺かのゴーストに表示し、必要に応じてVOICEVOXで読み上げるツールです。IRC・HUB・SSTP・VOICEVOXはそれぞれ独立したプロセスとして起動し、別々の端末にも配置できます。

```text
 IRCサーバー ── IRC担当 ──HTTP──> HUB担当 ──HTTP──> SSTP担当 ──SSTP──> SSTP送信先
                 ↑                                  └──HTTP──> VOICEVOX担当 ──> 合成・再生
           IRCクライアント
```

各担当は連携先が停止していても起動できます。IRCからHUBへのイベント送信に失敗してもIRC接続とクライアント口は動き続けます。失敗した依頼はログに記録し、保存・再送しません。重複防止や配送保証はありません。

初めての方は[クイックスタート（Windows向け）](./docs/Quickstart.md)からどうぞ。

## 想定している環境とお願い

このツールは、ご家庭のネットワークでIRCと伺かをつなぐ使い方を想定しています。各担当の待ち受けに認証は設けていません。初期状態では、ご家庭の別の端末からも接続できるよう開いています。

HTTPのファイル操作の対象は、各担当のフォルダの範囲の中だけです。フォルダの外へ出る経路はありません。

お使いのパソコンがルーターを介さずインターネットへ直接つながっている場合は、ファイアウォールなどで外から届かないよう設定してください。サーバーへ配置する場合は、その環境に合わせた制限をお願いします。

この端末の中だけに閉じたい場合は、各担当の `listen_host` と、SSTP・IRCの `client_host` を `127.0.0.1` に設定してください。

## 必要なもの

- Python 3.11以上。外部Pythonパッケージは不要です。**uv推奨**。WSL・WindowsのuvとWindowsのPython Install Managerの導入・選び方は[Pythonの準備と起動方法](./docs/Python-setup.md)を参照してください。
- 表示する場合は、SSTPを受信できる伺かベースウェアとゴースト。
- 読み上げる場合は、VOICEVOX ENGINEと音声出力。`player = "auto"` はWindowsで `winsound`、それ以外で `aplay` を使用します。
- 再生済み音声をMP3で保存する場合は、VOICEVOX担当と同じ環境で、`libmp3lame` 対応の[FFmpeg](https://ffmpeg.org/download.html)を `PATH` に用意します。Windows版とWSL版はそれぞれ別に必要です。FFmpegがない場合もWAVの再生はでき、TXTと再生済みWAVを `done/` に残して警告します。
- IRCを使う場合は、接続先のIRCサーバーと参加するチャンネル。

## はじめに

1. このリポジトリを取得し、そのディレクトリに移動します。
2. 公開されている [sample.ukagaka](./sample.ukagaka) を `.ukagaka` にコピーし、環境に合わせて編集します。

   Linux・WSL:

   ```sh
   cp sample.ukagaka .ukagaka
   ```

   Windows CMD:

   ```cmd
   copy sample.ukagaka .ukagaka
   ```

   主に次の項目を確認してください。

   - `[irc]` の `server`、`port`、`tls`、`nick`、`username`、`channel`。サンプルの `nick` などはコメントなので、固定したい場合は `#` を外して変更します。
   - `[sstp]` の `target_host`、`target_port` を、SSP本体のSSTP受信先に合わせます。サンプルでは待ち受けは `0.0.0.0:9801`、転送先は `127.0.0.1:9821` です。
   - サンプルは `[sstp] use_voicevox = true` です。読み上げない場合は `false` にします。読み上げる場合は `[voicevox] engine` と `main`・`sub` の話者IDも確認します。
   - サンプルの各HTTP担当は `listen_host = "0.0.0.0"` で待ち受け、別端末からも接続できます。この端末の中だけに閉じる場合は、対象の担当を `127.0.0.1` に変更してください。

3. 同一マシンで連携する場合、それぞれ別のターミナルを開き、リポジトリのディレクトリから以下を実行します。VOICEVOXを使わない場合、2つ目は不要です。

   ```sh
   uv run sstp.py
   ```

   ```sh
   uv run voicevox.py
   ```

   ```sh
   uv run hub.py
   ```

   ```sh
   uv run irc.py
   ```

   Windows CMDでも同じ `uv run` コマンドを使えます。音声を使う場合は、VOICEVOX ENGINEも別途起動してください。
4. ブラウザで <http://127.0.0.1:8092/> を開き、SSTPの送信フォームから表示を確認できます。IRCを使う場合はIRCクライアントを `127.0.0.1:16667` に接続します。

同じポートを使う以前のプロセスや、同じニックネームを使うIRC接続は停止してください。各プロセスは Ctrl+C で停止できます。

Windowsの一括起動やVOICEVOXの音声サンプルなどは[補助ツールのREADME](./helper/README.md)を参照してください。

各担当の個別起動では、同じリポジトリの既存担当があればエラーになります。`--replace` を付けると既存担当の停止を待って置き換えます。一括起動は自動的に `--replace` を使います。旧バージョンで起動中の担当は初回のみ手動停止が必要です。詳しくは[補助ツールのREADME](./helper/README.md#起動済み担当の置き換え)を参照してください。

## 設定

各担当は**起動したディレクトリ**の `.ukagaka` を自動で読みます。形式はTOMLです。優先順位は **コマンドライン引数 ＞ 設定ファイル ＞ 組み込み既定値**。ファイルや項目がない場合は既定値を使用します。内容が不正な場合や、明示したファイルが存在しない場合はエラーを表示して終了します。

[sample.ukagaka](./sample.ukagaka) は公開用の設定例です。コピー先の `.ukagaka` はGitの追跡対象外です。パスワードなどをサンプルに書き込んだり、個人用設定を公開したりしないでください。別名の設定ファイルを使う場合は、各担当に `--config 設定ファイル名` を指定します。各オプションは `uv run irc.py --help` のように確認できます。

`.ukagaka` がない場合のIRCサーバーは `dh.ircnet.ne.jp:6697`（TLS）です。未指定のニックネームは、その起動時に生成する英小文字6文字を使います。生成値は起動時にログ表示し、再起動すると変わります。ユーザー名の既定値は `Ukagaka_HUB`、チャンネルの既定値は `["#ukagaka-hub"]` です。各項目を固定するには `[irc]` に記載してください。複数チャンネルは `channel = ["#one", "#two"]` で指定でき、コマンドラインの `--channel` を指定した場合は設定ファイルのチャンネル一覧を置き換えます。IRCパスワード自体は設定ファイルに書かず、必要なら `password_env` で環境変数名を指定します。

SSP本体へのSSTP送信先は既定で `127.0.0.1:9821` です。実際の受信先のポートに合わせてください。VOICEVOX担当は既定で `127.0.0.1:50021` のVOICEVOX ENGINEを使用し、Windowsではwinsound、それ以外ではaplayで再生します。話者ID・エンジン・プレーヤーは `[voicevox]` で変更できます。`uv run ... --help` で各担当のコマンドラインオプションを確認できます。

VOICEVOX担当は `services/voicevox/` 以下の4フォルダを使います。
各フォルダが存在しない場合は、VOICEVOX担当の起動時に自動作成します。

- `txt/`: 合成待ちのTXT。テキストを自然な区切りで約60文字を目安、最大100文字で分割します。
- `wav/`: 再生待ちの分割WAV。名前は `テキストID_スタイルID_000001.wav` のように元のテキストと順番が分かる形式です。
- `mp3/`: FFmpegが使える場合のTXT、再生済みWAV、変換済みMP3。全WAVを再生後、TXT単位の `テキストID_スタイルID.mp3` に32kbpsで結合し、成功したらWAVだけを削除します。
- `done/`: FFmpegが使えない場合のTXT・再生済みWAV、およびTXTに対応しない再生済みWAV。

合成・変換中は一時作業フォルダを使い、中断した作業は次回起動時に復旧または再試行します。処理の安全な公開・移動には、これらのフォルダが同一ファイルシステム上にあり、ハードリンクを作成できる必要があります。変換失敗時はTXT・WAVを `mp3/` に残し、ログに記録します。FFmpegの有無は起動時に確認するため、導入・変更後はVOICEVOX担当を再起動してください。既に `done/` にあるWAVは自動変換しません。旧フォルダに残っているファイルは自動移行しません。再生完了直後の中断時は、移動前のWAVが再生されることがあります。

SSTP担当はVOICEVOX連携が有効な場合（組み込み既定値は有効）に、平文と話者区別をVOICEVOX担当に送ります。SSTP送信先への送信も有効な場合は、スクリプトをそちらにも送ります。無効にするには `[sstp] use_voicevox = false` または `--no-use-voicevox` を使います。送り先の既定は `http://127.0.0.1:8093`、変更するには `[sstp] voicevox_url` または `--voicevox-url` を使います。SSTPと音声の配送キューは独立しており、片方のタイムアウトはもう片方を止めません。各キューはメモリー内で最大256件、失敗・満杯・停止時はログに記録し再送しません。SSTP担当はHUBなしでも使えます。

各担当の外部送信は設定ファイルの各セクション先頭にあるフラグで無効にできます。組み込み既定値は以下のとおりです。

| 設定 | 対象 | 既定値 | CLI |
|---|---|---|---|
| `[irc] use_hub` | IRCからHUBへのイベント送信 | `true` | `--use-hub` / `--no-use-hub` |
| `[hub] use_sstp` | HUBからSSTP担当への送信 | `true` | `--use-sstp` / `--no-use-sstp` |
| `[sstp] use_target` | SSTP担当からSSPなどへの送信 | `true` | `--use-target` / `--no-use-target` |
| `[sstp] use_voicevox` | SSTP担当からVOICEVOX担当への送信 | `true` | `--use-voicevox` / `--no-use-voicevox` |

`use_hub = false` はIRC自体の接続やクライアント口を停止しません。`use_target = false` と `use_voicevox = true` なら表示先に送らず音声のみを送ります。HUBの `use_sstp = false` の場合はHUBの送信APIが503を返し、SSTPの送信先が両方無効の場合はSSTPの送信APIとSSTP受信口が503を返します。ファイル操作は引き続き利用でき、未処理のJSONファイルやSSTPの平文ファイルは保持されます。送信先を再び有効にして再起動すると、残ったファイルの処理が再開されます。設定した各URLなどの形式は送信が無効でも検証されます。

SSTP担当は受信口（既定値は `0.0.0.0:9801` で、外部からも受け付けます）でもSSTPの `SEND` リクエストを受け付けます。これもHTTP APIやファイル入力と同じ既存キューへ入り、VOICEVOXの設定がそのまま適用されます。送信元へはキューへの受付時点で `SSTP/1.1 200 OK` を返すため、SSP本体からの応答を待つ経路ではありません。SSP本体が受け取るポートは既定で `9821` です。待受先と転送先はそれぞれ `[sstp] client_host`・`client_port` と `target_host`・`target_port` で変更できます。

従来の音声中継にも同じスクリプトを送ると二重に読み上げられます。音声のテキスト・WAVは `services/voicevox/` 内のキューとdoneに保存します。合成・再生に失敗するとファイルを残して音声ワーカーを停止し、以後の `/v1/send` と `/health` は503を返します。原因を直して担当を再起動してください。

IRCクライアントは **127.0.0.1:16667** に接続します。Botと同一ニックネームでIRCサーバーへの接続を共有します。他人のチャンネル発言はSSPの `\1`、クライアントから送った発言は `\0` に表示します。他人からのDMも既定で `[DM] 送信者: 本文` としてSSPに表示します。音声中継を使っている場合はDMも読み上げられます。表示・読み上げを避けるにはHUBを `--no-forward-private` 付きで起動してください。IRC担当だけで利用する場合は `--no-use-hub` でイベント送信を無効にできます。

IRCクライアント口の待受先は `[irc] client_host` で変更でき、既定値は `0.0.0.0` です。この端末の中だけに閉じる場合は `127.0.0.1` に変更します。IRCクライアントのパスワード認証、完全なIRCプロキシ、IRCv3機能、WebChat、CTCP自動応答、auto-opは未実装です。Botが切断中のコマンドは保存せず、クライアントに通知します。

IRCサーバーへの接続は `[irc] connect_timeout`（既定15秒）でタイムアウトします。接続失敗時は再試行し、IRC担当のHTTP APIとローカルクライアント口は動作を継続します。

## ブラウザとファイル

各担当の起動中に、HUBは <http://127.0.0.1:8090/>、IRCは <http://127.0.0.1:8091/>、SSTPは <http://127.0.0.1:8092/>、VOICEVOXは <http://127.0.0.1:8093/> を開けます。起動時には設定した待受先・ポートに応じた `Web UI: http://.../` もログに表示します。画面にはAPIの説明と実行フォームがあります。IRCには、チャンネルログを表示して発言できるチャット画面（<http://127.0.0.1:8091/chat.html>）もあります。

リポジトリ直下の `services/` に担当別の `hub/`・`irc/`・`sstp/`・`voicevox/` を置きます。各ディレクトリの `web/` がURLの `/` に対応します。`log/` と `api/` は起動時に作成され、以下のHTTP窓口で操作できます。

| 操作 | URL | 説明 |
|---|---|---|
| GET | `/files/api/`、`/files/log/` | ファイル一覧をJSONで取得 |
| GET | `/files/api/名前.txt`、`/files/log/名前` | ファイルの内容を取得 |
| PUT | `/files/api/名前.txt` | 作成・上書き |
| POST | `/files/api/名前.txt` | 作成・追記 |
| DELETE | `/files/api/名前.txt` | ファイル削除 |

`web/` と `log/` はHTTPから読み取り専用、`api/` は拡張子 `.txt` のファイルのみ操作可能です。汎用ファイル操作は書き込み内容や文字コードを検査せず、バイト列をそのまま保存します。親ディレクトリはあらかじめ作成してください。各領域外へ出るパスやシンボリックリンク経由のアクセスは拒否します。IRCの発言はチャンネルログに保存します。ログは[ログの節](#ログ)を参照してください。

```sh
printf 'hello\n' | curl -X POST --data-binary @- http://127.0.0.1:8090/files/api/example.txt
curl http://127.0.0.1:8090/files/api/example.txt
```

操作対象は各担当の端末上のファイルです。サービス同士でファイルは共有しません。認証はなく、IRCやSSTPの操作もできます。想定している環境については「想定している環境とお願い」を参照してください。

## 中間ファイルによる入力

HUB・SSTP・VOICEVOXはHTTP APIで受け付けたJSONを、それぞれの `api/` 内に追記します。担当が約0.25秒ごとに読み取って処理するため、同じファイルに直接追記しても同じ効果になります。

### 平文ファイル

IRC・SSTP・VOICEVOXの平文入力は、JSONではなくUTF-8の平文ファイルで、`api/text.d/` の中に置きます。1ファイルが1件の入力です。担当はファイル名の順に処理し、完了したファイルから削除します。各画面の平文フォームからも投入できます。`api/text.txt` に書いたファイルは、担当が取り込んで `text.d/` へ移動します。

- IRCは空行を除いて1行ずつ、起動時に最初に指定されたチャンネル宛てのコマンドに変換し、`services/irc/api/command.txt` にJSONとして追記します。行間の書き込み間隔は `--interval` または `[irc] interval` で指定でき、既定は2秒です。実際の送信間隔は保証されません。
- SSTPはファイル全体をエスケープし、改行を `\n` に変換して `\0` と `\e` で囲み、`services/sstp/api/send.txt` にJSONとして追記します。末尾の改行も変換されます。
- VOICEVOXはファイル全体を平文のまま話者0として `services/voicevox/api/send.txt` に追記します。

直接置く場合は、書き終えたファイルを `text.d/` へリネームで入れてください。ファイル名がそのまま処理順になるため、時刻順に並ぶ一意な名前にしてください（UUIDv7など）。HTTPのファイル操作は同一プロセス内で書き込みを同期します。処理中に変更されたファイルや変換に失敗したファイルは残し、ログに記録して同じ内容は再処理しません。内容を変更すると再処理され、既に受付済みの行が重複する場合があります。停止時に処理中だったファイルは再起動後に再処理され、その1ファイル分が重複する場合があります。

### JSON受付

| 担当・API | 中間ファイル | 1行のJSON例 |
|---|---|---|
| HUB `/v1/send` | `services/hub/api/send.txt` | `{"text":"こんにちは"}` |
| HUB `/v1/events/irc` | `services/hub/api/events.txt` | `{"nickname":"alice","target":"#channel","text":"hello","private":false}` |
| SSTP `/v1/send` | `services/sstp/api/send.txt` | `{"script":"\\0こんにちは\\e"}` |
| VOICEVOX `/v1/send` | `services/voicevox/api/send.txt` | `{"text":"こんにちは","scope":0}` |
| IRC コマンド | `services/irc/api/command.txt` | `{"line":"PRIVMSG #channel :hello"}` |

JSONはUTF-8で**1件1行、末尾に改行が必要**です。改行がまだない行は処理せず次の読み取りまで残します。ブラウザでは「ファイル」の例を「追記」してください。

```sh
printf '%s\n' '{"script":"\\0こんにちは\\e"}' >> services/sstp/api/send.txt
```

処理済みとして読み取った行はファイルから取り除きます。不正なJSONや送信失敗はログに記録し、再送しません。処理途中の停止・障害で失われることがあり、配送保証はありません。上書き・削除も未処理データを失う原因になります。HTTP経由のファイル操作は同一プロセス内で同期しますが、外部プログラムによる直接書き込みと読み取りの競合、複数プロセスによる同じファイルの同時操作は保証しません。各担当は同一ディレクトリで1つだけ起動してください。

## 別の端末での配置

各担当の接続先を、その担当が動く端末から見たアドレスで指定します。例: IRC担当の `--hub-url http://HUBのアドレス:8090`、HUB担当の `--sstp-url http://SSTP担当のアドレス:8092`、SSTP担当の `--target-host` と `--voicevox-url http://VOICEVOX担当のアドレス:8093`。各HTTP担当の組み込み `--listen-host` 既定値と公開サンプルは、どちらも `0.0.0.0` です。この端末の中だけに閉じる場合は、対象の担当を `127.0.0.1` に変更します。待受先が loopback でない場合、起動ログに認証がない旨の警告が出ます。HTTP APIには認証・TLSを設けていません。

WSL 2で担当を動かす場合のNAT・mirroredの違い、LANからの接続とファイアウォール設定は[WSLネットワークガイド](./docs/WSL-network.md)を参照してください。

## APIと失敗時の扱い

- HUB: `GET /health`、`POST /v1/events/irc`（`nickname`, `target`, `text`, `private`、任意の `own`）、`POST /v1/send`（`text`）。
- IRC: `GET /health`、`POST /v1/command`（`line`）。接続済みのIRCサーバーに1行送信し、`PRIVMSG` はIRCクライアントからの送信と同様に他のクライアントとHUBへ通知します。成功はサーバーへの送信であり、IRCサーバーでの受理は保証しません。
- SSTP: `GET /health`、`POST /v1/send`（`script`）。
- VOICEVOX: `GET /health`、`POST /v1/send`（`text`, `scope`）。`scope` は0（main）または1（sub）。平文をそのまま読み上げ、さくらスクリプトの解析やSSTP転送は行いません。
- HUB・SSTP・VOICEVOXのHTTP 202は中間ファイルへの受付を示し、送信先の受理・表示・音声再生を保証しません。入力不正は400、ファイル書き込み失敗は500です。その後の送信結果やエラーは各担当のログを確認してください。接続・応答喪失時には先方がすでに受け付けた可能性があります。
- IRCからHUBへ送る前のキューはメモリー内で最大256件です。満杯時・停止時は失われます。

## ログ

各担当の `log/` に3本のログを常に全レベルで記録します。

| ファイル | 内容 |
|---|---|
| `server.log` | 受信（HTTPアクセス、IRCクライアント口） |
| `client.log` | 送信（SSTP送信先・HUB・IRCサーバーなど相手との通信と失敗） |
| `system.log` | 起動・停止・設定・内部エラー |

IRC担当は、参加しているチャンネルの発言を `log/` にチャンネルごとのファイル（`#チャンネル名.log`）でも記録します。形式は一般的なIRCログの形式で、参加から離脱までを1セッションとして `Session Start:` で始め、発言は `[時刻] <nick> 本文`、アクションや参加・離脱などの出来事は `[時刻] * ...` と書きます。自分の発言も含みます。プライベートメッセージは記録しません。

各担当の `api/` にある平文ファイルやJSON受付ファイルを処理する際は、ファイル名と読み取り時刻を `server.log` に INFO で記録します。内容は記録しません。JSON受付ファイルは一度に複数行を読み取ることがあり、その場合は読み取り単位の記録になります。空のポーリングや未完成行は記録しません。

コンソールに出すレベルはログごとに指定します。`--log 種類=レベル` は繰り返せます。種類は `server`・`client`・`system`、レベルは `none`・`error`・`warn`・`info`・`debug`・`all`（`debug` と同じ）です。既定は `server=warn`、`client=warn`、`system=info` です。設定ファイルでは共通の `[log]` に書けます（優先順位は CLI ＞ `.ukagaka` ＞ 既定値）。

```sh
uv run sstp.py --log client=error --log server=none
```

```toml
[log]
client = "info"
```

相手に届かなかった失敗は WARNING、想定外の内部エラーは ERROR で記録します。

`log/` のファイルは、末尾の行数やレベルで絞って取得できます（`log/` のみ。不正な値は400）。

| 例 | 内容 |
|---|---|
| `GET /files/log/client.log?tail=50` | 末尾50行 |
| `GET /files/log/client.log?level=warn` | warn 以上の記録だけ（複数行のメッセージは続きの行も含む） |
| `GET /files/log/client.log?level=warn&tail=50` | warn 以上の記録のうち末尾50件 |

ブラウザでは `/log.html` で3本のログを切り替えて見られます。更新は「取得」ボタンで行い、自動更新はしません。条件はURL（`?file=client&level=warn&tail=100`）に反映されます。共通画面のファイルは `common/` にあります。

## テスト

```sh
uv run --no-project python -m unittest discover -s tests -v
```

テストはローカルの疑似IRC・SSTPを使い、実際のIRCやSSPには接続しません。

## ライセンス

[MIT License](./LICENSE)。
