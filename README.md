# arxiv-math-digest

数学全分野の arXiv 新着告知を取得し、JSON に保存する Python 3.12 のツール。数学が副カテゴリの論文も対象です。

## ローカルで検証する

リポジトリのルートで実行します。通常のテストは外部通信を使いません。

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python src/fetch_math.py --output arxiv-math.json
```

## モードと日付

- `--mode latest`（既定）は現在提供されている RSS を検証します。期間制限はなく、JSON の期間は null です。
- `--mode period --date YYYY-MM-DD` は日本時間 **[前日09:00, 指定日09:00)** の候補調査です。終了日を省略すると直近の午前9時を使います。最新 RSS の告知日を米東部の暦日として扱い、その日と対象期間が重なるときだけ候補を返します。暦日の照合は実際の公開を証明しません。過去のバッチの再取得や、期間全体の網羅性の検証には履歴が必要です。
- 両モードで `--include-revisions` を付けると改訂も含みます。`--xml-dir rss-xml` で受信した RSS の原文を保存できます。

RSS の channel/pubDate はチャンネルの告知日、item/pubDate は項目の告知日、lastBuildDate はフィードの更新時刻です。各値を別々に保存します。announcement_date はチャンネルの告知日を America/New_York で解釈した日付です。公式の通常公開予定と当該バッチの対応は未確認のため scheduled_public_at は null です。実際の初回公開時刻 public_at も null とします。休日や遅延について通常の曜日表から時刻を補いません。[RSS 仕様](https://info.arxiv.org/help/rss_specifications.html)・[公開スケジュール](https://info.arxiv.org/help/availability.html)

observed_at は本システムが RSS 応答を受け取った時刻、retrieved_at は今回の取得処理を終えた時刻です。Atom API の submitted_at は初版、updated_at は取得版の投稿日時です。RSS の概要と著者原文（rss_creator）を保存し、構造化された著者名、主カテゴリ、投稿日時は版付き ID の一括 API リクエストで補います。空フィードや期間外では Atom API へのリクエストはありません。[Atom API マニュアル](https://info.arxiv.org/help/api/user-manual.html)

## 取得の流れ

1. 数学全体の RSS を読み、全カテゴリに math. が含まれるかを確認します。通常は new と cross の v1 が対象です。cross はそのカテゴリへの初掲載を示すので、他分野での過去の公開を完全には排除できません。告知種別と版を保存します。[公式 RSS ガイド](https://info.arxiv.org/help/rss.html)
2. 公式 RSS 実装の上限は2,000件です。上限に達した場合は数学の各カテゴリに分けて照合し、同じ arXiv ID を統合します。個別フィードも上限に達した場合や途中でバッチが変わった場合は失敗です。分類の新設時は分割用カテゴリ一覧も更新してください。改訂を含めても RSS 側で除外される高い版番号の改訂は拾えません。[公式 RSS 実装](https://github.com/arXiv/arxiv-rss/blob/869694596189ed1a8f55da591d13a02ef789fe05/feed/database.py)
3. 版付き ID を最大50件ずつ Atom API に渡し、受信数に応じてページを進めます。期待した ID を照合し、欠落や重複はエラーにします。API から著者、主カテゴリ、投稿・更新日時を補います。HTML 版の存在確認は行わず、URL は null とします。
4. 通信は直列で3.1秒以上の間隔を置きます。接続・読み取りタイムアウト、一時障害時の最大3回の試行、Retry-After を実装しています。他の端末からの同時取得も合計の制限に含まれます。[API 利用条件](https://info.arxiv.org/help/api/tou.html)

## JSON と履歴

JSON の schema_version は 2 です。count は保存論文数、duplicates は除外した重複数、rss_feeds はアクセスした各 RSS の HTTP ステータス、チャンネル情報、全項目数、告知種別別件数を記録します。HTTP 応答がなければステータスは null です。

|status|意味|fetch_failed / 終了コード|
|---|---|---|
|success|latest の対象論文を取得・補完|false / 0|
|empty|対象の最新フィードを読み、条件に合う項目が0件|false / 0|
|out_of_period|最新フィードの告知暦日が対象期間と重ならない|false / 0|
|coverage_unknown|告知暦日が重なる候補を取得。実際の公開時刻は不明|false / 0|
|partial|論文を一部保存できたが、項目解析や API 補完などに失敗|true / 1|
|failed|取得・解析に失敗し、有効な論文を保存できなかった|true / 1|

period_coverage は period では常に unknown、latest では not_applicable です。正常な空フィードや out_of_period を、その24時間の公開件数の根拠には使えません。

## GitHub Actions

ワークフローがデフォルトブランチに入った後、Actions → **Fetch arXiv mathematics** → **Run workflow** から実行します。最新 RSS を確認するときは latest を選び、日付欄を空欄にします。期間照合は period を選びます。標準 Ubuntu ランナーで単体テストと取得を実行し、ログに件数とエラー、Artifact **arxiv-math** に JSON と受信した RSS XML を保存します。保存期間は1日です。取得用ジョブは手動起動のみで、Secrets は不要です。プライベートリポジトリではアカウントの無料利用枠が適用されます。
