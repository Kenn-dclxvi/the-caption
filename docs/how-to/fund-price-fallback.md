# 投信価格の夕方取得と翌朝補完

平日18:30から20:00までの既存の実行枠で、当日の基準価額が揃い次第、日次メールを配信する。夕方に揃わなかった投信を翌朝に補う。[ADR-0010](../adr/ADR-0010-evening-fund-nav.md) に日時と役割を記載している。

## 処理

通常のdailyは価格取得を従来の時刻に実行する。指定した円建て投信がMISSING / STALEなら入力を凍結して価格要求を保存し、未確定結果を確定台帳や配信へ進めない。

private importerは翌朝09:05 JSTにMonex銘柄詳細を取得する。未更新・取得失敗は09:30に再確認する。土日祝も対象で、09:31以降は新規の自動取得を開始しない。本体は公開APIで日付・単位・入力版を検証し、importerは独立GETで保存価格とreceiptを照合する。

必要な候補が揃ったら元の数量snapshot・外部資産・原価・他価格・市場日付・前日比較入力から計算を再開する。確定台帳を保存・同期・再読取りし、基準価額の履歴を照合して計算完了とする。価格APIはメールを送らない。当日の通常実行ならそのまま配信し、翌朝の補完分は09:15または09:40の配信処理へ渡す。同じ対象日の送信済み・送信結果不明の記録があれば自動再送しない。

通常価格の復旧時は未採用の要求だけ通常価格で補完する。Monex採用後は自動置換しない。既存の確定結果や元の入力版と競合する場合は `correction_required` とし、上書きしない。

## 設定

本体のdailyとAPI workerに同じ絶対パスの `CAPTION_FUND_PRICE_FALLBACK_STATE_DIR` を指定する。親ディレクトリは事前作成し、専用stateを0700、内部ファイルを0600で保護する。dailyには `CAPTION_FUND_PRICE_FALLBACK_ASSETS` も指定する。値は公開Market Unitsで確認した対象asset_idのカンマ区切りとし、実銘柄名・対応表は文書へ転記しない。

未設定では従来のdaily動作を維持し、新APIは503 `fund_price_fallback_disabled` を返す。有効化時は全てのdaily実行とAPI workerで同じstateを共有し、正本保存の排他制御を統一する。API workerの台帳先は `--csv-path` のdataルート配下のcurrentとし、別環境の既定dataを使わない。

運用は従来の `./run.sh v4` を使う。開発時の正規入口は `python -m src.app.entrypoints.v4_daily_main`。価格待ちの既存日を再実行した場合も元の入力版を再利用し、通常ソースの復旧分だけ読み取る。

起動・Monex認証・Monexコードとasset_idの対応表はprivate importer側の設定とする。生成したlaunchd plistは配置・loadするまで起動されない。スリープや起動漏れで両枠を逃した要求は未解決として通知し、後日価格を元の日付へ転用しない。

### 大和の通常取得を有効にする

1. dailyの実行機にPopplerの `pdftotext` を配置する。検索先は `/opt/homebrew/bin`、`/usr/local/bin`、`/usr/bin`。PDFはメモリ上で処理する。
2. 対象をMarket Unitsの名称、従来のCSV URL末尾の4桁の `code`、発行元の正式名称で照合する。円建てで1万口あたりの基準価額を公表する投信に限る。未取得時に翌朝補完する銘柄は上記の対象にも指定する。
3. 非公開設定に `CAPTION_DAIWA_FUNDS` をJSONで指定する。以下は架空例。未設定時は従来のCSVを使う。指定銘柄だけ日次の通常取得をPDFに切り替える。

```json
{"ExampleA":{"code":"0001","official_name":"架空ファンドＡ"}}
```

公式トップページの「基準価額（公募投資信託）」の対象日リンクとPDF内の基準日を照合する。未公表や抽出失敗ならその価格を保留する。見出し変更やコード不一致を近い銘柄名・分配金再投資基準価額・前日の価格で埋めない。

### 過去の価格履歴を検証して復元する

日次とAPI workerが参照する同一環境のstateとdataを指定する。実行中の計算がない時間にバックアップを取り、まずコピーで差分を確認する。

```sh
python -m src.app.entrypoints.recover_fund_nav --state-dir "$CAPTION_FUND_PRICE_FALLBACK_STATE_DIR" --data-dir "$DATA_ROOT" --start 2026-11-01 --end 2026-12-25
```

既定は参照のみ。`verified` は照合した要求数、`unique` は銘柄と基準日の組数、`additions` は補う行数。指定期間は両端を含み、台帳日と基準日の両方に適用する。休日の台帳と前営業日が同じ基準日なら1行とする。完了した計算に残る採用記録の範囲だけを扱う。

適用時に同じコマンドに `--apply` を追加する。従来の2列のCSVを読み、追記が必要な場合は取得元を含む3列で保存する。適用後に再確認して `additions=0` を確認する。`nav_history_conflict` は既存の同日異値を示す。値を消さず、元資料と確定台帳を照合する。この操作は計算の再実行・確定台帳の更新・メール送信を行わない。

## 公開契約と権限

正本は [OpenAPI](../reference/openapi-fund-prices-v1.json)。認証・CSRF・レート制限・本文上限は既存APIの共通処理に従う。

| 操作 | 必要権限 | 内容 |
| --- | --- | --- |
| GET `/api/v1/fund-price-requests` | `fund-prices:read` | 未採用要求一覧 |
| GET `/api/v1/fund-price-requests/{request_id}` | `fund-prices:read` | 対象日・入力digest・価格・receipt・計算状態の独立照合 |
| POST `…/{request_id}/candidate` | read + `fund-prices:adopt` | 固定要求版への価格採用。UUIDのIdempotency-Key必須 |
| POST `…/{request_id}/complete` | read + `fund-prices:complete` | 空JSONで保存入力の計算を完了。UUIDのIdempotency-Key必須 |

候補はJPYかつ本体の1万口単価へ正確に対応するものだけ受け入れる。同じキー・候補は同じreceiptを返し、変更は409。通常ソースが復旧済みなら `primary` とし、Monexのreceiptを作らない。

`adopted` は価格採用、`calculation_status=completed` は正本の保存・照合完了であり別状態。価格採用後の計算失敗は `calculation_failed` で再開できる。異なる確定結果が存在する場合は `correction_required` で止める。同期書込み後に応答が失われても、保存済みの同一documentと照合して再開できる。完了済み要求のGETでも台帳digestを検証し、台帳が消失・変更された状態を成功として返さない。

## 検証と導入境界

`tests/integration/test_fund_price_fallback.py` は架空の2投信で、凍結入力、部分採用、基準日不一致、通常ソース復旧、応答消失、確定履歴保護、公開schema適合を検証する。

本番の設定・認証確認、サービスの版更新、起動有効化、実データ登録・独立照合は導入段階として別に確認する。価格更新時刻と可用性を保証する機能ではない。
