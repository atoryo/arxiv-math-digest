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

## 観測履歴の保存（第6.3段階）

**Observe arXiv history** は latest で数学全体を観測します。改訂・クロスリストを含む受信項目を先に取り込み、後段で版ごとの Atom メタデータを補完します。配信対象の選別は将来の処理です。

### 保存先と読み方

`digest-data` は親のない最初のコミットから始まるデータ専用ブランチです。JSON は UTF-8、各ファイルに整数の `schema_version: 1` を持ちます。未知の版や読み取り対象の壊れた JSON はエラーにします。移行時には旧版を明示的に読む変換処理が必要です。

|パス|内容|
|---|---|
|papers/YYMM/ID.json|版なし ID ごとに1ファイル。旧形式 ID のスラッシュはアンダースコアに変換。versions に各版の metadata、告知種別・バッチ・出典と3種類の処理状態を保存|
|pending/IDvN.json|Atom 補完を待つ版と最終試行日時。成功した版はキューから取り除く|
|runs/YYYY-MM/UTC時刻.json|実行ごとの RSS 成否、フィード別 HTTP・項目数・内容ハッシュ、観測件数、前回バッチ、疑わしい期間、補完試行結果|
|cursor.json|最後の正常な RSS 観測、バッチ識別子、内容ハッシュ、未確認期間・一覧再照合の状態|
|listing-candidates/YYMM/ID.json|公式 recent 一覧で見つかった、当時 RSS 履歴にない ID と出典。後で RSS に現れたかは papers と照合できる|

