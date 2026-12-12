# ukagaka-next

ukagaka-next は、伺か（ゴースト）まわりのやり取りを小さな担当に分けたプログラムです。
IRC の発言、SSTP のスクリプト、平文テキスト、VOICEVOX による読み上げを相互に届けます。
担当は HUB、IRC、SSTP、VOICE の四つです。
外部の部品は要らず、Python 3.11 以上だけで動きます。
音声を使う場合だけ、別途 VOICEVOX ENGINE が必要です。

> **先に読んでください。**
> このプログラムには認証がありません。
> 既定の待ち受けは全てのインターフェイスです。
> インターネットへ直接公開しないでください。
> 詳しくは「セキュリティ上の注意」を読んでください。

## できること

- IRC サーバーに接続してチャンネル発言をゴーストへ表示し、読み上げます。
- SSTP で送られたさくらスクリプトをゴースト、読み上げ、IRC チャンネルへ届けます。
- 平文テキストをゴースト表示と読み上げに使います。
- VOICEVOX ENGINE で文章を合成し、PC のスピーカーから再生します。
- 話者番号付きの平文、またはスクリプトそのままの形で、SSTP の出来事を IRC に届けます。
- ローカル口から IRC クライアントを簡易なサーバーの形で繋げます。
- 各担当の管理画面、状態確認、ログ表示、ファイル操作をブラウザで行えます。

## 動作環境

| 項目 | 条件 |
| --- | --- |
| Python | 3.11 以上 |
| 外部ライブラリ | 不要 |
| uv | 任意。使うと `uv run hub.py` の形で起動できます |
| VOICEVOX ENGINE | 音声を使う場合に必要です |
| 音声プレーヤー | Windows は標準の再生、Linux は `aplay`、または任意の実行ファイル |
| ffmpeg | 音声を MP3 に変換する場合だけ必要です |
| OS | Linux、WSL、Windows で使えます |

Windows には BAT の補助ツールがあります。
Linux と WSL にはシェルの補助ツールがあります。

## クイックスタート

### 1. 設定を用意する

リポジトリの直下で、PC 内だけで使う設定例をコピーします。

```sh
cp sample-local.ukagaka .ukagaka
```

この設定は各担当の待ち受けを `127.0.0.1` に絞ります。
組み込みの既定値とは異なります。
既定の待ち受けは `0.0.0.0` です。

`.ukagaka` の `[irc]` 節で、接続先サーバー、ポート、ニックネーム、チャンネルを書き換えてください。
パスワードは直書きせず、環境変数の名前を指定します。

```toml
[irc]
server = "irc.example.net"
port = 6697
tls = true
nick = "uka_hub"
channel = ["#ukagaka-hub"]
password_env = "IRC_PASSWORD"
```

SASL を使う場合は、`sasl_account` と `sasl_password_env` を指定します。
実行前に環境変数を設定してください。

```sh
export IRC_PASSWORD='your-password'
```

ニックネームを省略すると、英小文字六文字のランダムなニックネームが生成されます。

### 2. VOICEVOX ENGINE を用意する

音声を使う場合は、VOICEVOX ENGINE を先に起動してください。
既定の接続先は `http://127.0.0.1:50021` です。

VOICE 担当は起動時に ENGINE の話者一覧を確認しません。
モデル ID が ENGINE に無い場合は、その対象の合成が失敗します。
失敗は従来どおり対象ごとに記録されます。

Windows や Linux の補助ツールで ENGINE を開く手順は「補助ツール」にあります。

### 3. 担当を起動する

四つの担当を別々のターミナルで起動します。

```sh
uv run hub.py
uv run sstp.py
uv run irc.py
uv run voice.py
```

uv が無い場合は、Python 3.11 以上で同じファイルを直接実行できます。

```sh
python3 hub.py
python3 sstp.py
python3 irc.py
python3 voice.py
```

Linux と WSL では一括起動もできます。

```sh
bash helper/start-services.sh
```

Windows では `helper/windows/単一Windowで開く.bat`、または `helper/windows/複数Windowで開く.bat` を使えます。
詳しい手順は [helper/README.md](helper/README.md) にあります。

起動順は固定ではありません。
ただし、配送は再試行しません。
相手が起動する前に届いた出来事は失敗として数えられます。
出来事を流し始める前に、四担当と ENGINE とゴーストの準備を済ませることを勧めます。

