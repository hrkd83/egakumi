# Event Hubsの本文監査容量

[3環境の初期配備値](../environment-capacity.md)

| 環境 | SKU | 初期容量 | パーティション | 再取得期間 |
| --- | --- | ---: | ---: | ---: |
| `prod` | Premium | 6 PU | 64 | 90日 |
| `stg` | Premium | 1 PU | 16 | 7日 |
| `dev` | Standard | 1 TU | 8 | 7日 |

初期値は[Event Hubs資材](../../../../infra/config/capacity/event-hubs.json)に定義します。本番の通常・ピークの要件は23／45 MB/sを目安に、受信バイト数とイベント数、パーティション偏り、CaptureからLocked WORMへの書き込み、保管遅延、受領失敗を実測します。Premiumの1 PUあたり1 TBは付帯の保持枠です。例えば156 GB/日が90日続くと元データは約14 TBになり、6 PUの保持枠との差分に延長保持料金が発生し得ます。転送時のエンベロープ、圧縮率、地域単価を含め、実稼働で再計算します。Standard 1 TUの受信枠は1 MB/sまたは1,000イベント/秒の先着です。 [Event Hubsのスケール](https://learn.microsoft.com/en-us/azure/event-hubs/event-hubs-scalability) · [階層別の制限](https://learn.microsoft.com/en-us/azure/event-hubs/compare-tiers) · [Event Hubs料金](https://azure.microsoft.com/en-us/pricing/details/event-hubs/)
