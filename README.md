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

## arXiv の定期観測とメタデータ補完（第6.5段階）

**Observe arXiv history** は、arXiv の公式数学全体 RSS（`https://rss.arxiv.org/rss/math`）を観測します。改訂・クロスリストを含む受信項目を版ごとに保存し、後段で Atom メタデータを補完します。既存のオフライン一次選別は保存済みメタデータを参照できます。観測ワークフローから Gemini API や Discord への通信は発生しません。重要論文の日次通知は今後の配信段階で扱います。

### 定期観測の有効化

GitHub Actions の cron は `13,43 * * * *` です。UTC・日本時間とも毎時13分と43分が起動予定で、定期観測の保存ジョブはデフォルトブランチでのみ実行されます。

1. 既定では無効です。有効にするには、GitHub の **Settings → Secrets and variables → Actions → Variables → New repository variable** で `ARXIV_OBSERVE_ENABLED` を作り、値を `true` にします。
2. 無効にするには変数を削除するか `false` に変更します。すでに開始した実行は Actions 画面で確認できます。手動実行はこの変数と独立しています。

GitHub の負荷により、定期起動は遅延または欠落することがあります。公開リポジトリでは、リポジトリのアクティビティが60日間ないと定期ワークフローが無効になります。必要に応じて Actions 画面でワークフローを再有効化してください。標準の Ubuntu ランナーと既存の GitHub・arXiv の機能を使用し、追加の有料サービスは不要です。Actions の課金条件はリポジトリの公開設定とアカウントの無料利用枠に従います。[GitHub Actions の定期実行](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

### 保存先と読み方

`digest-data` は親のない最初のコミットから始まるデータ専用ブランチです。JSON は UTF-8、各ファイルに整数の `schema_version: 1` を持ちます。未知の版や読み取り対象の壊れた JSON はエラーにします。移行時には旧版を明示的に読む変換処理が必要です。

|パス|内容|
|---|---|
|papers/YYMM/ID.json|版なし ID ごとに1ファイル。旧形式 ID のスラッシュはアンダースコアに変換。versions に各版の metadata、告知種別・バッチ・出典と3種類の処理状態を保存|
|pending/IDvN.json|Atom 補完を待つ版と最終試行日時。成功した版はキューから取り除く|
|runs/YYYY-MM/UTC時刻.json|実行ごとの RSS 成否、フィード別 HTTP・項目数・内容ハッシュ、バッチ状態、観測件数、前回バッチ、疑わしい期間、補完試行・成功・失敗・残件数|
|cursor.json|最後の正常な RSS 観測、バッチ識別子、内容ハッシュ、未確認期間・一覧再照合の状態|
|listing-candidates/YYMM/ID.json|公式 recent 一覧で見つかった、当時 RSS 履歴にない ID と出典。後で RSS に現れたかは papers と照合できる|

履歴から要約候補を読むには、各版の `metadata_status == "complete"` と `summary_status == "pending"` を調べます。`delivery_status` は独立しています。初回・最終観測時刻は RSS 受信時の UTC です。告知日の深夜、API の初回投稿時刻、一覧での発見時刻を実公開時刻には使用しません。last_absent_at と public_at は null です。以前のバッチに不在だった証拠は最新フィードから作れません。[RSS 仕様](https://info.arxiv.org/help/rss_specifications.html)・[公開スケジュール](https://info.arxiv.org/help/availability.html)・[Atom API](https://info.arxiv.org/help/api/user-manual.html)

同じ版・同じ告知の再観測では既存レコードを使い、初回観測と既存の処理状態を保持します。RSS の ID・版・タイトル・カテゴリ・入手できた概要は受信時に保存します。著者一覧・主カテゴリ・初回投稿日時・更新日時は Atom で補完し、概要が RSS から得られなかった場合も Atom から補います。補完済みの版は再投入されません。正常な空フィード、再観測、RSS 取得失敗でも、未補完の版があれば処理します。

Atom は未試行または最終試行が古い順に、1回最大50版を既存のバッチリクエストで取得します。649件がすべて未補完の別々の版なら、各回が上限まで正常に進む場合に13回、初回からおよそ6時間を要します。短い応答や一部失敗、実行欠落がある場合は後続回に繰り越します。上限は既存の50版を維持し、HTTP リクエストは単一クライアントが直列に3.1秒以上の間隔で送ります。一時障害には既存の待機・再試行を適用します。[arXiv API 利用条件](https://info.arxiv.org/help/api/tou.html)

### 取得漏れの扱い

RSS 失敗・部分取得、正常観測の間隔が24時間超（定期実行時は90分超）、告知日の飛びや逆行、失敗後の再開を「網羅性不明」として履歴に残します。初回より前は観測履歴がありません。失敗開始時に直前の正常観測がなければ疑わしい期間の開始は null です。正常な空フィードも観測として記録します。RSS チャンネルの `pubDate` を前回の正常観測と比較して新しいバッチを判定し、同一告知日時の内容変化をハッシュで区別します。

ギャップ検出後に RSS が読めた時は、数学の recent 一覧をページ送りし、RSS 履歴にない ID を照合候補として保存します。一覧取得の失敗は次回も再試行します。recent は直近5掲載日が対象です。月別一覧もありますが、当時の RSS の全項目、版、告知種別、受信時刻を再現できません。候補が見つかってもギャップを解消済みにはしません。障害中に開始できなかった実行や、正常観測の間で起きた短時間の変更をすべて検出することもできません。[公式一覧の実装](https://github.com/arXiv/arxiv-browse/blob/53ca6ddec994142b4e0bfaca3092252aca7e2a05/browse/controllers/list_page/__init__.py)・[公式 RSS のルート](https://github.com/arXiv/arxiv-rss/blob/869694596189ed1a8f55da591d13a02ef789fe05/feed/routes.py)

### 手動検証と書き込み

1. デフォルトブランチへのマージ後、Actions → **Observe arXiv history** → **Run workflow**。初回は既定の dry-run で、取得・補完・JSON 生成・ローカルコミットを一時ディレクトリで検証します。
2. 保存する場合はデフォルトブランチで dry-run のチェックを外します。実行後に GitHub のブランチ選択から **digest-data** を開き、最新の runs と papers を確認します。取得・補完・一覧照合に失敗した場合も保存可能な履歴を先にコミットし、ジョブは失敗を返します。
3. **Job Summary** で観測日時・告知バッチ・RSS 状態・件数・補完進捗・網羅性の注記・保存結果を確認します。観測・初回・既知は版なし ID で数えます。改訂は改訂告知があった ID の件数で、初回・既知と重複し得ます。補完は版単位です。保存実行後に再観測すると、前回までに補完済みの版が再試行されないことを確認できます。永続保存に失敗すると、Job Summary とログに失敗が出ます。

標準 Ubuntu ランナーを使い、dry-run ジョブは contents: read、保存ジョブだけ contents: write を要求します。GitHub の権限はブランチ単位ではないため、コード側で書込先を固定し、保存ジョブの実行元をデフォルトブランチに限定します。環境変数、認証ヘッダー、例外の生テキスト、実行者情報は履歴に保存しません。論文著者名・タイトル・概要は arXiv の公開書誌情報です。費用はアカウントの Actions 無料枠に依存します。

既存の `digest-data-writer` グループで、要約処理と観測ジョブを直列化します。無効な定期観測はグループに入りません。実行中の処理は後続ジョブによってキャンセルされませんが、GitHub Actions の既定の待機枠は1件で、後続ジョブが先に待機していた実行を置き換えることがあります。実行順と全回の完走は保証されません。保存時は Git の読み取り時点の先端を条件として更新し、先端が変わっていれば保存を中断します。通常の再観測でも runs 履歴が追加されます。[GitHub Actions の排他制御](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)

## 第7段階：Abstract の日本語要約

### 実行方法と費用

Actions の **Japanese abstract summaries → Run workflow** から選択します。persist は1論文ずつ確定して次に進みます。実通信の既定は最大1論文です。全ジョブは履歴観測と同じ concurrency group を使います。

|mode|Gemini 通信|digest-data の書き込み|用途|
|---|---|---|---|
|offline（既定）|なし|なし|構造化出力・予算・保存の自動テスト|
|plan|なし|なし|現在の実データから候補数と先頭候補を表示|
|smoke|あり|利用台帳|合成 Abstract 1件を 3.5 Flash Lite で検証|
|preview|あり|利用台帳|実論文の結果を1日保存の Artifact で確認|
|paper|あり|利用台帳|argument に指定した実論文1件を公式 Atom から読み、原文と結果を Artifact に保存|
|reservations|なし|なし|未確定予約と停止キーを表示|
|recover / unlock|なし|復旧履歴|argument のキーを照合して予約を解放、または停止を解除|
|persist|あり|利用台帳・論文状態・要約|要約を履歴に保存|

実通信には **課金を有効にしていないプロジェクト** を使用してください。プログラムは API キーから料金プラン、他のアプリが消費した枠、モデルの契約上の無料適用を検証できません。API のレート制限自体は支出上限を保証しません。

1. まず offline、次に plan を実行します。ローカルでは Python 3.12 で `pip install -r requirements.txt -r requirements-summary.txt`、`python -m unittest discover -s tests -v`。
2. Google AI Studio で対象プロジェクトの課金無効と利用枠を確認します。Google の料金表で対象モデルのテキスト入力・出力が無料であり、対象モデルのページで generateContent、構造化出力の対応と提供終了予定を確認してください。[料金](https://ai.google.dev/gemini-api/docs/pricing)・[モデル](https://ai.google.dev/gemini-api/docs/models)・[構造化出力](https://ai.google.dev/gemini-api/docs/structured-output)・[提供終了](https://ai.google.dev/gemini-api/docs/deprecations)
3. GitHub のリポジトリ変数 `GEMINI_BILLING_DISABLED=true` と `GEMINI_VERIFIED_FREE_MODELS`（確認済み API ID のカンマ区切り）を設定します。初期テストでは `gemini-3.5-flash-lite` だけを指定します。キーは既存の Actions Secret `GEMINI_API_KEY` を使います。料金・提供条件が変わったら変数から除外してください。変数未設定時の許可モデルは0件です。
4. デフォルトブランチから smoke を1回実行し、日本語出力と台帳を確認します。実論文の品質は preview で原文と照合してから persist を選びます。smoke・preview も利用枠を消費し、台帳用に contents: write を使います。

### 候補モデルと自主上限

ID は Google の公式移行資料と SDK を参照しました。2026-12-06 の実装時、料金・制限の公式 Web ページは実装環境のプロキシが HTTP 403 を返しました。利用者は対象プロジェクトの従量課金無効を確認済みです。3.5 Flash Lite の実通信と構造化出力は第7段階の smoke で成功しました（入力153、出力173）。他候補の無料適用と提供状況は別途確認が必要です。下表は利用者が AI Studio で確認した上限の80%で、モデル存在や無料料金を保証する表ではありません。[Google 公式移行資料](https://github.com/google-gemini/gemini-skills/blob/74ef0a6020769b4ed583c8093179850a16ab9f2a/skills/gemini-api-dev/references/migration.md)・[レート制限](https://ai.google.dev/gemini-api/docs/rate-limits)

|候補 API ID|初期の用途|RPM|入力 TPM|RPD|
|---|---|---:|---:|---:|
|gemini-4-hydrogen|S の第1候補|4|200000|16|
|gemini-3.8-flash|S の第2候補・A の第1候補|4|200000|16|
|gemini-3.6-flash|A の第2候補|4|200000|16|
|gemini-3.5-flash-lite|B/C の第1候補、S/A の確認済み代替・smoke|12|200000|400|
|gemini-3.1-flash-lite|B/C の第2候補|12|200000|400|
|gemini-3-flash-preview|初期ルート外。AI Studio の「Gemini 3 Flash」と同一か要確認|4|200000|16|
|gemini-2.5-flash-lite|初期ルート外。旧世代|8|200000|16|

プロジェクト全体にも独立した自主上限 **12 RPM・200000 入力 TPM・400 RPD** を設定しました。モデル間の共有枠が不明なための保守値です。モデル別・全体の両方の判定を通過した場合だけ送信します。config/gemini.json で優先順、上限、バッチ件数、入力予算、出力上限と推論設定を変更できます。priority_options は優先度別の生成設定の上書き（例：`{"S":{"output_limit":4000}}`）です。scope は今回 abstract のみです。

切り替えはリクエストの送信前に限ります。未確認候補やモデル別のローカル上限に達した候補を飛ばすと、理由と品質が異なる可能性を台帳に記録します。API エラー後の自動再試行・他モデルへの再送はありません。429 はプロジェクトを停止します。unlock 後も同じ太平洋暦日の生成は禁止します。認証・課金エラーは利用者が原因を解決してから手動で再開してください。

### 選別・生成・検証

数学カテゴリを含む v1 の new/cross を選びます。完了済み、予約中、改訂、後発と判断できるクロスリスト、Abstract 欠落などは除外し、persist 時に理由を版ごとの summary_selection に記録します。現行形式の ID は初回告知の年月を含むため、cross のみで告知月が ID の月より2か月以上遅い場合を後発扱いします。隣接月など判断できない cross は候補に残し、不確実性を保持します。[arXiv 識別子](https://info.arxiv.org/help/arxiv_identifier.html)

タイトル・Abstract・全カテゴリを API なしで照合します。S は p 進コホモロジーやモチーフ等、A は math.NT・math.AG 等、B は関連する代数分野、C はその他の数学です。分類理由はキーワードまたはカテゴリです。待機7日ごとに選択順を1段階繰り上げ、同順位は古いものから処理します。使用モデルは元の研究分野の優先度で決定します。

生成には公式 google-genai の generate_content を使います。入力は ID、版、原題、主カテゴリ、全カテゴリ、Abstract です。include_authors で著者名を追加できます。日本語タイトルは原題の訳とし、数学的主張は Abstract を根拠にします。priority_options の detail と output_limit で優先度別の詳しさを指定できます。プロンプトは引用内の指示を無視し、仮定・結論を分け、不明項目を null または空配列にするよう求めます。要約、研究対象・背景・問題・主要結果・仮定・結論・手法・先行研究・意義・概念・未確認事項を JSON スキーマで要求し、厳密な型・日本語本文・全 ID と版の一対一対応を確認します。一部欠落や重複はバッチ全体を失敗扱いにします。数学的正しさの検証には原文との照合が必要です。[公式 SDK](https://github.com/googleapis/python-genai)

### 利用台帳・障害復旧

送信前に digest-data の gemini-usage/YYYY-MM-DD.json にリクエストを予約し、push 成功後に1回だけ生成します。日付は America/Los_Angeles の午前0時基準です。分の集計では前日の台帳も読みます。予約量はプロンプト・JSON 入力・スキーマの UTF-8 バイト数に512を加えたローカル推定値です。16000 は入力受付の上限です。トークン数の厳密な上界は保証できません。分の集計では予約値と取得済み実測値の大きい方を採用します。直近90秒の予約を集計し、push 後30秒以上経過した予約や日境界に近い予約は送信せず失敗として残します。失敗・状態不明も試行数と予約枠に含めます。

台帳の各レコードが1試行で、status は reserved / success / failed / released_unknown。成功時は SDK の prompt・candidate・thinking・total の各トークン数を保存し、応答がなければ実測値は不明です。バッチの使用量はリクエスト全体の値です。論文にはモデル、生成日時、入力範囲、プロンプト版、結果、失敗分類、台帳キーと試行回数を保存します。既定は1論文1リクエスト、persist の同一版の試行上限は2回です。SDK の内部再試行も無効化しています。

API 応答後に確定 push が失敗すると、台帳と該当論文は reserved のまま残ります。二重消費を避けるため自動解除しません。管理者は reservations で予約日時、対象論文、モデル、件数・入力予約量を確認してください。Actions と AI Studio の履歴を照合して再処理を選ぶときは、recover の argument に予約キーを指定します。過去の試行を released_unknown として残し、同じキーで予約中の論文だけを再度候補にします。次の persist では新しい利用枠を予約します。recover 自体は Gemini を呼びません。

### 連続処理・安全停止・実論文検証

persist の max_papers（既定1）と max_seconds（既定300）を指定します。日次上限は次回の実行に繰り越し、RPM/TPM はモデル・全体両方に空きができるまで待って再判定します。残り時間を超える待機は行いません。時間設定は新規送信・待機の期限で、開始済みリクエストの確定保存は期限後も行います。各成功は次の送信前に確定します。

API エラー・不正な出力は同一実行で再送せず終了します。認証、課金・権限、429 は gemini-usage/control.json に停止理由とキーを保存し、以降の実行にも適用します。原因を解決した後で unlock に停止キーを指定してください。HTTP 5xx、通信障害、JSON や ID・版の検証失敗は台帳の reason で判別できます。Git 保存エラーの場合はジョブ失敗と reservations を確認してください。

paper モードの argument は例として `0704.0002v1` の形式です（数学カテゴリが必須）。版省略時は公式 Atom 応答の版を使います。ID・指定版を照合してから、原題、Abstract、生成結果、選択モデル、トークン数を1日限定 Artifact に保存します。通常の papers、補完キュー、配信状態は更新しません。paper・smoke・preview は1回につき最大1論文です。

### 第7.6段階：数式・用語・主要結果の品質検証

新規生成にはプロンプト `abstract-ja-3` と要約スキーマ `2` を使います。ID・版、単一の assumptions / conclusions など従来の欄を保持し、results に結果ごとの対象・仮定・不要な仮定・結論・手法・未確認事項を保存します。scope は abstract 固定です。evidence は Abstract の連続する原文引用で、照合後に Python 文字位置の半開区間 evidence_span を付けます。同じ引用が複数あれば最初の位置です。旧版の完了済み要約はそのまま読み出せます。

原題と Abstract の `$…$`、`$$…$$`、`\(…\)`、`\[…\]` を出現単位で保護します。Gemini は例として `[[MATH_TOKEN_1_001]]` を受け取り、要約検証時にその論文の対応表から原文を復元します。同じ式を複数回参照できます。quality.formulas に元の LaTeX・出典欄・位置、unused_in_summary に日本語欄で再使用されなかった識別子を記録します。引用だけで使った式も未使用一覧に残ります。未使用のみでは失敗にしません。閉じ忘れや区切り外の未対応 LaTeX は生成前に停止し、persist では該当論文に失敗理由を残します。

モデルに渡すのは config/math-glossary.json のうち、保護後の原題・Abstract に語境界付きで一致する語だけです。推奨訳は文脈に応じて調整し、訳に確信がない場合は原語を添えるよう指示します。数式や日本語を辞書で一括置換する処理はありません。

標準 JSON では `"\\nabla"` の復号結果はバックスラッシュと nabla、`"\nabla"` は改行と abla です。旧経路は SDK の reply.text を Pydantic で JSON 解析しており、後処理の json.dumps は復号済みの改行を修正しません。回帰テストでは単一エスケープで起こる破損を再現しました。過去のモデル生応答と SDK が返した文字列の対照記録がないため、報告された3実行で破損が最初に生じた段階は特定できません。

検証エラーには未知・破損トークン、制御文字・新出ギリシャ文字などの疑わしい表記、既知の誤訳、根拠引用の不一致を区別して記録します。重要条件の検査は英語句（not necessarily proper、with coefficients）を使う限定的なルールです。原文の数式が文字単位で一致しても、仮定と結論の論理関係、比較の向き、全主要結果の網羅性や訳語の正しさは保証できません。

再検証は Actions → **Japanese abstract summaries** → **paper** を選び、argument に `1905.08229v1`、`1503.02461v1`、`1012.2523v4` を1件ずつ指定します。各実行は通常の1回分の生成枠を使い、追加の品質判定 API は呼びません。Artifact の source と summary.results、quality、unknowns を照合してください。特に曲線の固有性を要求しないこと、係数付きの場合の結果、復元した式がどの主張に掛かるかを確認します。

### 第7.6.1段階：生成が失敗したときの診断

1905.08229v1 の旧実行では、2試行とも入力668、出力は997・1248トークンで、設定上限は4000でした。旧コードは終了理由が STOP 以外の応答を空文字に変換し、空応答・JSON 構文・スキーマ・日本語本文などの失敗を invalid_output に集約していました。ID 不一致と既知の数学品質エラーは当時も別コードでした。該当実行の Artifact は0件で、台帳に生応答・終了理由はありません。消費量だけから原因や打ち切りの有無は特定できません。[失敗した実行](https://github.com/atoryo/arxiv-math-digest/actions/runs/47731113242)

新規生成は abstract-ja-4、出力スキーマは引き続き2です。入力に論文別の formula_reference（識別子 → 元の LaTeX）を追加しました。モデルは対応表で数式の意味を参照し、出力と引用には保護された識別子を使います。対応表を含む実際の JSON ペイロードが予約量の計算に入ります。

利用台帳の diagnostic と失敗時のログには、finish_reason、reason、issues を記録します。終了理由が得られない場合は null または UNKNOWN です。issues の path は JSON 内のフィールド名と0始まりの配列位置です。スキーマエラーは先頭12件まで、未定義のキー名は <field> と表示します。

|診断コードの例|確認する箇所|
|---|---|
|generation_not_stop / empty_response / candidate_count|終了理由、候補の有無・数|
|json_syntax|JSON 文書としての構文|
|missing_field / field_type / extra_field / schema_validation|必須キー、型、余分なキー、列挙値や長さなど|
|non_japanese_summary / identity_mismatch|日本語本文、入力との ID・版・件数の対応|
|unknown_math_token / damaged_math_token|対象論文の数式識別子|
|evidence_not_in_abstract|results 内の原文引用|
|missing_properness_qualification / missing_coefficients_result / missing_unknowns|不要な仮定、係数付き結果、未確認事項|

再検証は **Japanese abstract summaries → Run workflow** で paper を選び、argument に 1905.08229v1 を指定します。失敗診断をダウンロードしたいときだけ diagnostics をオンにします。生成後の検証失敗時は gemini-paper-diagnostic に診断 JSON を1日保存します。原文のモデル応答、例外本文、不正フィールドの値は含めません。成功時の Artifact は従来どおりです。SDK による内部再送や自動修復の追加呼び出しはありません。手動再実行は新しい予約を消費します。offline では Gemini に接続しません。

### 第7.6.2段階：生成項目と参照範囲

abstract-ja-5 では Gemini が各主要結果の仮定・結論・根拠引用を生成し、Python が実際に提供した資料の範囲を付与します。モデルの生成スキーマに scope は含まれません。ID・版、数式、Abstract 内の引用などを検証した後、各結果を従来と同じ scope="abstract"、保存スキーマ2で記録します。モデルが独自に scope を返した場合は余分なフィールドとして拒否します。ID と版は論文の対応付けに必要なため引き続き照合します。

1905.08229v1 の旧診断では生成終了理由が STOP で、4件の results すべての scope に検証エラーがありました。具体的な応答値は未確認です。再検証には paper モードで同じ版を指定し、Artifact の prompt_version と各 results の scope・evidence_span を確認してください。

### 第7.6.3段階：未確認事項の出典と品質判定

`abstract-ja-6` では、モデルが数学的読解で残った疑問を `unknowns` に記します。スキーマと品質検証を通過した後、Python は論文全体の `methods`、`assumptions`、`prior_work` がそれぞれ null のとき、Abstract に基づく生成結果でその項目が未確認である旨を追記します。原文に情報があるかは判断できません。モデルによる項目は順序を保ち、同じ定型文があれば追加を省きます。結果別の配列は空でもそのまま保存します。

保存スキーマは2です。`quality.unknowns.model_count` は先頭にあるモデル由来の項目数、`added` は Python が追記した項目の「根拠の欄 → 0 始まりの位置」です。既存の完了済み要約にはこの診断がない場合があり、自動再生成は行いません。

| 判定 | 検査・処理 | 解釈できる範囲 |
|---|---|---|
| 拒否 | JSON の構文・必須欄・型・余分な欄、ID・版・件数、未知・破損した数式識別子、引用の不一致 | 誤った論文への保存や、出典を照合できない結果を防ぐ |
| 決定論的処理 | 元の数式の復元、引用位置、各結果の参照範囲、論文全体の null に対する未確認事項 | 数学的な仮定や結論を推測しない |
| 診断のみ | 要約で使わなかった数式の一覧 | 式の省略が妥当かは個別に確認する |
| 限定的な規則による拒否 | 制御文字・生の LaTeX、数式がある論文での新出ギリシャ文字、既知の誤訳、日本語文字を含まない本文、特定の英語句に対する固有性・係数付き結果の脱落 | 引用では改行を許す。語句・文字の一致には誤検出と見逃しがある |
| 人による照合 | 仮定と結論の論理関係、不要な仮定、係数付き拡張の範囲、記号の取り違え、訳語・日本語の適切さ | 引用や数式が原文と一致しても意味や網羅性は確定しない |

現在は連続処理中の1件の生成失敗で実行を終了します。数百件を扱う段階では、1論文1リクエストを基本に、個別の品質失敗を台帳に確定後、その ID・版を実行内の再選択から外して次へ進む設計が考えられます。終了時は部分失敗と件数を報告し、再試行は別予約と回数上限の対象とします。認証・課金・429、予約や確定保存の障害は実行全体の停止対象です。

## 研究関心による一次選別（手動プレビュー）

数学全分野の書誌・Abstract を保存した上で、詳細に読む候補を絞ります。将来の日次配信の目安は最大10件です。今回の一次選別はその前段で、スコアは設定した研究関心との機械的な関連性を表します。従来の S/A/B/C は要約時のモデルや詳細度の選択に使われ、一次選別の実行で既存の要約対象や完了状態は変化しません。

### プロファイルとスコア

`config/research-profile.json` に18分野の暫定的な関心度（0より大きく100以下）、表記揺れを含む語句、関連カテゴリ、共起条件を定義しました。`cooccurrences` の各組は、タイトル内または Abstract 内に組の全語が現れる条件です。`watch_authors` は任意の公開著者名で、初期値は空です。設定を変更したら `version` を更新し、同じデータコミットで再実行すると比較できます。

- Unicode NFKC、大小文字、ハイフン・句読点、簡単な LaTeX 表記を正規化して単語境界で照合します。単複・不規則変化は辞書の語句で指定します。単独の prism は加点しません。
- 各分野の内容点はタイトルで重みの100%、Abstract で85%（小数切り捨て）です。全一致の**最大値**に、関連カテゴリ点（主カテゴリ8点、副カテゴリのみ4点）と注目著者の完全名一致15点をそれぞれ一度だけ加え、100点を上限とします。複数分野・繰り返しの一致は根拠に残します。
- 75点以上を有力、42〜74点を境界、42点未満を通常非選出とします。タイトル・Abstract・カテゴリ集合のいずれかを欠く場合は情報不足に分類し、部分的な一致と不足項目を保存します。候補上限80件に達しても有力候補は全員通過します。収まらない境界候補には `over_limit` が残ります。同点は arXiv ID 順です。最低件数の設定はありません。

### 検証方法と出力

Actions → **Preview research selection** → **Run workflow** でデータ版を選びます。既定は `digest-data` の最新スナップショットです。12月7日の649件を再現するには `data_ref` に `bbe8b741b2ccb8193108ef9f5aedc21ebd03fcdd` を指定します。処理は読み取り専用で、外部生成APIは使いません。ローカルでは Python 3.12 の標準ライブラリだけで同じ処理を実行できます。

```bash
git fetch origin digest-data
git worktree add --detach ../digest-data-preview FETCH_HEAD
python3.12 src/research_screen.py ../digest-data-preview --output selection.json \
  --summary selection.md --data-commit "$(git -C ../digest-data-preview rev-parse HEAD)"
```

集計単位はスナップショット内の **arXiv ID** です。数学の v1 に new/cross の記録があるものを1回評価します。改訂版との併存、要約済み、過去の非選出は二重計上を生じません。既存の要約選別と同様、明らかに古い追加クロスリストは除外し、初回公開か判別できない cross はフラグ付きで残します。全履歴を対象とするため、複数日蓄積されたスナップショットでは日別件数と異なります。

Job Summary は件数・分布・上位30件、Artifact `research-selection-preview`（1日）は全評価、対象外の理由、入力のデータコミット、使用したプロファイルを含みます。保存件数は評価件数と対象外件数の和、評価件数は4分類の和です。カテゴリ別・分野別の通過数は複数該当を含みます。次段階では `papers` の `passed=true` の ID・版を同じデータコミットのメタデータに結合できます。情報不足はメタデータ補完後の再選別に回せます。

見落とし検証では閾値前後の全行をスコア順に確認できます。`audit_sample` は通常非選出と上限超過で非通過になった境界候補から、seed・ID・版の SHA-256 順で最大10件を取り出します。用語辞書にない主題、共起語の関係、言及が論文の主題かどうかは人による照合が必要です。この抽出で再現できるのは標本であり、選別精度や見落とし率には別途評価が必要です。

### 第7.6.4段階：日本語本文の診断と限定的な再生成

`abstract-ja-7` は生成スキーマの自然言語欄ごとに日本語での記述を指定します。summary は研究内容を説明する文、evidence は数式識別子を保持した原文の連続引用です。1905.08229v1 の旧診断から分かるのは、終了理由が STOP で、summary が日本語文字の検査を通過しなかったことまでです。文字の有無から言語・翻訳や数学的主張の正確さは確定できません。新しい失敗診断には文字数・日本語文字数・空白のみかを記録します。

手動の **Japanese abstract summaries** で `regenerate` を選ぶと、paper / persist に限り、1論文ずつ処理して個別の検証失敗後に最大1回再生成します。既定はオフです。CLI は `--max-regenerations 0|1`、省略時は config/gemini.json の設定を使います。

| 状況 | 動作 |
|---|---|
| STOP の応答が空、日本語本文・JSON・スキーマ・ID/版・数式・原文引用・既知の用語や条件の検証に失敗 | 許可リストにあるコードについて、元の資料と同じスキーマに、安全なコード・位置・対応する修正指示を加えて再生成可能。全件の対応表は src/summary_retry.py |
| 入力数式の抽出失敗、候補件数の異常、STOP を確認できない応答 | 追加生成せず個別失敗を記録。persist は次の候補へ進む |
| 認証・課金・権限・429 | 全体を停止し、既存の停止状態を保存。解除は明示操作。429 は解除後も同じ太平洋暦日内の送信を停止 |
| 通信障害・5xx、安全に保存できない応答、予約失効・保存競合 | 全体を停止。未確定予約は reservations で確認し、必要時に recover を使用 |
| 短期上限・日次上限・期限 | 期限内で短期上限の解除を待てる場合だけ再開。追加予約が取れなければ送信せず、初回の失敗と消費を保持 |

台帳は各試行を個別に事前予約・確定し、再生成から初回を `retry_of` で参照します。予約見積もりは修正指示・スキーマ・入力を含みます。SDK の試行は1予約あたり1回です。初回の生応答は保存・再入力しません。結果の保存スキーマは2で、完了済み論文は既存の対象外条件を維持します。

`max_papers` は論文数です。再生成は件数枠をもう一度使わず、時間枠・API利用枠は使います。persist は同一実行内で処理済みIDを再選択せず、次回以降も論文単位の累積予約上限（初期値2、未確定予約の手動復旧分を除く）を適用します。再生成を無効にして一括入力を選んだ場合は従来どおりリクエスト全体で検証します。paper の明示的な再実行は独立した検証です。

実行末尾の「実行集計」に成功・失敗論文数、再生成呼び出し数、停止理由、予約件数・入力見積もり合計、応答から確認できたトークン数、確定を確認できなかった予約数を出力します。確定した個別失敗が残る persist は後続の成功を保存したうえで終了コード1を返します。強制終了時などは台帳が復旧の根拠です。

オフライン検証は **offline** を使用します。実モデルで確認するときだけマージ後の main で **paper**、argument に `1905.08229v1`、必要に応じて regenerate・diagnostics を選びます。許可した場合のAPI消費は最大2リクエストです。初回の成功時は1回で終了します。

## 研究関心による二次評価・見落とし検証（手動）

**Secondary research review** の既定は `plan` です。固定した観測コミットを読み、一次通過と全カテゴリ中の math.NT・math.AG の和集合を作り、その外側の非通過論文から seed と版付き ID のハッシュ順で最大10件を追加します。情報不足は別に記録します。カテゴリ・抽出・バッチ件数・ランク・配信上限は `config/secondary-review.json` で設定します。`review_examples` は対象内の回帰例に印を付け、最初に少数で照合できる順序を指定します。点数への加点はありません。

| モード | 操作と出力 |
|---|---|
| offline | 模擬応答でテスト。固定コミットのローカルコピーを用意した場合は `REVIEW_FIXED_DATA=/path/to/snapshot python -m unittest discover -s tests -v` で固定データ検査も実行できます。 |
| plan | Gemini 通信・書き込みなし。選定理由、全未処理分と今回の上限でのリクエスト数、入力予約の見積もり、既存評価の再利用を表示します。 |
| evaluate | main で明示選択したときだけ実通信します。初期値は最大5論文です。`regenerate` は既定オフです。結果は digest-data の research-reviews、予約は共有の gemini-usage に保存します。 |

最初の検証はマージ後に Actions → **Secondary research review → Run workflow** から plan を実行し、Job Summary と1日保存の Artifact を確認します。固定コミット `bbe8b741b2ccb8193108ef9f5aedc21ebd03fcdd` では417件中、一次通過18件と非通過の NT・AG 42件で60件、抜き取り後70件です。実通信を選ぶ場合は同じコミットで evaluate、maximum=5 としてください。成功した論文は同じ条件の次の実行で再利用します。

モデルには原題・Abstract・主カテゴリ・全カテゴリと研究分野の重み・用語・共起条件・関連カテゴリを提供します。短い日本語の理由、原文引用、関連分野、主題か言及か、不確実性と未確認事項を求めます。一次点や選出理由はモデル入力から除外します。直接関連性40・基盤理論20・主張が正しい場合の潜在的重要性20・研究への有用性15・確認の優先性5を個別に整数で出力させ、Python が範囲・版付き ID の集合・重複・引用を検証して合計します。Abstract だけでは証明や新規性を確認できません。

ランク下限は S+ 95、S 85、A 70、B 50、C 0。S+〜A を合計点の降順（同点は版付き ID 順）で、各配信日最大10件までプレビューします。初観測の JST 09:00 を境に次の配信日を割り当てます。公開時刻の推定には使用しません。あふれた候補は carryover、日付不明は undated に残します。繰越の自動送信や詳細要約対象への反映はありません。

**結果の読み方**　rescued_for_review は一次非通過から再点検に回した全件、promoted はその中で実際に A 以上となった論文です。downgraded は一次通過で B/C の論文です。未評価・情報不足・確定失敗・未確定予約には点を与えません。抽出標本から見落とし率は確定できません。

### 論文単位の確定と再評価（第7.7.5段階）

`research-review-ja-2` は理由・不確実性・未確認事項・分野名に日本語を指定し、専門用語の原語併記を許容します。evidence は翻訳せず原文と照合します。rationale の検査は日本語文字の有無を確認するもので、翻訳や数学的判断の正確さには人による確認が必要です。

JSON の構文、重複したオブジェクトキー、最外層のスキーマと ID・版を検査します。入力にない ID・版や帰属不能な項目があれば応答全体を拒否します。既知の版付き ID の重複・欠落、型や範囲、引用、日本語の違反は該当論文の失敗として確定し、一意に照合できた正常な論文は同じ Git 更新で保存します。応答順には依存しません。Job Summary と Artifact に論文ごとの状態・理由・位置・再生成の有無を出し、日本語検査の失敗には文字数と空白のみかを記録します。使用量はリクエストごとに一度計上します。部分成功の予約は台帳で partial、失敗が残った実行は終了コード1です。

| 設定 | 初期値 | 意味 |
|---|---:|---|
| maximum（手動入力） | 5 | 1回の実行で最初に選ぶ論文数 |
| batch_size | 2 | 1予約にまとめる最大論文数（1〜5）。入力・出力上限でも分割 |
| max_requests | 70 | 再生成を含む1実行の総予約上限 |
| max_attempts_per_input | 4 | 同じ内容・評価条件の論文ごとの累積予約上限。手動再評価や未確定予約も計上 |
| max_seconds | 900 | 準備・短期枠待機・送信開始の期限。API タイムアウトも残り時間内に制限 |

再生成は既定オフです。選択した場合も、STOP 後の許可された検証失敗に対し、失敗論文だけを独立予約で最大1回再生成します。確定履歴は research-review-attempts にリクエスト別で保存し、最新状態は research-reviews に保存します。短期枠は期限内で待って再検査し、日次上限、認証・課金・429、通信・予約・確定保存の障害は全体を停止します。未確定予約があれば共有台帳の reservations / recover を使います。復旧で過去の利用量は取り消されません。

**履歴の互換性**　新キーは版付き ID、原題、Abstract、カテゴリと主カテゴリを含む論文入力ハッシュ、プロファイル内容、評価方式、プロンプト本文・版、生成スキーマ、モデルから作ります。観測コミットは出典として記録します。別のコミットでも内容と評価条件が同じなら結果を再利用し、ランク閾値だけの変更は既存点で再計算します。旧プロンプトの履歴は元の場所に保持します。新プロンプトによる通常実行では新条件で初評価となります。旧失敗だけを明示的に再評価する場合は当時のデータコミットを指定します。現行条件で既に正常保存された論文は手動指定しても再送しません。

**報告された5件の手動再評価**　Actions → **Secondary research review → Run workflow** で main、固定コミット `bbe8b741b2ccb8193108ef9f5aedc21ebd03fcdd`、maximum=5、regenerate=false を選び、retry_failed に次を入力します。

```text
2612.06709v1,2612.06389v1,2612.07621v1,2612.07205v1,2612.05994v1
```

まず mode=plan で run_ids が5件、run_requests が3件であることを確認します。既に再評価済みならその分だけ減ります。実通信を行うときだけ同じ入力で mode=evaluate を選びます。旧リクエスト ba8ea11438a645529403292ec762672e の診断は応答の先頭要素の rationale を指しています。当時の応答順や文字列は確認できず、失敗扱いになった5件それぞれの言語は判定できません。