### 4. 動作確認をする

ブラウザで各担当の管理画面を開きます。

- HUB: `http://127.0.0.1:8090/`
- IRC: `http://127.0.0.1:8091/`
- SSTP: `http://127.0.0.1:8092/`
- VOICE: `http://127.0.0.1:8093/`

状態確認の入口は各担当の `/health` です。

```sh
curl http://127.0.0.1:8090/health
curl http://127.0.0.1:8091/health
curl http://127.0.0.1:8092/health
curl http://127.0.0.1:8093/health
```

Linux と WSL では `uv run helper/check.py` で、四担当と ENGINE をまとめて確認できます。

## ポート一覧

| 区分 | 既定のポート | 説明 |
| --- | --- | --- |
| HUB の HTTP 待ち受け | 8090 | 配送の入口と管理画面 |
| IRC の HTTP 待ち受け | 8091 | IRC 担当の管理画面と API |
| SSTP の HTTP 待ち受け | 8092 | SSTP 担当の管理画面と API |
| VOICE の HTTP 待ち受け | 8093 | VOICE 担当の管理画面と API |
| SSTP の TCP 入力待ち受け | 9801 | 生 SSTP と SSTP over HTTP の入力口 |
| IRC のローカル口待ち受け | 16667 | ローカル IRC クライアント向けの口 |
| ゴーストへの送信先 | 9821 | SSTP 送信先の既定ポートです |
| VOICEVOX ENGINE への接続先 | 50021 | 音声合成の接続先です |
| IRC サーバーへの接続先 | 6697 | 設定例の IRC サーバーのポートです |

待ち受けの既定ホストは `0.0.0.0` です。
ゴーストへの送信先と ENGINE の既定ホストは `127.0.0.1` です。
`sample-local.ukagaka` は待ち受けを `127.0.0.1` に変えます。
設定例の違いは待ち受けだけです。

## しくみと配送の規則

配送の中心は HUB 担当です。
各担当への直接の入口も使えます。
各担当は JSON の一行をキューに追記して受け付け、別の作業スレッドが順に処理します。
HTTP の受理は「キューに入った」意味です。
配送の完了を保証しません。

| 起点 | 届く先 | 備考 |
| --- | --- | --- |
| IRC の発言 | SSTP、VOICE | 自分の発言は `\0`、他人の発言は `\1` の話者で届けます |
| SSTP の出来事 | SSTP、VOICE、IRC | IRC への形は `irc_mode` で選びます |
| 平文テキストの送信 | SSTP、VOICE | HUB の `/v1/send` を使います |
| SSTP 担当への直接送信（`/v1/events`） | SSTP、VOICE、IRC | HUB 担当を経由します |
| SSTP 担当への受け渡しの口（`/v1/send`） | ゴーストだけ | HUB 担当からの受け渡し用です |
| VOICE 担当への直接送信 | 読み上げだけ | HUB を経由しません |
| IRC 担当への直接送信 | 指定した宛先だけ | PRIVMSG として送ります |

配送先は設定で無効にできます。
配送に失敗した場合、その出来事は再試行されません。
失敗はログに残り、`/health` の失敗件数に数えられます。

さくらスクリプトは、話者の切り替えを見るために区間に分けられます。
認識するのは `\0` と `\1` と `\h[スタイルIDの数字]` です。
`\0` と `\1` は範囲の切り替えです。
`\h[数字]` の数字は直接のモデル ID です。
`\\` と `\%` は文字に直され、`\n` は改行になります。
その他のタグは、読み上げと IRC の平文表示では取り除かれます。
IRC への平文表示では、切り替えの数字をそのまま示します。

## 各担当の機能

### HUB 担当

入口は次の三つです。

- `POST /v1/events/irc` は IRC の出来事を受け付けます。
- `POST /v1/events/sstp` は SSTP の出来事を受け付けます。
- `POST /v1/send` は平文テキストを受け付けます。

IRC の出来事は SSTP と VOICE へ届けます。
IRC へは戻しません。
自分の発言も同じ形で届けます。

プライベートメッセージは `forward_private` が有効なときだけ届けます。
既定は有効です。
自分の発言はこの条件が無効でも届けます。

SSTP の出来事は SSTP と VOICE と IRC へ届けます。

