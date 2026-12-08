# WSL 2のネットワーク設定

WSL 2で担当を動かし、Windowsや別の端末から接続するためのガイドです。WSL 1は対象外です。コマンドは実行場所を明記しています。設定作業はWindowsの管理者権限が必要な箇所があります。

## まず確認すること

- **同じWindowsからWSLへ**：通常はどちらのモードでも `http://127.0.0.1:8090/` のように接続できます。NATではWSLの `localhostForwarding` が有効である必要があります。
- **別端末からWSLへ**：mirroredはLANから直接接続できます。NATでは通常、Windows側でポート転送が必要です。
- **WSLからWindowsへ**：mirroredでは通常 `127.0.0.1` でWindows側のサーバーに接続できます。NATでは通常、後述のWindows側IPを使います。

**HTTP APIには認証・TLSがなく、IRCやSSTPを操作できます。** インターネットや不特定のLANには公開せず、可能ならlocalhostのまま認証付きSSHトンネルなどを使ってください。直接接続する場合は、信頼できる送信元・必要なポートに限定し、ネットワーク側でもアクセス制限してください。ブラウザからの意図しないリクエストにも注意が必要です。ファイアウォールの許可だけでは認証や暗号化にはなりません。

WSLの待ち受け先も確認してください。[sample.ukagaka](../sample.ukagaka)のHTTP担当と組み込み既定値は、どちらも `127.0.0.1` です。別端末から直接接続する例では、対象の `[hub]` などで `listen_host = "0.0.0.0"` にして再起動します。これは全IPv4インターフェイスで待ち受ける設定であり、アクセス制限ではありません。

| 用途 | 設定 | ポートの組み込み既定値 |
|---|---|---|
| HUB HTTP | `[hub] listen_host` / `listen_port` | TCP 8090 |
| IRC HTTP | `[irc] listen_host` / `listen_port` | TCP 8091 |
| SSTP HTTP | `[sstp] listen_host` / `listen_port` | TCP 8092 |
| VOICEVOX HTTP | `[voicevox] listen_host` / `listen_port` | TCP 8093 |
| SSTP受信口 | `[sstp] client_host` / `client_port` | TCP 9801 |
| IRCクライアント口 | `[irc] client_port` | TCP 16667 |

SSTP受信口の `client_host` の既定値は `0.0.0.0` で、外部からも受信します。これも認証がありません。このマシンだけに閉じる場合は `127.0.0.1` に設定してください。IRCクライアント口はコードで `127.0.0.1` に固定されており、ファイアウォールやNAT転送の設定だけでは外部公開できません。別端末からは認証付きSSHトンネルなどを使用してください。SSP本体への送信先 `target_port`（既定9821）は**受信口ではありません**。

## モードの確認と選択

WindowsのPowerShellで確認します。

```powershell
wsl --list --verbose
wsl --version
```

使用するディストリビューションのVERSIONが `2` であることを確認します。WSL 2のネットワークは既定ではNATです。Windows 11 22H2以降ではmirroredを利用できます。VPNや組織のポリシー、Windows・WSLのバージョンによって動作は異なります。

### mirroredにする

Windowsユーザーの `%UserProfile%\.wslconfig` を編集します。ファイルがなければ作成し、既存の場合は他の設定を残して、既存の `[wsl2]` に設定を追加・変更します。

```ini
[wsl2]
networkingMode=mirrored
```

WindowsのPowerShellで次を実行し、WSLを再起動します。**すべての実行中WSLディストリビューションとそのプロセスが停止します。** `.wslconfig` はすべてのWSL 2ディストリビューションに影響します。

```powershell
wsl --shutdown
```

WSLを開き直し、担当を再起動します。元に戻すには `networkingMode=nat` に変更するか、この設定を削除して、同様にWSLを再起動します。

### mirroredでLANから接続する例

以下はHUBのTCP 8090に、**指定した1台のIPv4アドレスだけ**を許可する例です。事前に送信元の `192.168.1.50` を実際のアドレスに置き換えてください。Windowsの管理者PowerShellで実行します。

```powershell
New-NetFirewallHyperVRule -Name "UkagakaHub-WSL-8090" -DisplayName "Ukagaka HUB WSL TCP 8090" -Direction Inbound -Action Allow -VMCreatorId '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}' -Protocol TCP -LocalPorts 8090 -RemoteAddresses 192.168.1.50
```

WSLのHyper-VファイアウォールやWindowsファイアウォールの既存ルール・プロファイル・組織ポリシーにより追加設定が必要な場合や、通信が拒否される場合があります。この例のルールだけで他の広い許可ルールが無効になるわけではありません。全受信を一括許可する設定は避け、既存ルールも確認してください。

