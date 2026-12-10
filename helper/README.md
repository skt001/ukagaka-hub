# 補助ツール

各ツールはリポジトリ内の `helper/` に置いたまま利用します。アプリ本体の設定は[トップのREADME](../README.md)を参照してください。

WSL 2への外部アクセスは[WSLネットワークガイド](../docs/WSL-network.md)を参照してください。

uvやWindowsのPython Install Managerの導入は[Pythonの準備と起動方法](../docs/Python-setup.md)を参照してください。uvの導入には、WSLでは `helper/uv-install.sh`（公式インストーラーをダウンロードし、確認してから実行します）、Windowsでは `helper/windows/uvインストール.bat`（WinGetで導入します）も使えます。WSLのuvとWindowsのuvは別々に必要です。

## Windowsでまとめて起動

BATは `helper/windows/` にまとめています。起動BATはuvがあればuv、なければ `py` のPython 3.11以上を自動で選びます（実行方法ごとにフォルダを分ける二重のBATはなくしました）。

| ENGINE | 単一ウィンドウ | 担当ごとに別ウィンドウ |
|---|---|---|
| `エンジンを開く.bat` | `単一Windowで開く.bat` | `複数Windowで開く.bat` |

手順は2段階です。

1. **ENGINEを開く**：`エンジンを開く.bat` を実行します。他の担当と同じく、ウィンドウに残り、Ctrl+Cで停止します。VOICEVOX GUIを使う場合や、すでにENGINEが動いている場合は、この手順は不要です。
2. **担当を開く**：`単一Windowで開く.bat` か `複数Windowで開く.bat` を実行します。IRC・HUB・SSTP・VOICEの4担当をすべて起動します。

いずれもリポジトリ直下を作業ディレクトリにして `.ukagaka` を読みます（設定ファイルの探し方はREADMEの「設定」を参照）。uvがなければWindowsの `py` コマンドとPython 3.11以上が必要で、起動前にバージョンを検査します。`py` の既定Pythonを選び、その実行ファイルを使用します。uvもPythonも見つからない場合は、その案内を1か所にまとめて表示します。

Windowsのローカルドライブ上に配置して実行してください。CMDは `\\wsl.localhost\...` のようなUNCパスを作業ディレクトリにできません。単一ウィンドウ版は起動後にキー入力を待ちます。

`エンジンを開く.bat` は、設定ファイルの `[voice] engine` のENGINEが応答すれば何も起動せずに終了します。なければ（そのENGINEがこのPC上の場合）`%APPDATA%\voicevox\vvpp-engines` の各フォルダから `engine_manifest.json` と `run.exe` が両方あるENGINEを探し、1件なら設定ENGINEのポートで `--port` を付けて起動して最大60秒待ちます。見つからない・複数ある・起動に失敗した場合はエラーを表示します。60秒以内に準備できなかった場合は、起動したENGINEを停止します。

担当用のBATは、起動前に設定ファイルのENGINEが応答するか確認します。応答がなければ「ENGINEなしで続行しますか？（表示のみになります）」と確認し、選んだ場合だけENGINEなしで起動します（読み上げは失敗します）。選ばなければ起動しません。

- **VOICEVOX GUIを使う場合**：GUIを先に起動し、ENGINEの準備ができてから担当用のBATを実行します。
- **別のENGINEや別ホストを使う場合**：ENGINEを別途起動し、`.ukagaka` の `[voice] engine` を実際のURLに設定してください。CMDで `set UKAGAKA_SKIP_ENGINE=1` を実行してから担当用のBATを起動すると、ENGINEの確認を省略できます。

GUI版の `run.exe` の場所は、GUIを起動した状態でタスクマネージャーの「詳細」から `run.exe` を探し、右クリックの「ファイルの場所を開く」で確認できます。複数の `run.exe` がある場合は、その `run.exe` を `--port 50021` 付きでCMDから手動起動してください。

担当用のBATで起動した担当は、BATとは別プロセスです。BATを閉じても全プロセスが停止する保証はありません。使い終わったら `helper/windows/担当を停止する.bat`（Linux版は `bash helper/stop-services.sh`）で停止をまとめて要求するか、各ウィンドウやタスクマネージャーで停止してください。

## 画面を開くBATと全体管理画面

Windows用の補助BAT一式は `helper/windows/` にまとめています。`uvインストール.bat`（uvの導入）、`設定ファイルを用意する.bat`（場面を選んでサンプルを `.ukagaka` にコピーし、任意でニックネームを入れます。既存ファイルがある場合は上書き確認をします）、`担当を停止する.bat`（起動中の4担当に停止を要求します）、`管理画面を開く.bat`（4担当の管理画面）、`ログ画面を開く.bat`（4担当のログ画面）、`チャットを開く.bat`（IRCのチャット画面）、`全体管理画面を開く.bat`（下記の全体管理画面）です。各担当を起動してからダブルクリックしてください。画面を開くBATの参照先は `.ukagaka` の `listen_port` から決まります（小さなPythonヘルパー `helper/open-pages.py` がURLを作ります）。

`helper/全体管理画面.html` は、4担当の管理画面・ログ画面とチャットを1画面に集めた統合画面です。`helper/windows/全体管理画面を開く.bat` をダブルクリックするか、このHTMLファイルを直接ブラウザで開いてください。既定のポート（HUB 8090・IRC 8091・SSTP 8092・VOICE 8093）で同じPC上に起動した担当を表示します。ポートやホストを変えた場合は、HTMLを編集せずURLクエリで上書きできます（例: `全体管理画面.html?host=127.0.0.1&hub=8090&irc=8091&sstp=8092&voice=8093`。`hub` などにはポート番号を指定します）。担当が起動していない枠には「担当が起動していません」と表示されます。枠が小さい場合は、各BATで個別のタブとして開く方が使いやすいことがあります。