読み上げの話者は HUB 担当が決めます。
範囲の 0 は `voice_scope_0` のモデル ID に置き換えます。
範囲の 1 は `voice_scope_1` のモデル ID に置き換えます。
既定は 108 と 3 です。
`\h[数字]` の数字は置き換えず、そのままモデル ID として VOICE 担当へ送ります。
なのでモデル ID の 0 を指定したいときは `\h[0]` を使います。
モデル ID の 1 を指定したいときは `\h[1]` を使います。
タグの無い文は範囲の 0 から始まります。

IRC への形は `irc_mode` で選びます。
既定の `plain` は送信者名と話者番号付きの平文行を送ります。
`raw` はさくらスクリプトをそのまま送ります。
`raw` はデバッグ用の形です。

IRC への送信は `irc_interval` の間隔を空けます。
既定は 1 秒です。
0 のときは間隔を空けません。
長い行は IRC の 512 バイトの枠に合わせて分割します。

HUB 担当はキューを三つ持ちます。
`send.txt` は平文テキスト用です。
`events.txt` は IRC の出来事用です。
`sstp_events.txt` は SSTP の出来事用です。

`/health` は有効な配送先、接続先の URL、キューに残る行数、成功件数と失敗件数を返します。

### IRC 担当

上流の IRC サーバーへ TLS あり、または TLS なしで接続します。
既定の接続先は `dh.ircnet.ne.jp:6697` で、TLS は有効です。

接続の流れは次のとおりです。

- `password_env` が指定された場合は `PASS` を送ります。
- `CAP LS 302` で機能を確認します。
- SASL PLAIN が使えてパスワードがある場合は SASL で認証します。
- `NICK` と `USER` を送って登録します。
- ニックネームが使われていた場合は末尾に `_` を足して試し直します。
- 登録が済んだら設定したチャンネルへ参加します。

切断された場合は再接続します。
待ち時間は 1 秒から始まり、倍々で最大 30 秒になります。
60 秒間上流から応答が無い場合は `PING` を送り、それでも応答が無ければ再接続します。

サーバーが伝えた `CASEMAPPING`、`CHANTYPES`、`PREFIX`、`CHANMODES`、`STATUSMSG`、`NICKLEN` を追跡します。
参加チャンネル、メンバー、メンバーへの印、チャンネルのモード、トピックを状態として持ちます。
この状態は `GET /v1/state` で確認でき、IRC のチャット画面でも使います。
チャット画面は IRC 担当の `/chat.html` です。
チャンネルログを見ながら発言でき、トピックとメンバーと DM も見られます。

チャンネルの発言と出来事は mIRC 形式のチャンネルログに残ります。
ログは `services/irc/log/` の下にチャンネルごとのファイルで作られます。
1 メガバイトを超える場合は回転します。

プライベートメッセージはファイルに保存しません。
相手ごと最大 100 件、全体で最大 500 件をメモリに持ちます。
`CTCP ACTION` はチャンネルログと DM のメモリに行動として記録します。
ACTION は HUB への出来事にはしません。
その他の CTCP は記録もしません。

ローカル口は簡易な IRC サーバーとして振る舞います。
既定の待ち受けは `0.0.0.0:16667` です。
ローカルの IRC クライアントは `NICK` と `USER` を送って接続します。
登録後、参加中のチャンネルの一覧とメンバーが送られます。
ローカルクライアントの発言は上流へ送られます。
上流の発言はローカルクライアントへ中継されます。
ローカルクライアントが一人もいない間は、自動で AWAY を付けます。
`away_timeout` の間に 305 または 306 が返らない場合は、保留状態を消します。

次の自動 BOT 機能は既定で全て無効です。
設定の `auto`、または `--auto` で有効にします。
`--auto` を一つでも指定すると、設定の `auto` は置き換わります。

- `rejoin` は KICK された設定チャンネルへ再参加を試みます。
- 再参加の間隔は `rejoin_delay` から倍々で伸びます。
- 上限は 300 秒と基準値のうち大きい方です。
- 再参加の試行回数は `rejoin_max_attempts` が上限です。
- 既定は 10 秒、最大 5 回です。
- 0 を指定すると再参加しません。
- `join-invite` は信頼するニックネームからの招待でチャンネルへ参加します。
- 招待の冷却時間は `invite_cooldown` です。
- 既定は 60 秒です。
- `op` は信頼するニックネームが参加したときに OP を渡します。
- 自分が OP を持っている場合だけ行います。
- `op-retake` は設定チャンネルで自分だけになり OP が無い場合に、退出して再参加し直します。

