# YARP本文監査のローカル試作

[本文監査の設計案](../../../docs/reference/audit/gateway-payload-audit-design.md)の、中継と監査コピーの性能・動作を合成データで確認する。試作は固定の合成バックエンドへ転送し、Event Hubsの受け口をメモリ上で模擬する。

- `proxy/` は .NET 10 と YARP 2.3.0 を使う。要求を読んだ時点と応答を送出した時点でコピーを取得する。模擬受信側の停止時も、転送と監査キューの状態を別々に計測する。
- `backend.mjs` と `load.mjs` はNode.jsの標準ライブラリーで、合成HTTP・SSEの転送確認と負荷生成を行う。
- 資格情報の試験には、UTF-8のJSON、SSE、テキストに入れた合成マーカーと平文の `Bearer ` 値を使う。認証ヘッダーは監査コピーに含めない。本番で対象とするJSON項目、符号化された値、圧縮された本文は実装段階で対応を確認する。試験の入力は合成値に限る。

## ローカル起動

リポジトリのルートから、合成バックエンドを起動する。

```sh
node tests/audit/yarp/backend.mjs --port 18081
```

別のターミナルで試作をビルドし、起動する。生成物は一時ディレクトリへまとめる。

```sh
proof_output=$(mktemp -d)
dotnet publish tests/audit/yarp/proxy/ProbeProxy.csproj -c Release \
  --artifacts-path "$proof_output/artifacts" --output "$proof_output/publish"
dotnet "$proof_output/publish/ProbeProxy.dll"
```

監査なしの比較には `PROBE_AUDIT_ENABLED=false` を使い、監査ありのプロセスとは別の `PROBE_LISTEN_URL` で起動する。Dockerで比較する場合は、中継ごとに `--cpus 2 --memory 4g` を設定し、試験専用の `--internal` ネットワークで運転する。公開ポートを作らず、合成バックエンドをそのネットワークの `audit-probe-backend` として起動し、中継の接続先を `PROBE_BACKEND_URL` に設定する。TLSを試す場合は合成証明書のCAを中継と試験クライアントに渡す。

## 試験

```sh
node tests/audit/yarp/load.mjs smoke \
  --backend http://127.0.0.1:18081 --proxy http://127.0.0.1:18080
node tests/audit/yarp/load.mjs benchmark \
  --target http://127.0.0.1:18080 --phase available --connections 500 --seconds 900 --rps 20 \
  --event-ms 1000 --event-bytes 256 --ramp-seconds 10
```

500本の計測では `PROBE_QUEUE_CAPACITY=2048` で起動し、監査なし側では `--phase off` を指定する。性能試験とは別に起動したプロセスで `smoke` を実行すると、最大キュー深さやメモリピークに障害注入時の値が混ざらない。

転送した本文、拒否応答、SSEの終端、監査コピーの連番と復元を確認する。性能比較では通常HTTPの応答完了と最初のSSEイベントまでのp95、圧縮サイズ、キュー容量、欠落を確認する。Azureのマネージドingress、Event Hubs、WORM、第三者製品への送信はAzure受入の対象とする。