接続元端末からWindowsのLAN側IPを使って `http://<WindowsのLAN側IP>:8090/health` にアクセスします。不要になったら、作成したルールだけを管理者PowerShellで削除します。

```powershell
Remove-NetFirewallHyperVRule -Name "UkagakaHub-WSL-8090"
```

## NATでLANから接続する例

WSL 2にはWindowsとは別の仮想IPがあるため、Windows上のポートからWSL側へ転送します。WSL側IPは再起動などで変わることがあり、そのたびに転送先の確認・更新が必要です。

1. WSLでHUBを `0.0.0.0:8090` に待ち受けさせます。
2. WindowsのPowerShellで `wsl --list --verbose` を確認し、次の `<ディストリビューション名>` を置き換えてWSLのIPを確認します。`-I` は大文字です。複数表示された場合は到達可能なWSL側IPv4を確認してください。

   ```powershell
   wsl --distribution <ディストリビューション名> hostname -I
   ```

3. WindowsのLAN側IPv4を `ipconfig` などで確認します。以下はWindows側 `192.168.1.10:8090` をWSL側 `172.30.98.229:8090` に転送し、接続元 `192.168.1.50` のみを許可する例です。**3つのIPを実際の値に置き換え**、Windowsの管理者PowerShellで実行します。同じ待受アドレス・ポートを既に使っている場合は競合します。

   ```powershell
   netsh interface portproxy add v4tov4 listenaddress=192.168.1.10 listenport=8090 connectaddress=172.30.98.229 connectport=8090
   New-NetFirewallRule -Name "UkagakaHub-NAT-8090" -DisplayName "Ukagaka HUB NAT TCP 8090" -Direction Inbound -Action Allow -Protocol TCP -LocalAddress 192.168.1.10 -LocalPort 8090 -RemoteAddress 192.168.1.50 -Profile Private
   ```

   この例はIPv4・TCP用です。WindowsネットワークのプロファイルがPrivateでない場合、このルールは適用されません。ほかの広い許可ルールや拒否ルール、WSL側のファイアウォールも確認してください。送信元の制限はWindows側で行います。

4. 接続元端末で `http://192.168.1.10:8090/health` にアクセスします。IPは実際のWindows側アドレスに置き換えます。HUBが稼働していればJSONが返ります。

転送設定の確認と、WSL側IPが変わった場合の更新は、Windowsの管理者PowerShellで行います。

```powershell
netsh interface portproxy show v4tov4
netsh interface portproxy set v4tov4 listenaddress=192.168.1.10 listenport=8090 connectaddress=<新しいWSL側IPv4> connectport=8090
```

不要になったら、上の例で作成した転送とルールを削除します。Windows側IPを変更して作成した場合は、その値に置き換えてください。

```powershell
netsh interface portproxy delete v4tov4 listenaddress=192.168.1.10 listenport=8090
Remove-NetFirewallRule -Name "UkagakaHub-NAT-8090"
```

## WSLからWindowsのSSP・ENGINEへ

NATの場合、WSLのシェルでWindows側のIPの候補を確認します。

```sh
ip route show | grep -i default | awk '{ print $3 }'
```

たとえばWindows側IPが `172.30.96.1` なら、WSLの設定で `[sstp] target_host = "172.30.96.1"` や `[voicevox] engine = "http://172.30.96.1:50021"` と指定します。mirroredでは通常 `127.0.0.1` を使用できます。いずれも**Windows側のSSP・ENGINEがそのアドレスで受信可能で、ファイアウォールで許可されていること**が必要です。NATでWindows側が `127.0.0.1` のみで待ち受けている場合は、Windows側IP宛てに接続できません。待受を広げる際は同様にアクセス制限してください。

## 接続できないとき

1. WSL内で `curl http://127.0.0.1:8090/health` を試し、担当が起動しているか確認します。`ss -ltn` で待受アドレス・ポートも確認します。
2. Windows上で `curl.exe http://127.0.0.1:8090/health` を試します。NATのlocalhost転送やポート競合を確認します。
3. 別端末からWindowsのLAN側IPへ接続します。IP、ファイアウォール、ネットワークプロファイル、NATの転送先を確認します。ルーターのクライアント分離やVPN・組織ポリシーも原因になりえます。
4. `/health` の成功は担当プロセスの稼働確認であり、後続の送信先への接続成功は保証しません。各担当のログも確認してください。

## 参考資料

- [Microsoft: WSLでのネットワークアプリへのアクセス](https://learn.microsoft.com/en-us/windows/wsl/networking)
- [Microsoft: WSLの詳細設定（.wslconfig）](https://learn.microsoft.com/en-us/windows/wsl/wsl-config)
- [Microsoft: Hyper-Vファイアウォール](https://learn.microsoft.com/en-us/windows/security/operating-system-security/network-security/windows-firewall/hyper-v-firewall)