`op` と `join-invite` が使う信頼するニックネームは `.narutors` から読みます。
一行に一つのニックネームを書きます。
探す順序は設定ファイルのあるフォルダ、カレントフォルダ、ホームフォルダです。

IRC 担当の HTTP の入口は次のとおりです。

- `POST /v1/send` は宛先と本文だけを受け付け、PRIVMSG として送ります。
- 参加していないチャンネル宛先は 400 を返します。
- 未接続の場合は 503 を返します。
- `POST /v1/command` は任意の IRC 行を上流へ送ります。
- この二つの待ち時間は `command_timeout` です。
- 既定は 10 秒です。
- `GET /v1/state` は接続状態、チャンネル、メンバー、トピック、DM を返します。
- `/health` は接続状態、ニックネーム、参加チャンネル、AWAY の保留、キューの滞留を返します。

平文ファイルは直接 IRC へ送れます。
`services/irc/api/text.txt` に書くと、最初に設定されたチャンネルへ一行ずつ送ります。
送信間隔は `interval` です。
既定は 2 秒です。

### SSTP 担当

ゴーストへ SSTP/1.1 の `SEND` を送ります。
既定の送信先は `127.0.0.1:9821` です。
送信者名は `sender` です。
既定は `UkagakaHub` です。
文字コードは `charset` です。
既定は `UTF-8` です。
ゴーストが 200 以外を返すと配送は失敗します。

入口は次のとおりです。

- `POST /v1/events` はスクリプトを受け付け、HUB 担当へ送ります。
- 項目は `script` だけです。`sender` は任意です。
- `use_hub` を無効にすると、ゴーストへ直接送ります。
- 両方が無効な場合は 503 を返します。
- `POST /v1/send` はスクリプトを受け付け、ゴーストへ直接送ります。
- この口は HUB 担当からの受け渡し用です。
- 読み上げには使えません。
- TCP の 9801 番は生 SSTP の `SEND` と `NOTIFY` を受け付けます。
- 同じ口で SSTP over HTTP も受け付けます。
- HTTP の経路は `POST /api/sstp/v1` です。
- 本文の長さは `Content-Length` で判定します。
- 末尾の空行が無くても受け付けます。
- `Charset` ヘッダーで本文を解読します。
- 既定は UTF-8 です。

TCP から受けた出来事は、既定で HUB 担当へ送ります。
HTTP の公開の入口 `POST /v1/events` も同じ形です。
表示先と読み上げと IRC へは、HUB 担当が届けます。
`use_hub` を無効にすると、ゴーストへの表示だけを行います。

平文ファイルも扱えます。
`services/sstp/api/text.txt` に書くと `\0` と `\e` で囲んだスクリプトになります。
送信者は空になり、話者は 0 だけになります。
なのでスクリプトの意味は保たれません。
`use_hub` が有効なときは HUB 担当へ送ります。
無効なときはゴーストへ直接送ります。
どちらも無効なときは、ファイルは処理されずに残ります。

`/health` は有効な転送先、HUB の接続先、キューの滞留、成功件数と失敗件数を返します。

### VOICE 担当

VOICEVOX ENGINE の `/audio_query` と `/synthesis` を使って音声を合成します。
長い文章は約 60 文字を目安に文や区切りで分割します。
URL の途中で切らないようにします。

話者の選び方は次のとおりです。

- VOICE 担当の入口では、すべてのモデル ID が直接指定できます。
- `model_id` の 0 はモデル ID の 0 のまま使われます。
- `model_id` の 1 はモデル ID の 1 のまま使われます。
- 置き換えは VOICE 担当では行われません。
- 範囲からモデル ID への置き換えは HUB 担当が行います。
- 平文ファイルの投入では、指定の欄がありません。
- 平文ファイルは `default_model_id` のモデル ID で読み上げます。
- `default_model_id` の既定は 108 です。

再生は順番に行われます。
既定のプレーヤーは Windows では標準の再生、Linux では `aplay` です。
`player` に実行ファイル名、またはパスを指定できます。
指定できるのは実行ファイル一つだけです。
引数は付けられません。

