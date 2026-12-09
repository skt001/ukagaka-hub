# Pythonの準備と起動方法

このアプリには **Python 3.11以上**が必要です。外部Pythonパッケージは不要です。作者の推奨は **uv** です。uvは条件に合うPythonを探し、必要なら取得できるため、Pythonの導入やバージョン管理が比較的簡単です。

| 方法 | 向いている場合 | 注意点 |
|---|---|---|
| WSLのuv（推奨） | WSLでアプリを動かし、Pythonもuvに任せたい | Windowsのuvとは別にインストールする |
| Windowsのuv（推奨） | Windowsで動かしたい、uv版の一括起動BATを使いたい | WSLのuvとは別にインストールする |
| WindowsのPython Install Manager（Microsoft Store） | uvを使わず `python` / `py` やPython版BATで実行したい | `py` の既定Pythonが3.11以上であることを確認する |
| WSLのシステムPython | すでに3.11以上があり、uvを使いたくない | 古いUbuntuでは標準Pythonが3.11未満の場合がある |

どの方法もアプリ本体は同じです。VOICEVOX ENGINEやSSPは別途必要に応じて準備します。WSLとWindowsでは導入先・コマンド・ネットワークが別です。WSL側で動かす場合の接続は[WSLネットワークガイド](./WSL-network.md)を参照してください。

## WSLにuvを入れる

WSLのターミナルで、[uv公式のインストーラー](https://docs.astral.sh/uv/getting-started/installation/)を使用します。必要なら公式ページの方法でスクリプトを事前に確認してください。補助ツールの `helper/uv-install.sh` は、インストーラーをダウンロードして保存先を表示し、確認してから実行します。

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh
```

`curl` がない場合は `wget` を使えます。

```sh
wget -qO- https://astral.sh/uv/install.sh | sh
```

ターミナルを開き直し、次で確認します。

```sh
uv --version
```

見つからない場合はインストーラーの表示とPATHを確認します。標準のインストーラーで導入した場合、通常は `~/.local/bin` にuvが置かれます。`uv self update` はこの方法で入れたuvの更新用です。別のパッケージマネージャーで入れた場合は、その管理方法で更新します。

## Windowsにuvを入れる

WindowsのPowerShellまたはCMDで、WinGetを使う例です。補助ツールの `helper/windows/uvインストール.bat` をダブルクリックしても同じ導入ができます。

```powershell
winget install --id=astral-sh.uv -e
```

インストール後、ターミナルを開き直して確認します。

```powershell
uv --version
```

見つからない場合はインストール結果とPATHを確認してください。WinGetで入れた場合、更新にはWinGetを使います。

```powershell
winget upgrade --id=astral-sh.uv -e
```

WinGetを使えない場合は[uv公式のWindows向けインストーラー](https://docs.astral.sh/uv/getting-started/installation/)も利用できます。Windowsのuv版一括起動BATはこのWindows側のuvを使います。WSLのuvだけでは動きません。

## uvで実行する

WSLまたはWindowsで、アプリのリポジトリ直下に移動して実行します。

```sh
uv run hub.py
```

他の担当も同じように `uv run irc.py`、`uv run sstp.py`、`uv run voice.py` で起動します。それぞれ別のターミナルで実行し、設定は[トップのREADME](../README.md)に従ってください。

4本の担当スクリプトには `requires-python = ">=3.11"` が書かれています。`uv run hub.py` のようにスクリプトを直接指定すると、uvはこの条件を読み、利用できる適合Pythonを選びます。適合するPythonがなければ、通常はインターネットから取得します。使用するPythonは必ずしも最新版ではなく、既存のスクリプト用環境が再利用される場合もあります。

確認・指定の例：

```sh
uv python list --only-installed
uv run --verbose hub.py --help
uv run --python 3.14 hub.py
```

`--verbose` の `Using Python ...` で、その実行で選ばれたPythonを確認できます。`--python 3.14` は3.14系を指定する例で、使用可能でなければ通常は取得します。この指定はそのコマンドだけに適用されます。3.11以上を指定してください。新しいPythonがuvで見つからない場合は、uv自体の更新が必要なこともあります。

**Windowsのuv版一括起動BAT**は `uv run python ...` を使います。この形では上記のスクリプト内のPython条件がuvに自動適用されるとは限りません。BATを使う場合も、選ばれるPythonが3.11以上であることを確認してください。確認例は `uv run python --version` です。特定のバージョンで一括起動したい場合は、uv版BATの `uv run python` を `uv run --python 3.14 python` のように変更できます。

## WindowsでPython Install Managerを使う

uvを使わない場合、[Microsoft StoreのPython Install Manager](https://apps.microsoft.com/detail/9NQ7512CXL7T)を開いてインストールします。これはPython本体のバージョンを導入・管理するツールです。[python.orgから入手する版](https://www.python.org/downloads/)も同じものです。

インストール後にWindowsの新しいCMDまたはPowerShellで確認します。

```powershell
py --version
py list
```

必要なら3.14系を明示して導入できます。

```powershell
py install 3.14
py -3.14 --version
```

アプリのリポジトリ直下から、各担当を別のターミナルで起動します。

```powershell
py -3.14 hub.py
```

導入済みの既定Pythonが3.11以上なら `python hub.py` や `py hub.py` でも実行できます。既定バージョンは環境や設定で変わります。Python Install Managerでは未導入の既定ランタイムが初回実行時に自動導入される場合もあります。**スクリプト内の `requires-python` は直接実行時のバージョン制限としてuvのように処理されないため**、実行するPythonを確認してください。

一括起動には[Python版BAT](../helper/README.md#windowsでまとめて起動)も使えます。Python版BATは `py` の既定Pythonを使い、3.11未満なら起動を中止します。

`py` や `python` が見つからない、想定と違うバージョンになる場合は、ターミナルを開き直し、Windowsの「アプリ実行エイリアス」やPATH、既存のPython Launcherとの競合を[公式トラブルシューティング](https://docs.python.org/3/using/windows.html#pymanager-troubleshoot)で確認します。Storeのインストールマネージャー自体の更新とPythonランタイムの更新は別です。ランタイムを更新する場合は `py install --update` を使います。

## WSLでシステムPythonを使う

WSLのターミナルで次を確認します。

```sh
python3 --version
```

3.11以上ならリポジトリ直下から `python3 hub.py` のように起動できます。例えばUbuntu 24.04 LTSの標準は3.12、22.04 LTSの標準は3.10です。22.04では通常のパッケージ更新だけでは3.11以上にならないため、uvを使うか、対応するPythonを別途導入してください。ディストリビューションのシステムPythonを無理に置き換える必要はありません。

## 参考資料

- [uvのインストール](https://docs.astral.sh/uv/getting-started/installation/)
- [uvのPythonバージョン管理](https://docs.astral.sh/uv/concepts/python-versions/)
- [Python公式：WindowsでのPython利用](https://docs.python.org/3/using/windows.html)
- [UbuntuのPythonバージョン一覧](https://ubuntu.com/developers/docs/reference/availability/python/)