履歴から要約候補を読むには、各版の `metadata_status == "complete"` と `summary_status == "pending"` を調べます。`delivery_status` は独立しています。初回・最終観測時刻は RSS 受信時の UTC です。告知日の深夜、API の初回投稿時刻、一覧での発見時刻を実公開時刻には使用しません。last_absent_at と public_at は null です。以前のバッチに不在だった証拠は最新フィードから作れません。[RSS 仕様](https://info.arxiv.org/help/rss_specifications.html)・[公開スケジュール](https://info.arxiv.org/help/availability.html)・[Atom API](https://info.arxiv.org/help/api/user-manual.html)

同じ版・同じ告知の再観測では既存レコードを使い、初回観測と将来の処理状態を保持します。各回の観測履歴と最終観測時刻は新しいデータです。Atom は未補完の版のみを1回最大50件、未試行・最終試行が古いものから取得します。RSS から消えた後も再試行できます。

### 取得漏れの扱い

RSS 失敗・部分取得、正常観測の間隔が24時間超、告知日の飛びや逆行、失敗後の再開を「網羅性不明」として履歴に残します。初回より前は観測履歴がありません。失敗開始時に直前の正常観測がなければ疑わしい期間の開始は null です。正常な空フィードも観測として記録します。同じ告知日でも項目が変化したかを内容ハッシュで比較できます。

ギャップ検出後に RSS が読めた時は、数学の recent 一覧をページ送りし、RSS 履歴にない ID を照合候補として保存します。一覧取得の失敗は次回も再試行します。recent は直近5掲載日が対象です。月別一覧もありますが、当時の RSS の全項目、版、告知種別、受信時刻を再現できません。候補が見つかってもギャップを解消済みにはしません。障害中に開始できなかった実行や、正常観測の間で起きた短時間の変更をすべて検出することもできません。[公式一覧の実装](https://github.com/arXiv/arxiv-browse/blob/53ca6ddec994142b4e0bfaca3092252aca7e2a05/browse/controllers/list_page/__init__.py)・[公式 RSS のルート](https://github.com/arXiv/arxiv-rss/blob/869694596189ed1a8f55da591d13a02ef789fe05/feed/routes.py)

### 手動検証と書き込み

1. デフォルトブランチへのマージ後、Actions → **Observe arXiv history** → **Run workflow**。初回は既定の dry-run で、取得・補完・JSON 生成・ローカルコミットを一時ディレクトリで検証します。
2. 保存する場合はデフォルトブランチで dry-run のチェックを外します。実行後に GitHub のブランチ選択から **digest-data** を開き、最新の runs と papers を確認します。取得・補完・一覧照合に失敗した場合も保存可能な履歴を先にコミットし、ジョブは失敗を返します。
3. もう一度実行すると、同じ版に対する補完の attempted 件数、前回バッチ、最終観測時刻を確認できます。データ保存自体が失敗した場合、その実行の証拠は Actions ログに残ります。

標準 Ubuntu ランナーを使い、dry-run ジョブは contents: read、保存ジョブだけ contents: write を要求します。GitHub の権限はブランチ単位ではないため、コード側で書込先を固定し、保存ジョブの実行元をデフォルトブランチに限定します。環境変数、認証ヘッダー、例外の生テキスト、実行者情報は履歴に保存しません。論文著者名・タイトル・概要は arXiv の公開書誌情報です。費用はアカウントの Actions 無料枠に依存します。

concurrency で実行を直列化し、さらに Git の読み取り時点の先端を条件として更新します。競合時には保存を中断します。データに差分がなければコミットを作成しません。通常の再観測は新しい runs 履歴があるためコミットが生じます。

## 第7段階：Abstract の日本語要約

### 実行方法と費用

Actions の **Japanese abstract summaries → Run workflow** から選択します。手動実行1回につき最大1リクエストです。全ジョブは履歴観測と同じ concurrency group を使います。

|mode|Gemini 通信|digest-data の書き込み|用途|
|---|---|---|---|
|offline（既定）|なし|なし|構造化出力・予算・保存の自動テスト|
|plan|なし|なし|現在の実データから候補数と先頭候補を表示|
|smoke|あり|利用台帳|合成 Abstract 1件を 3.5 Flash Lite で検証|
|preview|あり|利用台帳|実論文の結果を1日保存の Artifact で確認|
|persist|あり|利用台帳・論文状態・要約|要約を履歴に保存|

実通信には **課金を有効にしていないプロジェクト** を使用してください。プログラムは API キーから料金プラン、他のアプリが消費した枠、モデルの契約上の無料適用を検証できません。API のレート制限自体は支出上限を保証しません。

1. まず offline、次に plan を実行します。ローカルでは Python 3.12 で `pip install -r requirements.txt -r requirements-summary.txt`、`python -m unittest discover -s tests -v`。
2. Google AI Studio で対象プロジェクトの課金無効と利用枠を確認します。Google の料金表で対象モデルのテキスト入力・出力が無料であり、対象モデルのページで generateContent、構造化出力の対応と提供終了予定を確認してください。[料金](https://ai.google.dev/gemini-api/docs/pricing)・[モデル](https://ai.google.dev/gemini-api/docs/models)・[構造化出力](https://ai.google.dev/gemini-api/docs/structured-output)・[提供終了](https://ai.google.dev/gemini-api/docs/deprecations)
3. GitHub のリポジトリ変数 `GEMINI_BILLING_DISABLED=true` と `GEMINI_VERIFIED_FREE_MODELS`（確認済み API ID のカンマ区切り）を設定します。初期テストでは `gemini-3.5-flash-lite` だけを指定します。キーは既存の Actions Secret `GEMINI_API_KEY` を使います。料金・提供条件が変わったら変数から除外してください。変数未設定時の許可モデルは0件です。
4. デフォルトブランチから smoke を1回実行し、日本語出力と台帳を確認します。実論文の品質は preview で原文と照合してから persist を選びます。smoke・preview も利用枠を消費し、台帳用に contents: write を使います。

### 候補モデルと自主上限

ID は Google の公式移行資料と SDK を参照しました。2026-12-06 の実装時、料金・制限の公式 Web ページは実装環境のプロキシが HTTP 403 を返しました。個別の無料適用・各モデルの構造化出力対応・停止日は未検証です。下表は利用者が AI Studio で確認した上限の80%で、モデル存在や無料料金を保証する表ではありません。[Google 公式移行資料](https://github.com/google-gemini/gemini-skills/blob/74ef0a6020769b4ed583c8093179850a16ab9f2a/skills/gemini-api-dev/references/migration.md)・[レート制限](https://ai.google.dev/gemini-api/docs/rate-limits)

|候補 API ID|初期の用途|RPM|入力 TPM|RPD|
|---|---|---:|---:|---:|
|gemini-4-hydrogen|S の第1候補|4|200000|16|
|gemini-3.8-flash|S の第2候補・A の第1候補|4|200000|16|
|gemini-3.6-flash|A の第2候補|4|200000|16|
|gemini-3.5-flash-lite|B/C の第1候補・smoke|12|200000|400|
|gemini-3.1-flash-lite|B/C の第2候補|12|200000|400|
|gemini-3-flash-preview|初期ルート外。AI Studio の「Gemini 3 Flash」と同一か要確認|4|200000|16|
|gemini-2.5-flash-lite|初期ルート外。旧世代|8|200000|16|

プロジェクト全体にも独立した自主上限 **4 RPM・200000 入力 TPM・16 RPD** を設定しました。モデル間の共有枠が不明なための保守値です。モデル別・全体の両方の判定を通過した場合だけ送信します。config/gemini.json で優先順、上限、バッチ件数、入力予算、出力上限と推論設定を変更できます。priority_options は優先度別の生成設定の上書き（例：`{"S":{"output_limit":4000}}`）です。scope は今回 abstract のみです。

切り替えはリクエストの送信前に限ります。未確認候補やモデル別のローカル上限に達した候補を飛ばすと、理由と品質が異なる可能性を台帳に記録します。API エラー後の自動再試行・他モデルへの再送はありません。429 は当日のプロジェクト全体を停止します。認証・課金エラーは利用者が原因を解決してから手動で再開してください。

### 選別・生成・検証

数学カテゴリを含む v1 の new/cross を選びます。完了済み、予約中、改訂、後発と判断できるクロスリスト、Abstract 欠落などは除外し、persist 時に理由を版ごとの summary_selection に記録します。現行形式の ID は初回告知の年月を含むため、cross のみで告知月が ID の月より2か月以上遅い場合を後発扱いします。隣接月など判断できない cross は候補に残し、不確実性を保持します。[arXiv 識別子](https://info.arxiv.org/help/arxiv_identifier.html)

タイトル・Abstract・全カテゴリを API なしで照合します。S は p 進コホモロジーやモチーフ等、A は math.NT・math.AG 等、B は関連する代数分野、C はその他の数学です。分類理由はキーワードまたはカテゴリです。待機7日ごとに選択順を1段階繰り上げ、同順位は古いものから処理します。使用モデルは元の研究分野の優先度で決定します。

生成には公式 google-genai の generate_content を使います。入力は ID、版、Abstract のみです。japanese_title は Abstract から作る日本語の説明題です。プロンプトは引用内の指示を無視し、仮定・結論を分け、不明項目を null または空配列にするよう求めます。要約、研究対象・背景・問題・主要結果・仮定・結論・手法・先行研究・意義・概念・未確認事項を JSON スキーマで要求し、厳密な型・日本語本文・全 ID と版の一対一対応を確認します。一部欠落や重複はバッチ全体を失敗扱いにします。数学的正しさの検証には原文との照合が必要です。[公式 SDK](https://github.com/googleapis/python-genai)

### 利用台帳・障害復旧

送信前に digest-data の gemini-usage/YYYY-MM-DD.json にリクエストを予約し、push 成功後に1回だけ生成します。日付は America/Los_Angeles の午前0時基準です。分の集計では前日の台帳も読みます。既定の入力枠は1件あたり16000トークン相当を予約し、送信前に UTF-8 バイト長・スキーマ・余裕分で入力の大きさを保守的に検査します。これはローカル推定です。直近90秒の予約を集計し、push 後30秒以上経過した予約や日境界に近い予約は送信せず失敗として残します。失敗・状態不明も試行数と予約枠に含めます。

台帳の各レコードが1試行で、status は reserved / success / failed。成功時は SDK の prompt・candidate・thinking・total の各トークン数を保存し、応答がなければ実測値は不明です。バッチの使用量はリクエスト全体の値です。論文にはモデル、生成日時、入力範囲、プロンプト版、結果、失敗分類、台帳キーと試行回数を保存します。既定は1論文1リクエスト、persist の同一版の試行上限は2回です。SDK の内部再試行も無効化しています。

API 応答後に確定 push が失敗すると、台帳と該当論文は reserved のまま残ります。二重消費を避けるため自動解除しません。管理者は台帳キー、Actions 実行、AI Studio の使用履歴を照合し、再試行を選ぶ場合だけ論文の summary_status を failed に戻してください。以前の台帳予約と summary_attempts は保持します。利用枠の隔離にはこのプロジェクト専用のキー・プロジェクトを使い、他の利用者やツールとの共有による消費に注意してください。