合成の待ち時間は `engine_timeout` です。
既定は 120 秒です。
再生の待ち時間は `player_timeout` です。
既定は 600 秒です。
処理の間隔は `interval` です。
既定は 1 秒です。

キューでは内部の ID とスタイル ID から作る名前を使います。
合成中の作業は一時フォルダに置かれます。
途中で止まった場合は、起動時に不完全な作業を破棄して作り直します。
合成が済んだ作業は公開し直します。

再生が済んだ音声の扱いは設定で変わります。

- 既定では、再生済みの音声は破棄します。
- `keep_voice_file` を有効にすると `done` フォルダに残します。
- `convert_to_mp3` を有効にすると、再生済みの音声を一つに繋げて MP3 にします。
- MP3 への変換には ffmpeg と `libmp3lame` のエンコーダが必要です。
- 変換できない場合は警告を出し、MP3 にせずに `done` へ残します。

合成や再生に失敗すると、対象は残ります。
音声ワーカーは停止し、`/health` は 503 を返します。
ENGINE やプレーヤーを直してから、VOICE 担当を再起動してください。

平文ファイルも読み上げられます。
`services/voice/api/text.txt` に書くと、`default_model_id` の話者で読み上げます。

入口は `POST /v1/send` です。
項目は `text` と `model_id` だけです。
202 はキューに入った意味です。
合成と再生の完了を保証しません。

`/health` は音声ワーカーの状態、ENGINE の接続先、プレーヤー、合成待ち、再生待ち、規格外ファイルの件数を返します。

### 共通の基盤

設定は TOML です。
探す順序は `--config` の指定、カレントフォルダの `.ukagaka`、ホームフォルダの `~/.ukagaka` です。
`--config` で明示したファイルが無い場合はエラーになります。
明示しなかった場合は、最初に見つかったファイルを使います。
見つからなければ組み込みの既定値だけで起動します。

設定ファイルには `[irc]`、`[hub]`、`[sstp]`、`[voice]`、`[log]` の節だけを書けます。
未知の節や未知の項目はエラーになります。
各担当は自分の節だけを読みます。
設定値の優先順位は、コマンド行、設定ファイル、組み込みの既定値の順です。

各担当は同じリポジトリの中で二重に起動できません。
`--replace` を付けると、同じリポジトリの同じ担当に停止を要求して起動し直します。
30 秒以内に止まらなければエラーになります。
無関係なプロセスは止めません。
Linux の一括起動と Windows の担当用 BAT は `--replace` を付けて起動します。

ログは三つの系統に分かれます。
`server`、`client`、`system` です。
ファイルは `services/<担当>/log/` の下に置かれます。
各ファイルは 1 メガバイトで回転し、3 世代の控えを残します。
コンソールへの出力レベルは `--log` か `[log]` 節で変えられます。
既定は server が warn、client が warn、system が info です。
ファイルには常に全てを記録します。

ブラウザの管理画面は各担当の `/` から開けます。
ログ画面は `/log.html` です。
ログは末尾の行数、レベル、キーワードで絞り込めます。
全体管理画面は `helper/全体管理画面.html` にあります。

ファイル操作の入口は `/files/api/` と `/files/log/` です。
一覧、取得、置換、追記、削除ができます。
`api` の下では `.txt` のファイルだけを扱います。
キューファイルへの直接の追記は、同じキューへの互換の追記です。
別のキューへの追記は別の入口です。
通常の送信は API を使ってください。

平文ファイルの投入は `api/text.d/` のスプールでも行えます。
スプールを使う担当は SSTP、IRC、VOICE です。
古い `api/text.txt` は自動でスプールへ移されます。
処理が済んだファイルは削除されます。
処理中に変更されたファイルは、次に変更されるまで残ります。

担当同士の HTTP 通信では、環境変数のプロキシ設定を使いません。
設定した接続先へ直接届きます。

## 主な HTTP API

キューへ入れる API は 202 を返します。
202 は受け付けた意味です。
配送の完了を保証しません。

