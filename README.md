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

終了日を指定するには `--date YYYY-MM-DD`、改訂告知を含めるには `--include-revisions` を付けます。既定の終了点は直近の日本時間午前9時です。日付指定は最新 RSS の照合用で、過去のフィードを再生成する機能はありません。

## 日付の意味と精度

対象期間は **[前日09:00 JST, 当日09:00 JST)** です。Atom API の published は著者の初回投稿日時、updated は取得版の投稿日時です。どちらも公開時刻の絞り込みには使いません。公開一覧は日別の照合に使えますが、各論文が最初に閲覧可能になった時刻を証明できません。[API マニュアル](https://info.arxiv.org/help/api/user-manual.html)・[数学の公開一覧](https://arxiv.org/list/math/recent)

期間の照合に使うのは、公式 RSS の channel/pubDate に記録された**告知バッチの日付と時差**です。例えば、夏の金曜 00:00 EDT は同日 13:00 JST、冬の 00:00 EST は 14:00 JST です。この値は前夜の公開処理の実行時刻ではありません。通常の米東部20時公開は日本時間で夏は翌朝9時、冬は翌朝10時です。夏は境界と一致するため、実際の公開処理の前後で所属期間がずれる可能性があります。休日、臨時延期、RSS 更新遅延についても予定表から論文数や公開時刻を補いません。public_at は null です。[公開スケジュール](https://info.arxiv.org/help/availability.html)・[RSS 仕様](https://info.arxiv.org/help/rss_specifications.html)

RSS が次のバッチに切り替わると、当日分の手動再検証ができない場合があります。対象期間外なら失敗を返します。期間内の正常な空フィードは 0 件として記録します。空フィードだけで一般公開がなかったとは断定できません。

## 取得の流れ

1. 数学全体の RSS を読み、全カテゴリに math. が含まれるかを確認します。通常は new と cross の v1 が対象です。cross はそのカテゴリへの初掲載を示すので、他分野での過去の公開を完全には排除できません。告知種別と版を保存します。[公式 RSS ガイド](https://info.arxiv.org/help/rss.html)
2. 公式 RSS 実装の上限は2,000件です。上限に達した場合は数学の各カテゴリに分けて照合し、同じ arXiv ID を統合します。個別フィードも上限に達した場合や途中でバッチが変わった場合は失敗です。分類の新設時は分割用カテゴリ一覧も更新してください。改訂を含めても RSS 側で除外される高い版番号の改訂は拾えません。[公式 RSS 実装](https://github.com/arXiv/arxiv-rss/blob/869694596189ed1a8f55da591d13a02ef789fe05/feed/database.py)
3. 版付き ID を最大50件ずつ Atom API に渡し、受信数に応じてページを進めます。期待した ID を照合し、欠落や重複はエラーにします。API から著者、主カテゴリ、投稿・更新日時を補います。HTML 版の存在確認は行わず、URL は null とします。
4. 通信は直列で3.1秒以上の間隔を置きます。接続・読み取りタイムアウト、一時障害時の最大3回の試行、Retry-After を実装しています。他の端末からの同時取得も合計の制限に含まれます。[API 利用条件](https://info.arxiv.org/help/api/tou.html)

## JSON と履歴

count は保存したユニーク論文数、duplicates は絞り込み後に重複した件数です。期間、バッチ、取得日時、取得根拠、網羅性の注意、エラー一覧を同じ JSON に記録します。通信・解析失敗でも取得済みのレコードを出力し、終了コード 1 と fetch_failed で不完全な結果を区別します。将来の履歴保存では、バッチ・arXiv ID・版・告知種別を照合し、期間別に成功記録と欠落期間を保持できます。本段階では永続履歴を構築していません。

## GitHub Actions

ワークフローがデフォルトブランチに入った後、Actions → **Fetch arXiv mathematics** → **Run workflow** から実行します。通常は日付欄を空欄にします。標準 Ubuntu ランナーで単体テストと取得を実行し、ログに件数とエラー、Artifact **arxiv-math** に JSON を保存します。保存期間は1日です。取得用ジョブは手動起動のみで、Secrets は不要です。プライベートリポジトリではアカウントの無料利用枠が適用されます。