## 起動済み担当の置き換え

各担当は同じリポジトリ内で重複起動できません。個別起動時は、既存の担当を止めずエラーにします。`uv run hub.py --replace` のように `--replace` を指定すると、同じリポジトリの同じ担当に停止を要求し、終了を待って起動します。30秒以内に停止できなければエラーになります。異なるリポジトリや無関係なポート使用プロセスは停止しません。

Windowsの担当用BATとLinuxの `start-services.sh` は各担当に `--replace` を付けて起動します。旧バージョンで既に起動した担当はこの仕組みでは識別できないため、導入後の初回は手動で停止してください。Linux一括起動中の担当を個別に置き換える場合、元の一括起動は担当の終了を検知し、他の担当も停止します。

## Linux・WSLでまとめて起動

```sh
bash helper/start-services.sh
```

IRC・HUB・SSTP・VOICEの4担当を同じ画面に起動します。リポジトリ直下の `.ukagaka` を読み、ログも同じ画面に表示されます。Ctrl+Cで全担当に停止を伝え、終了を待ちます。いずれかの担当が終了した場合も残りを停止します。起動時にuvがあればPython 3.11以上を選び、なければ `python3` を使用します。ENGINEは別途起動してください（下記）。

## 担当の診断と停止

```sh
uv run helper/check.py
```

4担当の `/health` とENGINEの `/version` を設定上の待ち受けで確認し、担当名・到達・状態・次に見るログを1画面に出します。すべて正常なら終了コード0、1つでも異常なら1です。Linux・WSLで起動中の担当を止めるには `bash helper/stop-services.sh`（担当を指定することもできます）を使います。

## LinuxのENGINEリンク

```sh
bash helper/link-run.sh
./voicevox-run --port 50021
```

リンク後は `uv run helper/start-engine.py` でも起動できます。ENGINEが応答していれば何もせず終了し、なければ `voicevox-run` を起動して前面に残ります。Ctrl+Cで停止します。

`~/.config/voicevox/vvpp-engines` 内の `engine_manifest.json` と同じ場所にある `run` を探し、リポジトリ直下に `voicevox-run` シンボリックリンクを作ります。複数ある場合は `bash helper/link-run.sh IDの一部` で指定します。異なるリンクを置き換える場合は `--force` を使います。通常のファイルは置き換えません。別のインストール場所の場合は、そのENGINEを直接起動してください。

## 音声サンプル

Windowsでは `helper/windows/サンプルボイスの生成.bat` をダブルクリックして実行できます。ENGINEは先に起動してください。

ENGINEを起動し、リポジトリ直下から実行します。

```sh
uv run helper/voice-sample.py
uv run helper/voice-sample.py --all-styles --engine http://127.0.0.1:50021
```

ENGINEの話者一覧から、既定では各キャラクターの「ノーマル」（なければ最初のスタイル）、`--all-styles` では全スタイルのサンプルTXTを作成します。ファイル名は `001_キャラクター名_スタイル名_スタイルID.txt`、内容は連番・キャラクター名・スタイル名・スタイルIDを読み上げる文章です。ファイル名に使えない文字は `_` に置き換えます。3桁の連番を使うため、1000件以上の場合は作成せず終了します。

出力先は `services/voice/txt/` です。設定に従い voice.py が処理を行います。連番はサンプル同士の順序を示し、他の音声を含む再生順は保証しません。同名の待機・処理済みファイルがある場合は上書きせずエラーにします。

`--engine URL` は話者一覧の取得先、`--out DIR` はTXTの出力先を指定します。相対出力パスは実行時のカレントディレクトリを基準とします。`--engine` を省略すると `.ukagaka` の `[voice] engine` を読みます（設定がなければ `http://localhost:50021`）。話者一覧の取得先とVOICE担当の合成先は同じENGINEにしてください。別の出力先を指定した場合は、そのTXTをVOICE担当の `txt/` に置く必要があります。失敗時は既に作成したTXTを残して終了します。

## 再生済み音声の削除

Windowsでは `helper/windows/保存されたボイスを削除.bat` をダブルクリックして実行できます。削除前の確認に `y` または `yes` を入力すると削除します。

リポジトリ直下から実行します。uvを使わない場合は `python3 helper/delete-voice.py`、Windowsでは `py helper/delete-voice.py` でも実行できます。

```sh
uv run helper/delete-voice.py
```

このツールは同じリポジトリの `services/voice/done/` 直下にある処理済み `.wav`・`.mp3` と、`services/voice/mp3/` 直下にある処理済み `.mp3` の件数・合計バイト数を表示します。あわせて、失敗・未処理で残っているTXT（規格外のファイル名はその旨）、再生待ちのWAV、`mp3/` のWAVを理由つきで表示のみ行います（削除対象には含まれません）。`y` または `yes` を入力すると表示時点のファイルを削除し、それ以外はキャンセルします。処理中グループ、`mp3/` のWAV、サブフォルダ、シンボリックリンク、未再生・再生失敗の `wav/`、TXTは対象外です。確認後に変更されたファイルは削除せず、エラーを表示します。必要なフォルダがなければ自動作成します。別の端末で動くVOICE担当のデータを消すには、その端末のリポジトリで実行してください。

両BATはWindows側のuvを優先し、uvが見つからなければ `py` のPython 3.11以上を使用します。実行結果を確認できるよう終了時にキー入力を待ちます。Windowsのローカルドライブ上で実行してください。