| 経路 | 入力 | 届く先 |
| --- | --- | --- |
| `POST http://127.0.0.1:8090/v1/send` | `text` | SSTP と VOICE |
| `POST http://127.0.0.1:8090/v1/events/irc` | `nickname`、`target`、`text`、`private`、任意で `own` | SSTP と VOICE |
| `POST http://127.0.0.1:8090/v1/events/sstp` | `sender`、`script` | SSTP と VOICE と IRC |
| `POST http://127.0.0.1:8092/v1/events` | `script`、任意で `sender` | SSTP と VOICE と IRC（HUB 担当を経由。`use_hub` が無効な場合はゴーストだけ） |
| `POST http://127.0.0.1:8092/v1/send` | `script` | ゴーストだけ（HUB 担当からの受け渡し用） |
| `POST http://127.0.0.1:8093/v1/send` | `text`、`model_id` | 読み上げ |
| `POST http://127.0.0.1:8091/v1/send` | `target`、`text` | 指定した IRC 宛先 |
| `POST http://127.0.0.1:8091/v1/command` | `line` | 上流の IRC サーバー |

平文テキストを HUB から届ける例です。

```sh
curl -H 'Content-Type: application/json' \
  -d '{"text":"こんにちは"}' \
  http://127.0.0.1:8090/v1/send
```

さくらスクリプトを HUB 担当へ届ける例です。

```sh
curl -H 'Content-Type: application/json' \
  -d '{"sender":"alice","script":"\\0こんにちは\\e"}' \
  http://127.0.0.1:8092/v1/events
```

さくらスクリプトをゴーストへ直接届ける例です。
HUB 担当からの受け渡し用の口です。

```sh
curl -H 'Content-Type: application/json' \
  -d '{"script":"\\0こんにちは\\e"}' \
  http://127.0.0.1:8092/v1/send
```

読み上げだけを行う例です。

```sh
curl -H 'Content-Type: application/json' \
  -d '{"text":"こんにちは","model_id":108}' \
  http://127.0.0.1:8093/v1/send
```

IRC のチャンネルへ発言する例です。

```sh
curl -H 'Content-Type: application/json' \
  -d '{"target":"#ukagaka-hub","text":"hello"}' \
  http://127.0.0.1:8091/v1/send
```

任意の IRC 行を送る例です。

```sh
curl -H 'Content-Type: application/json' \
  -d '{"line":"PRIVMSG #ukagaka-hub :hello"}' \
  http://127.0.0.1:8091/v1/command
```

IRC の出来事を HUB へ渡す例です。

```sh
curl -H 'Content-Type: application/json' \
  -d '{"nickname":"alice","target":"#test","text":"hello","private":false}' \
  http://127.0.0.1:8090/v1/events/irc
```

生 SSTP の形は次のとおりです。
9801 番の TCP の口へ送ります。

```text
SEND SSTP/1.1
Sender: MySender
Script: \0こんにちは\e
Charset: UTF-8

```

SSTP over HTTP の場合は、同じ口へ `POST /api/sstp/v1` で送ります。
本文は上の SSTP の形です。
長さは `Content-Length` で示します。

管理画面にも送信のフォームがあります。
通常は管理画面か API を使ってください。
キューへのファイルの直接の追記は、同じキューへの互換の追記です。
別のキューへの追記は別の入口です。

## 組み込みの既定値

設定を省略したときの主な既定値は次のとおりです。
主な項目は設定例ファイルにも書かれています。

### HUB の節

| 項目 | 既定値 |
| --- | --- |
| `listen_host`、`listen_port` | `0.0.0.0`、8090 |
| `use_sstp`、`use_voice`、`use_irc` | 全て有効 |
| `sstp_url` | `http://127.0.0.1:8092` |
| `voice_url` | `http://127.0.0.1:8093` |
| `voice_scope_0`、`voice_scope_1` | 108、3 |
| `irc_url` | `http://127.0.0.1:8091` |
| `irc_target` | `#ukagaka-hub` |
| `irc_mode`、`irc_interval` | `plain`、1.0 秒 |
| `timeout` | 15 秒 |
| `forward_private` | 有効 |

### IRC の節

| 項目 | 既定値 |
| --- | --- |
| `server`、`port`、`tls` | `dh.ircnet.ne.jp`、6697、有効 |
| `username`、`realname` | `Ukagaka_HUB`、`Ukagaka HUB` |
| `channel` | `#ukagaka-hub` 一つ |
| `client_host`、`client_port` | `0.0.0.0`、16667 |
| `listen_host`、`listen_port` | `0.0.0.0`、8091 |
| `use_hub` | 有効 |
| `hub_url`、`hub_timeout` | `http://127.0.0.1:8090`、15 秒 |
| `command_timeout` | 10 秒 |
| `connect_timeout`、`away_timeout` | 15 秒、30 秒 |
| `interval` | 2.0 秒 |
| `auto` | 空の一覧 |
| `rejoin_delay`、`rejoin_max_attempts`、`invite_cooldown` | 10 秒、5 回、60 秒 |

### SSTP の節

| 項目 | 既定値 |
| --- | --- |
| `listen_host`、`listen_port` | `0.0.0.0`、8092 |
| `target_host`、`target_port` | `127.0.0.1`、9821 |
| `client_host`、`client_port` | `0.0.0.0`、9801 |
| `client_timeout`、`timeout` | 5 秒、5 秒 |
| `sender`、`charset` | `UkagakaHub`、`UTF-8` |
| `use_target`、`use_hub` | 全て有効 |
| `hub_url` | `http://127.0.0.1:8090` |

### VOICE の節

| 項目 | 既定値 |
| --- | --- |
| `listen_host`、`listen_port` | `0.0.0.0`、8093 |
| `engine` | `http://127.0.0.1:50021` |
| `player` | `auto` |
| `default_model_id` | 108 |
| `interval` | 1.0 秒 |
| `player_timeout`、`engine_timeout` | 600 秒、120 秒 |
| `keep_voice_file`、`convert_to_mp3` | 全て無効 |

### ログの節

`server`、`client`、`system` の三つを書けます。
取れる値は `none`、`error`、`warn`、`info`、`debug`、`all` です。
コンソールの既定値は server が warn、client が warn、system が info です。

コマンド行からも同じ項目を変えられます。
各担当の `--help` で完全な一覧を確認してください。
共通の引数は `--config`、`--replace`、`--log` です。
項目によっては `--no-use-hub` のような無効化の指定が使えます。
IRC の自動機能は `--auto` で指定します。

## 設定例ファイル

| ファイル | 用途 |
| --- | --- |
| `sample-local.ukagaka` | 全担当を PC 内だけで使う設定です |
| `sample-lan.ukagaka` | 全担当を LAN からも使う設定です |
| `sample-irc.ukagaka` | IRC 担当だけを使う設定です |
| `sample-sstp.ukagaka` | SSTP 担当の表示だけを使う設定です |
| `sample-voice.ukagaka` | VOICE 担当だけを使う設定です |

`sample-local.ukagaka` と `sample-lan.ukagaka` の違いは待ち受けだけです。
ポート、連携先、話者 ID は同じです。

担当を単独で使う場合は、その担当の節だけを持つ設定例を選んでください。
単独で使わない連携は、設定例の中で無効になっています。
たとえば IRC 担当の単独例では `use_hub` が無効です。
表示と読み上げは発生しません。

## 補助ツール

主な補助ツールは次のとおりです。
詳しい手順は [helper/README.md](helper/README.md) にあります。

| ツール | 用途 |
| --- | --- |
| `helper/start-services.sh` | Linux と WSL で四担当をまとめて起動します |
| `helper/stop-services.sh` | 起動中の担当をまとめて停止します |
| `helper/windows/単一Windowで開く.bat` | Windows で四担当を一つのウィンドウで起動します |
| `helper/windows/複数Windowで開く.bat` | Windows で担当ごとに別々のウィンドウで起動します |
| `helper/windows/担当を停止する.bat` | Windows で起動中の担当を停止します |
| `helper/check.py` | 四担当と ENGINE の状態をまとめて確認します |
| `helper/open-pages.py` | 設定どおりの管理画面の URL を作ります |
| `helper/全体管理画面.html` | 四担当の画面を一つの画面に集めます |
| `helper/start-engine.py` | VOICEVOX ENGINE を起動します |
| `helper/link-run.sh` | Linux の ENGINE の実行ファイルへリンクを作ります |
| `helper/voice-sample.py` | 話者ごとのサンプル音声を作ります |
| `helper/delete-voice.py` | 再生済みの音声ファイルを削除します |
| `helper/windows/設定ファイルを用意する.bat` | 設定例を選んで `.ukagaka` を作ります |

Windows の BAT は `helper/windows/` フォルダにまとまっています。
起動する BAT は、設定ファイルの場所をリポジトリの直下として扱います。

## 運用メモ

各担当は Ctrl+C で停止します。
まとめて止める場合は補助ツールの停止スクリプトを使ってください。
起動し直す場合は `--replace` を使えます。

起動時に作られる実行時のファイルは次です。

- `services/<担当>/api/` のキューと平文スプール
- `services/<担当>/log/` のログ
- `services/voice/txt/`、`wav/`、`mp3/`、`done/`
- `services/<担当>/.instance.lock` と `.instance.json`

これらは `.gitignore` の対象です。
ローカルの `.ukagaka` と `.narutors` も公開しません。

ログを見る場合は、各担当の管理画面からログ画面を開けます。
行数、レベル、キーワードで絞り込めます。
`helper/check.py` は、次に見るべきログの場所も表示します。

状態は `/health` に集まっています。
HUB、SSTP、IRC ではキューに残る行数や成功件数と失敗件数が分かります。
VOICE では合成待ちと再生待ちの件数が分かります。
失敗した配送は再試行されません。
失敗件数は捨てられた配送の数です。

## セキュリティ上の注意

このプログラムには認証がありません。

- HTTP の API と管理画面に認証はありません。
- SSTP の TCP 入力口に認証はありません。
- IRC のローカル口に認証はありません。
- ファイルの一覧、取得、置換、追記、削除に認証はありません。

到達できる相手は、メッセージの送信、読み上げ、ログの閲覧、キューファイルの操作ができます。
ブラウザからの書き込みには同一オリジンの確認と専用のヘッダーが要ります。
これはブラウザの誤送信を防ぐ仕組みです。
認証とは違います。
`Origin` ヘッダーが無い非ブラウザのクライアントは、その確認の対象外です。

組み込みの待ち受けは `0.0.0.0` です。
PC の外からも届く設定です。
PC 内だけで使う場合は `sample-local.ukagaka` を使ってください。
LAN から使う場合でも、インターネットへ直接公開しないでください。
信頼できないネットワークでも使わないでください。

IRC のパスワードは設定ファイルに直書きしないでください。
`password_env` と `sasl_password_env` で環境変数の名前を指定してください。
`.ukagaka` と `.narutors` は `.gitignore` の対象です。

## 制限事項

- 配送に失敗した出来事は再試行されません。
- HTTP で受け付ける JSON の本文は 65536 バイトまでです。
- IRC の一行は 512 バイトまでです。
- SSTP のスクリプトは制御文字と実際の改行を含められません。
- 読み上げと IRC の平文表示では、話者の切り替え以外のタグを取り除きます。
- `raw` モードはスクリプトをそのまま IRC の発言として送ります。
- 音声の合成と再生には、外部の ENGINE とプレーヤーが必要です。
- ffmpeg が無い場合、MP3 への変換は行われません。
- 自動テストはローカルの模擬サーバを使います。
- 実 IRC サーバーでの洪水の確認は保留しています。
- IRC 送信の間隔は、洪水の症状が出てから `irc_interval` で調整してください。

配送の規則は上の「しくみと配送の規則」にあります。

## 開発者向け

ファイルの構成は次のとおりです。

| ファイル | 役割 |
| --- | --- |
| `hub.py` | HUB 担当 |
| `irc.py` | IRC 担当 |
| `sstp.py` | SSTP 担当 |
| `voice.py` | VOICE 担当 |
| `common/web_api.py` | 設定、ログ、キュー、ファイル操作の共通処理 |
| `common/instance.py` | 二重起動の防止と置き換え |
| `services/` | 各担当の画面と実行時の置き場 |
| `helper/` | 起動、停止、診断などの補助ツール |
| `tests/` | 自動テスト |

テストは `ukagaka-next` の中から実行してください。

```sh
python3 -m unittest discover -s tests
```

親のフォルダから実行すると、共通部品を読み込めない場合があります。

外部の部品は要りません。
各ファイルには `uv run` 用の指定が入っています。
`python3 hub.py` の形でも起動できます。

## ライセンス

MIT License です。
著作権者は skt001 です。
年は 2026 年です。
詳しくは [LICENSE](LICENSE) を見てください。

