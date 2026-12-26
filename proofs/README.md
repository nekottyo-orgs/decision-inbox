# claim の所有権と再試行

回答済みの判断 1 件について、claim による処理開始、期限切れ後の再取得、renew、report、明示的な retry、complete を [Lean](ClaimLease.lean) で検査する。1 件に同時に有効な token は 1 つまで。有効な claim を上書きできず、期限切れまたは別の token による complete・report・renew は拒否される。renew は token を維持し、期限を短くしない。停止後の再試行には現在の報告が必要で、完了は再試行や再取得の対象外。

## 実装との対応

| モデル | 実装 |
| --- | --- |
| `claim` と `processing` | `Store.claim` が書き込みロックを取得してから、pending または期限切れの行を選び、token と期限を更新 |
| `finishClaim` | commit 前の失敗では元の行に戻る。commit が成功したら更新後の行を保持し、その直後に現在時刻が期限未満のときだけ取得成功を返す。期限ちょうどから新しい token で再取得可能 |
| `active`、`complete`、`report`、`renew` | `Store.active` が状態・token・期限を照合。各書き込みは同じ transaction 内で行い、renew は現在の期限と要求期限の最大値を使用 |
| `retry` | `Store.retry` が現在の回答と停止報告の時刻を照合して pending に戻す。モデルでは回答を固定し、その回答に対する停止報告を claim の世代で表現 |

前提は、SQLite の `BEGIN IMMEDIATE` が書き込みを直列化し、発行された token が再利用されないこと。時刻は境界 `now < leaseUntil` を保つ自然数で表す。blocked と failed は所有権に関して同じ扱いなので一つの状態にまとめる。停止報告は 1 claim につき最大 1 回で、再試行後の新しい claim とは区別される。

検査対象は所有権に関する状態遷移。選択順序、人による close、時刻の巻き戻り、token ファイル、外部処理の冪等性は、API の規約と実装テストで扱う。

## 検証

リポジトリのルートで実行する。証明の型検査に加え、サンプルの 1 件が claim、期限切れ、再取得、短い renew、停止、再試行、完了まで進むことを `#guard` で検査する。

```sh
lean +leanprover/lean4:v4.36.0 proofs/ClaimLease.lean
lean +leanprover/lean4:v4.36.0 proofs/TaskClaim.lean
lean +leanprover/lean4:v4.36.0 proofs/TaskAssignment.lean
lean +leanprover/lean4:v4.36.0 proofs/DecisionSnapshot.lean
lean +leanprover/lean4:v4.36.0 proofs/SessionRegistry.lean
lean +leanprover/lean4:v4.36.0 proofs/ReleaseSwitch.lean
lean +leanprover/lean4:v4.36.0 proofs/BackupRotation.lean
lean +leanprover/lean4:v4.36.0 proofs/DeliveryAttempt.lean
lean +leanprover/lean4:v4.36.0 proofs/RecordLedger.lean
lean +leanprover/lean4:v4.36.0 proofs/CheckRunner.lean
lean +leanprover/lean4:v4.36.0 proofs/TickSemantics.lean
lean +leanprover/lean4:v4.36.0 proofs/TaskStagnation.lean
lean +leanprover/lean4:v4.36.0 proofs/TuiConfirm.lean
python3 -m unittest discover -s tests -p 'test_*.py'
```

## 配送試行の投稿と受領

[DeliveryAttempt.lean](DeliveryAttempt.lean) は、依頼 thread への人の投稿 (`posts` 表) について、投稿と受領の状態遷移を検査する。投稿は常に対象の依頼が人待ち理由で止まっているかという文脈だけから分類 (`expected` / `unexpected`、想定内 / 想定外) を導いて未受領で生まれ、投稿者は分類を選べない。受領は未受領からのみ起き、分類・宛先・投稿時刻を変えず、受領済みは終端で二度目の受領は拒否される。宛先が不在 (`target = none`) の投稿も未受領のまま残り、後から受領できることを `#guard` で検査する。

| モデル | 実装 |
| --- | --- |
| `classify` | `Store.create_post` が投稿時点の task の lane (人待ちの lane か) から分類を導く |
| `post` と `target` | `Store.create_post` が所属記録 (`sessions` 表) の現在の担当 worker を宛先に写し、担当不在なら宛先なしで挿入 |
| `receive` | `Store.receive_post` が `BEGIN IMMEDIATE` 内で未受領の行だけを受領済みに更新し、受領済みなら 409 で拒否 |
| `deleteTask` / `ReferentialIntegrity` | `Store.delete_task` が 1 つの `BEGIN IMMEDIATE` トランザクション内で `tasks` と同じ `task_id` の `posts` / `check_tasks` を同時に削除し、対象 task が無ければ 404 で拒否 |

前提は、SQLite の `BEGIN IMMEDIATE` が書き込みを直列化すること。投稿の本文の検査、宛先の解決、HTTP の入力検査は `tests/test_board.py` で検査する。worker inbox ファイルへの実体化は Cue の外 (Pull 配送側) の接続点で、このモデルの対象外。また `deleteTask` は `tasks`・`posts`・`check_tasks` の参照整合性のみを対象とし、`check_tasks` テーブル未作成の旧 DB に対する存在確認や SQLite の削除件数判定は実装テストで検査する。`deleteTask` により `check_tasks` も削除されるため、削除されたタスクは `check event-keys` の照合対象からも外れる (完了済み check タスクを削除すると次回 tick で再起票されうるため、重複抑制を保つ場合は `done` のまま保持する)。さらに `Store.receive_post` に任意の `task_id` が渡された場合の照合 (不一致は 409、`id` 再利用による stale ack 防止) も `tests/test_board.py` で検査する。

実装テストでは、SQLite の独立した接続から競合して claim したときの勝者、読み取りロックによる commit 待ちでの失効、commit 失敗時の元の行、再取得後の旧 token、古い停止報告、短い renew を照合する。モデルの時刻は commit 直後の照合時点で、応答の転送時間は含まない。関連ファイルの変更では、CI が上記と同じ証明と実装テストを実行する。


## merge 後の確認の記録 (pr_verifications)

`pr_verifications` 表 (PR 1 件につき 1 行、stg / prod の確認状況を JSON で持つ) は、置換するだけの記録で状態遷移を持たない。有限の順序違いで確かめられる「異なる env の記録は順序によらず両方残り、同一入力の再記録は行を変えない」だけを [PrVerification.als](PrVerification.als) の最小の Alloy モデルで検査する。他の観点は列挙語ごとに対象外の理由と検査の場所を示す。

| モデル | 実装 |
| --- | --- |
| `record` | `Store.record_pr_verification` が `BEGIN IMMEDIATE` 内で行を読み、指定 env の JSON だけを置き換える。指定 env の内容に加え title・change・merged_at・url も同一のときだけ書かず `updated_at` も変えない (違えば行の meta も置き換える) (前提は `BEGIN IMMEDIATE` による書き込みの直列化) |
| `DifferentEnvsCommuteAndBothSurvive` | stg と prod の記録をどちらの順で適用しても両方残る。2 つの接続から競合して記録するテストで実装側も検査 |
| `SameInputIsIdempotent` / `OtherEnvKept` | 同一入力の再記録は行を変えず、指定しない env は変わらない |

モデルの `Content` は env の JSON と NULL (記録なし) を、`Meta` は title・change・merged_at・url の組を、区別だけで表し、JSON の中身・検証・既存行の読めない値の置き換え・`change` の束ね・7 日の表示フィルタは対象外 (実装テストで検査する)。検査はリポジトリのルートで `java -jar alloy.jar exec -f -q -o <出力先> proofs/PrVerification.als` を実行し (Alloy 6.2.0)、3 つの `check` に反例が無く、`run BothEnvsWritten` が解を持つこと (`expect` と一致) を確かめる。CI の対象には入れていない。


| 観点 | 扱い |
| --- | --- |
| 状態遷移 | 持たない (上のモデルは置換の性質だけを扱う)。`Store.record_pr_verification` は指定 env を丸ごと置換し、他の env と、指定の無い title・change・merged_at は残す (url は常に置き換える)。env の `state` (pending / done / failed / none) 同士に許す遷移の制限は無く、モデル化する対象が無い |
| 並行処理 | SQLite の `BEGIN IMMEDIATE` が書き込みを直列化することを前提とする (モデルの対象外)。同じ PR の stg と prod を 2 つの接続から競合して記録しても両方残ることを `tests/test_pr_verification.py` で検査する |
| 期限 | 7 日 (`PR_VERIFY_KEEP_SECONDS`) は導出時の表示フィルタで、行も状態も変えない。`tests/test_pr_verification.py` の保持期間のテストで境界を検査する |
| 再試行・冪等性 | 同じ入力の再実行は同一トランザクション内で保存済みの行と比べ、同一なら書かず `updated_at` も変えない。上のモデルと、同じテストファイルの実装テストで検査する |

検査対象外の前提は、SQLite の直列化、時計が単調であること、記録を書く呼び手 (CLI と POST) が正しい PR と env を指すこと。claim の所有権・期限切れ・再取得とは無関係で、`ClaimLease.lean` の対象は変わらない。

## Cue の外の画面からの回答 (revision と取り消し回数の照合)

Cue の外で動く同期が、未回答の判断を質問として写し、その回答を `POST /api/decisions/{id}/answer` で戻すときの順序違いを [DecisionSync.als](DecisionSync.als) で検査する。同期と画面が読んだ内容は使う時点で古いことがあり、送った回答は遅れる・消える・2 回届くことがある。同期は送信の記録を持たず、停止すると読んだ内容だけを失う。

| モデル | 実装 |
| --- | --- |
| `accepts` の `RefuseAnswered` / `MatchRevision` / `MatchUndo` | `Store.answer` が `BEGIN IMMEDIATE` 内で判断を読み、未回答で、送られた `revision` と `undo_count` が今の値と同じときだけ書く |
| `undoAnswer` / `update` / `withdraw` | `Store.undo` は `answer_history` に 1 行足す (`undo_count` はその行数)。`Store.update` は `revision` を 1 増やす。取り消しは `revision` を変えない |
| `found` の `KeyHasUndo`、`raise` / `send` / `close` | 同期する側 (この repo の外) の約束。質問の key に `revision` と `undo_count` の両方を入れ、画面が閉じるのは、読んだバージョンより古い質問か、読んだバージョンで回答済み・取り下げ済みの質問だけ |

| 性質 | 内容 |
| --- | --- |
| `Safety` | 入る回答は質問を出した時点の `revision` と `undo_count` のもの。1 つの質問の回答は多くて 1 回入り、取り消した回答は戻らない。確定した回答は取り消し以外で変わらない。未回答の判断の今のバージョンの質問を、画面が閉じない |
| `Liveness` | Cue の操作・停止・紛失がいつか止み、動ける操作がいつか動くなら、未回答の判断には今のバージョンの質問が人を待っている (人が断った場合を除く)。古い質問は残らない |
| `Without...` / `UndoneAnswerReturns` | 検査を 1 つずつ外すと、それぞれ対応する性質が破れる順序が見つかる |

検査はリポジトリのルートで `java -jar alloy.jar exec -f -q -o <出力先> proofs/DecisionSync.als` を実行し (Alloy 6.2.0、約 2 分)、2 つの `check` に反例が無く、9 つの `run` が解を持つこと (`expect` と一致) を確かめる。CI の対象には入れていない。範囲は判断 1 件で、`Safety` は `revision` と `undo_count` が各 0〜2・12 step、`Liveness` は各 0〜1・10 step まで。claim の後の処理 ([ClaimLease.lean](ClaimLease.lean))、期限、`revision` と `undo_count` を付けない回答は対象外。実装は `tests/test_changes.py` と `tests/test_app.py` の `undo_count` のテストで検査する。

## 送信記録と完了確認

[RecordLedger.lean](RecordLedger.lean) は、キーごとに 1 件を持つ 2 つの書き込みを、件数の上限なしで検査する。送信記録は既存の行を書き換えず消さない (追記専用)、同じ内容の再送は何も足さない、同じキーで内容が違えば拒否して何も変えない、キーは一意のまま。完了確認は指定したキーの内容を置き換え、他のキーは変えず、キーは一意のまま。

| モデル | 実装 |
| --- | --- |
| `record` | `Store.record_send`。キーは `(run_id, at, req, pane)` で `UNIQUE` でも担保し、値は残りの列 |
| `replace` | `Store.record_completion_check`。キーは `(run_id, msg, target)`、値は head・根拠・解除理由。同じ値なら書かず、最初の `recorded_at` を残す |

前提は `BEGIN IMMEDIATE` による書き込みの直列化と、再送で呼び手が同じ `at` を渡すこと。`recorded_at` はモデルの値に含めず、完了確認の置き換えは到着順で決まる (内容が違えば、古い時刻を指定した後着の記録でも上書きする。キーごとに置き換える点は現行の `completion-checks` ファイルと同じで、同じ内容の再送で最初の時刻を残す点は違う)。行の `id` と照会順、入力検査、読み取り専用の照会、`user_version` は `tests/test_records.py` で検査する。

## 担当を更新する条件

[TaskAssignment.lean](TaskAssignment.lean) は、旧 lane・pane・machine と、指定があれば旧 run・request・kind が一致したときだけ担当を更新できることを検査する。一致後に同じ担当を指定すると、モデル上の revision も含めて行はそのままになる。担当が変わる場合も、所属と remaining は保持する。

`Store.reconcile_lane` は `BEGIN IMMEDIATE` で SQLite の書き込みを直列化し、比較条件を `UPDATE` の `WHERE` に入れる。同値の確認も同じ transaction 内で行い、実装では `updated_at` を進めず既存の行を返す。遷移先の `lane` が `doing` でない場合は同じ `UPDATE` で `claimedBy` / `claimedAt` (`claimed_by` / `claimed_at`) を空にし (`nonDoingReconcileClearsClaim`)、`doing` のまま更新する場合は既存の claim 情報を保持して不変条件 `WellFormed` (`lane ≠ "doing" → claimedBy = none ∧ claimedAt = none`) を保つ (`doingReconcilePreservesClaim` / `reconcilePreservesWellFormed`)。実装テストでは 6 項目それぞれの不一致、空文字の比較、同じ行を観測した 2 つの CLI の競合、`doing` から `todo` 等への遷移による claim 解除を検査する。モデルの範囲は Cue 内の 1 行。Herdr の pane 起動・終了と一体の操作にはならない。

完了を照合した caller は remaining・decision_id・updated_at を同時に指定できる。Lean の revision は task の更新時刻に対応し、`decisionSettled` は紐付いた判断が完了済みか取り下げ済みであることを表す。変更前の照合値や未処理の判断で done に移せないことを検査する。実装は task を更新するたびに同じ行の更新時刻を進め、lane を書く `UPDATE` で判断の現在の状態も検査する。PR と pane の状態の確認は caller が行う。task を削除して同じ ID で再登録する操作はモデルの範囲外である。

例外は一括クローズの根拠自身に限る。引き渡し済みの一括クローズ判断 (choice が `bulk_close` で、状態が processing / blocked / completed) は、その判断を根拠に閉じる作業の完了を待つ間 blocked で残るため、`decisionSettled` を要求すると作業が進まない (ADR-295 追補 2026-12-11、agents issue #1410)。呼び手が根拠の判断 ID を渡し、Store が同じ transaction で判断の choice と状態を確認したときだけ、その判断自身に紐付く task は未完了でも done に移せる (`decisionBulkClose` と `bulkMandateCanWriteDone`)。根拠と違う判断や一括クローズでない判断に紐付く task は従来どおり移せない (`nonBulkUnsettledCannotWriteDone`)。判断が対象 task を指すかの照合は呼び手 (窓口) の責務で、モデルの範囲外である。

## 依頼の着手 (claim) と解放

[TaskClaim.lean](TaskClaim.lean) は、依頼の claim について、todo のときだけ doing に移せること、doing の行は同じ worker でも別の worker でも二重 claim できないこと、doing の claim だけを release で todo に戻せること、完了は claim の有無によらず done へ移り claim の欄を必ず空にすることを検査する。done は終端で、claim・release・完了のどれも通らない。claim した worker と時刻は doing の間だけ保持し、release と完了で空になる。

`Store.claim_task` は `BEGIN IMMEDIATE` の中で `UPDATE ... WHERE id=? AND lane='todo'` を 1 文だけ実行し、rowcount が 0 なら現在の lane を読んで競合として 409 を返す。実装テストでは、独立した 2 つの Store から同時に claim して片方だけが成功すること、失敗した claim が行を変えないこと、claim していない行の release が失敗することを検査する。`Store.release_task` は `lane='doing'` の行だけを todo に戻し、`--worker` を渡したときは `claimed_by` と照合する。`Store.reconcile_lane` が `doing` 以外の lane (`todo` / `done` 等) を書くときは同じ `UPDATE` で `claimed_by` / `claimed_at` を空にするので、result を記録して done にする従来フローも claim なしでそのまま通る。

回収は消費側の責務で、エンジンは `lane='doing'` かつ `claimed_at` が指定時刻以前の行を `Store.stale_tasks` / `Store.tasks(..., stale_seconds=...)` / `task stale` / `GET /api/tasks?stale_seconds=` で返すだけにする。時刻の比較は UTC の ISO 8601 文字列で行い、claim の時刻から一定時間を過ぎた事実だけを提供する。回収の判断、worker への連絡、再 claim はこのモデルの範囲外である。

## 判断の一覧と詳細の読み取り

[DecisionSnapshot.lean](DecisionSnapshot.lean) は、最初の読み取りから応答までに他の接続が何回確定しても、一覧 (履歴から先に読む) と詳細 (本文から先に読む) の本文・revision・履歴が最初の読み取り時点と一致することを検査する。revision は更新履歴の件数とする。

`Store.list` と `Store.get` の `BEGIN` から、SQLite が最初の SELECT のスナップショットをトランザクション終了まで保持することを前提とする。モデルは判断 1 件の本文と更新履歴を扱う。JSON の項目、並び順、取り下げ、古い revision への回答拒否と、実際の 2 接続の動作は Python の回帰テストで検査する。

## セッション所属の開閉と一意性

[SessionRegistry.lean](SessionRegistry.lean) は、Claude・Codex の窓口・worker・Cue 専任 worker の所属記録 (`sessions` 表) について、`open`・`close`・`sample` の状態遷移を検査する。開いた状態 (`closed_at IS NULL`) で `(cli, native_session_id)` と `(run_id, role, pane, socket)` がそれぞれ一意であること、重複する `open` が拒否されること、閉じた行が後続の `open`・`close` で書き換わらないこと、`close` が `id`・`run_id`・`role`・`req_id`・`pane`・`socket`・`cli`・`native_session_id`・`opened_at` を保持したまま終了時刻と理由だけを入れること、未登録・既閉鎖の `close` が拒否されることを証明し、`#guard` で一連の開閉を検査する。

| モデル | 実装 |
| --- | --- |
| `openSession` と `WellFormed` | `Store.open_session` が `BEGIN IMMEDIATE` で書き込みを直列化し、重複を検査して挿入。SQLite の部分一意索引 `sessions_open_native (cli, native_session_id) WHERE closed_at IS NULL` と `sessions_open_slot (run_id, role, pane, socket) WHERE closed_at IS NULL` でも一意性を担保 |
| `sampleRow` | `Store.sample_session` が `BEGIN IMMEDIATE` 内で行 ID・終了時刻・現在の UTC 時刻を照合し、計測列だけを単一の `UPDATE` で最大値に更新。別の行と所属・終了情報を保持し、終了後または現在より後の観測を拒否すること、累積値が減らないことを証明し、再試行と欠測は `#guard` でも検査 |
| `closeSession` (`byId` / `byNative` / `bySlot`) | `Store.close_session` が `BEGIN IMMEDIATE` 内で `closed_at IS NULL` の一致行を引き、0 件なら 404、複数件 (`--pane` / `--socket` / `--run-id` で role が重複する場合) なら 409 で拒否し、1 件のときだけ `closed_at` と `close_reason` を更新。`byId` は同じネイティブ ID が再登録された後も、照合済みの行だけを対象にすることを `#guard` で検査 |
| `Closure` (`closedAt`, `reason`) | 開いた行は `closed_at IS NULL` かつ `close_reason = ''`、`close` 時にのみ `closed_at` (ISO 8601) と `close_reason` (`normal` / `replaced` / `crashed` / `closed`) を同時設定 |

前提は、SQLite の `BEGIN IMMEDIATE` が書き込みを直列化すること、部分一意索引 `WHERE closed_at IS NULL` が開いた行にだけ効くこと、および `INTEGER PRIMARY KEY` が一意な単調 ID を割り当てること。時刻は自然数で表し、書き込みトランザクションの順序に対して UTC の壁時計が逆転しないと仮定する。transcript の集計と観測時刻の取得は収集側の前提とする。文字列長・サロゲート・ISO 8601 の解析、`session list` の絞り込み (`--run-id` / `--cli` / `--open-only` / `--since` / `--until`)、SQLite の 2 接続競合、および `PRAGMA user_version = 2` を保った旧 release DB 互換は `tests/test_sessions.py` で検査する。


## 公開 release の切り替え

[ReleaseSwitch.lean](ReleaseSwitch.lean) は事前検証の成功後にだけ候補を有効にできること、事前検証の失敗で現行 release が残ること、切り替え後の検査に失敗した場合に復旧が成功すれば旧 release に戻ることを扱う。更新コマンドではファイルロックにより一度に一件だけ更新を進め、`current` の入れ替えに同一ファイルシステム内の atomic rename を使う。モデルは処理段階とリンク先を別々に持つ。同じ rename の境界で旧 release、候補、外部のリンク先を観測でき、割り込み時はその観測から復元の要否を決める。再起動した PID と Web の待ち受けが一致しない観測は成功への遷移に進めない。SHA-256、アーカイブの検証、SQLite の互換性、Web と Herdr の確認は更新コマンドを入口とする Python の回帰テストで扱う。プロセスの強制終了、他の手段による同時書き換え、外部サービスの恒久障害はモデルの対象外。別の参照先を観測したときは処理を停止し、復元を含む後続の書き換えは行わない。

## check runner の due 判定・重複抑制・故障 counter

[CheckRunner.lean](CheckRunner.lean) と [CheckRunner.als](CheckRunner.als) は、`app.py check tick` が扱う due 判定・`(check, kind, dedup_key)` 単位の重複抑制・故障 counter と故障タスクの状態遷移・起票上限 (20 件) を検査する。

- **due 判定**: 履歴なし・時刻巻き戻り (`last_started` または `last_actual_started_at` が `tick_started` より未来) は即 due。通常時は成功系 (`ok_silent` / `fired` / `suppressed` / `mixed`) の後は `last_started`、失敗系 (`failed_exit` / `failed_timeout` / `failed_output`) の後は `last_actual_started_at` を基準とし、`tick_started + grace >= base + interval` (`grace = min(30, interval / 10)`) で判定する。失敗系では `actual_started_at >= tick_started` より実開始時刻同士の間隔も `interval - grace` を下回らないことを証明する
- **outcome 優先順位と aborted**: 優先順位は `failed_timeout > aborted > failed_exit > failed_output > 正常系`。期限切れ時の `failed_timeout` / `aborted` は観測時刻ではなく先に到来した deadline (`timeout_at <= tick_deadline` なら `failed_timeout`、そうでなければ `aborted`) で決定する。`aborted` は非決定的に発生し得る遷移として扱い、`checks` の実行状態カラム (`last_started` / `last_actual_started_at` / `last_outcome` / `fault_count`) を一切変更しないため、`last_outcome` が `aborted` になることは決してない
- **故障 counter と名前空間分離**: 成功系で `fault_count` を 0 に戻す。失敗系は未完了の故障タスク (`kind=fault`, `dedup_key=""`) がある間は `fault_count` を 0 のまま維持して二重起票せず、無いときは `fault_count + 1` が `fault_threshold` 以上で故障タスクを 1 件起票して `fault_count` を 0 に戻す。`kind=event` と `kind=fault` は別名前空間であり、空文字の `dedup_key` でも互いに抑制し合わない。TOML 同期で `command` 変更または無効化が起きたときは `fault_count` を 0 に戻し、`env` / `timeout` のみの変更では保持する
- **起票上限と Liveness**: 1 回の実行で新規起票するタスクは上限 (20 件) 以下で、`suppressed` なイベントは上限枠を消費しない。Liveness として、初期条件 (`fault_threshold >= 1`、`fault_count = 0`、および対象 check の未完了故障タスク (`kind=fault`, `dedup_key=""`) が存在しないこと) と、前処理時間が 60 秒未満に収まる tick が繰り返し発生し途中で別途故障タスクが増えないまま非 `aborted` な失敗が連続するという公平性仮定の下で、`fault_threshold` 回目の失敗で必ず故障タスクが起票されることを証明する (前処理時間の上限自体は公理にしない)。未完了の故障タスクが既に存在する間は上記の重複起票抑止により `fault_count` が 0 のまま保たれて新しい故障タスクは作られず、既存の故障タスクが完了して初期条件に戻った後に改めてカウントが始まる
- **4 段階 tick 予算と絶対期限**: [CheckRunner.lean](CheckRunner.lean) の `TickBudget` / `phaseDeadline` / `cappedMirrorBusy` により、`monoStart ≤ execDeadline ≤ commitStartDeadline ≤ endWorkDeadline ≤ tickDeadline` の単調順を証明する。cleanup の各フェーズ (SIGTERM 猶予 → SIGKILL 回収待ち → drain join) は開始時点の単一時刻サンプルと絶対期限 `commitStartDeadline` の最小値 `min(phaseStart + configured, cleanupDeadline)` で上限するため、定時開始では設定どおりの猶予を保ちつつ、任意の遅延が入っても `commitStartDeadline` を超えず、cleanup が `commitStartDeadline` 内に完了する限り `effectiveCommit` の全量が `endWorkDeadline` まで残ることを証明する。また `sync_checks_mirror` の DB 待ち時間も `endWorkDeadline` までの残り作業時間で上限 (`cappedMirrorBusy`) し、残り時間が無ければ残り予算が 0 になることを証明する。prune については `pruneWorkDeadline` / `prunePhaseDeadline` により、finalize 予約を除いた作業期限と runs / ticks のフェーズ上限 (既定 100% = 全体) が作業期限を超えないことを証明する。mirror 書き込みを実際に開始しない (skip する) 判断は証明ではなく実装 `run_check_tick` による: `mirror_rem <= 0` のとき `sync_checks_mirror` を呼ばずに `aborted` で終了する (`app.py:3264-3266`)

| モデル | 実装 |
| --- | --- |
| `grace` / `isClockAnomaly` / `dueBase` / `isDue` | `check_is_due` が `tick_started` 固定で due 判定・巻き戻り検知を実施 |
| `classifyOutcome` | `run_check_command` が支配的な deadline (`timeout_at <= tick_deadline` か) で `timed_out` / `aborted` を確定し、`commit_check_run` が `failed_timeout > aborted > failed_exit > failed_output > 正常系` で決定 |
| `hasIncomplete` / `processEvents` | `commit_check_run` が `BEGIN IMMEDIATE` 内で `(check_name, kind, dedup_key)` 単位の未完了タスク (`tasks.lane != 'done'`) を照合し、上限 20 件で新規起票・`suppressed`・`events_deferred` を確定 |
| `applyOutcome` | `commit_check_run` が 1 つの `BEGIN IMMEDIATE` 内で `check_runs` / `check_run_events` / `tasks` / `check_tasks` / `checks` を更新 (`aborted` は `check_runs` のみ) |
| `syncFaultCount` | `sync_checks_mirror` が `command` 変更または無効化時に `fault_count = 0` へリセット |
| `TickBudget` / `phaseDeadline` / `cappedMirrorBusy` | `run_check_tick` が 4 段階期限 (`exec_deadline` / `commit_start_deadline` / `end_work_deadline` / `tick_deadline`) を算出し、`_terminate_process_group` と `run_check_command` が絶対期限 `cleanup_deadline` と同一時計 `mono_fn` で各フェーズを上限。mirror 同期は `end_work_deadline` までの残り作業時間で `busy_timeout_ms` を上限し、残量 0 以下なら書き込みを開始せず終了処理へ進む |
| `shouldSendWake` / `wakeDelivered` | `_deliver_wake_run_inbox` は発行成功または旧受信側の未対応時だけ、同じ期限の残り時間で送信する。`run_wake_pass` は送信成功後に `notified_at` を記録。旧受信側の未対応の判定 (rc=2 と stderr 1 行目の照合) はモデル外で、`tests/test_checks.py` が検査する |

前提は、flock により tick が直列化されること、SQLite の `BEGIN IMMEDIATE` が 1 check 実行の確定を原子的に直列化すること、および単調時計が逆行しないこと。モデルの期限検証は各フェーズが計算上の期限を厳密に守る理想時計上の境界を扱い、OS スケジューリングによる待ち復帰オーバーヘッドや `SIGKILL` 後の uninterruptible sleep (D-state)、finalization 中も別 writer が DB ロックを保持し続けるケース (best-effort 終了処理の限界) は対象外。flock の競合・skip 記録、git checkout 検査、TOML 検証、JSONL 64KiB/スキーマ検証、プロセスグループ SIGTERM/SIGKILL・割り込み時 cleanup、run-inbox への wake (20 秒上限・CB・回収)、実プロセス遅延・SQLite ロック競合下の予算境界テスト、30 日 prune、`PRAGMA user_version = 2` 互換は `tests/test_checks.py` で検査する。

## check tick のイベント起票・故障・lane (C5〜C9)

[TickSemantics.lean](TickSemantics.lean) は、`app.py check tick` の C5 (イベント起票)、C6 (重複抑止)、C7 (fault の蓄積と故障起票)、C8 (task key / task id の生成)、C9 (tick が起こす lane 遷移) を、`CheckRunner.lean` / `TaskStagnation.lean` が扱わない範囲を補う形で検査する。C3 の出力検証が C5 の入力前提を与えることも含む。

| モデル | 実装 |
| --- | --- |
| `keyValid` / `Event.keyOk` / `runValid` / `dedupKeys` / `noDupList` | `parse_check_jsonl` (`app.py:2813-2857`) が `CHECK_KEY_RE` (`app.py:2072`) と長さ 1〜200 で key を検証し、同一 stdout 内の `dedup_key` 重複を run 全体の不正にする (`app.py:2853-2855`) |
| `processRun` / `invalid_run_skips_filing_and_accumulates_fault` / `processEvents_premise` | `commit_check_run` が `valid=False` を `failed_output` にし、イベントを 1 件も起票しない (`app.py:3044-3054`)。`processEvents_premise` が `CheckRunner.processEvents` の「検証済みで dedup_key が重複しない」前提を与える |
| `fileEvents` / `Batch` / `event_filed_when_no_open_and_room` / `event_suppressed_when_open` | `commit_check_run` のイベントループが既存 open を `suppressed`、上限 `CHECK_EVENT_CAP=20` 未満を起票、上限後を `events_deferred` にする (`app.py:3072-3116`) |
| `applyFailure` / `runFailureStreak` / `fault_detection_at_threshold` | `commit_check_run` の失敗系処理 (`app.py:3117-3153`)。open fault がある間はカウンタを進めず、閾値到達で `kind=fault`, `dedup_key=''` の task を todo で起票する |
| `mkEventTask` / `mkFaultTask` / `mkStagnationTask` / `openCount` / `OpenUnique` | `check_tasks` の `(check_name, kind, dedup_key)` と `tasks.lane != 'done'` の照合 (`app.py:3076-3084`, `app.py:3119-3126`, `app.py:2654-2661`)。task id は `nextId` から生成し、一意性は UUID に依存する前提とする |
| `applyStagnation` / `updateStagnationRequest` / `updateTaskById` | `detect_task_stagnation` の起票と、`request` が変わったときだけの `request` / `updated_at` 更新 (`app.py:2654-2706`)。どちらも lane を変えない |
| `TickOp` / `runTick` / `TickSafety` / `runTick_preserves_safety` / `tickSequenceUnique_holds` | `run_check_tick` が複数 check を逐次処理し、flock と `BEGIN IMMEDIATE` で直列化する (`app.py:3530-3774`, `app.py:3056-3057`)。1 tick 内と tick 列の合成で open の一意性・新規 todo・既存 lane の保持を証明する |

前提:

- tick は `run_check_tick` の固定 lockfile による flock で直列化される。
- 1 check 実行の確定は SQLite の `BEGIN IMMEDIATE` で原子的に行われる。
- task id は `uuid.uuid4().hex` で生成され、モデルでは新規 id が既存 id と衝突しないことを仮定する。
- 時刻は単調な自然数で表し、タイムゾーン付き ISO 8601 の比較はモデル外とする。
- tick の間に外部 writer が同じ `(check, kind, dedup_key)` の open task を追加しない。追加されると `tickSequenceUnique_holds` の前提が崩れる。
- 活性の公平性: 対象 check が due であり続け同じ key を出力し続けること、成功系や設定変更が失敗の連続を中断しないこと、対象の open task を外部が完了させないこと。tick 間の活性では、これに加えて対象 key に到達した時点で起票上限に空きがある tick が列に存在することを前提にする。

既存モデルとの関係:

- `CheckRunner.lean` は due 判定、outcome 優先順位、fault counter、20 件上限、`hasIncomplete` / `processEvents` を扱う。本ファイルは `processEvents` の入力前提を C3 側で保証し、tick 全体の合成と C8 / C9 を補う。既存モデルを置き換えない。
- `TaskStagnation.lean` は滞留検出の `decide` (閾値、再通知間隔、候補選択) を扱う。本ファイルは滞留通知の task key と lane だけを扱う。
- `CheckRunner.als` は有界モデルで重複抑止・故障カウンタ・名前空間分離を検査する。本ファイルは Alloy を置き換えず、tick レベルの合成と C8 / C9 を Lean で補う。

命題のみ (証明は別途):

- `EventEventuallyFiledAcrossTicks`: 公平な tick 列の下で、open task が無く起票上限に余裕がある event がいずれかの tick で起票されること。tick 列の公平性に加え、列の中に「対象 key に到達した時点で起票上限に空きがある tick」が存在することを前提に置く。`hasRoomTick` が、その tick の開始時点で対象 key より前に現れる key がすべて open で抑止されるため上限を消費しないことを表し、`initial = []`、`cap = 1`、`ticks = [["first", "target"]]` のように先行 key が上限を使う反例を排除する。対象 key が tick の先頭に現れる場合は空の先行列として前提が成り立つ。1 tick 分は `event_filed_when_no_open_and_room` で証明済みで、証明の穴は使わない。
- `TickSequenceUnique` は命題として定義するが、`tickSequenceUnique_holds` で証明する (命題のみの一覧には含めない)。

検査対象外:

- C9 の下流 lane 遷移 (`Store.claim_task` / `Store.reconcile_lane` / `Store.update_task`) は tick の外なので扱わない。
- C10 の滞留判定そのもの、C11 の wake、C12 の prune は扱わない。
- `title` / `body` の NUL・サロゲート・長さ検査は key 検証ほどにはモデル化せず、`tests/test_checks.py` に残す。
- task id の一意性、UUID の衝突、時計の巻き戻り、SQLite の実ロック競合はモデル外。

### 仕様と実装の食い違い

`docs/core-boundary.md` §6 の 8 件を再掲する。本仕様は実装も既存の記述も変更せず、tick 意味論のモデル化で参照した範囲を明示するだけである。件数: 8 件。

| # | 参照 | 内容 | 本仕様との関係 |
| --- | --- | --- | --- |
| 1 | `proofs/README.md:102` | due 判定を `check_is_due` と呼ぶが、実装は `check_due_info` (`app.py:2761`) | 名称のずれ。C5〜C9 のモデルには影響しない |
| 2 | `proofs/README.md:98` | mirror skip を `app.py:3264-3266` とするが、実際は `app.py:3671-3673` | 行番号のずれ。C5〜C9 のモデルには影響しない |
| 3 | `proofs/README.md:98`, `proofs/CheckRunner.lean:525-538` | cleanup を `min(phaseStart + configured, cleanupDeadline)` で上限するとするが、実装は残量に応じて比例縮小する (`app.py:2343-2355`) | モデルと実装の差。本仕様の対象外 |
| 4 | `API.md:160`, `app.py:3268-3271` | wake 回収の記述が実際の `(lane='todo' AND pane='' AND run='')` より狭い (`app.py:3288-3298`) | 挙動の記述不足。C11 のため本仕様の対象外 |
| 5 | `API.md:164`, `app.py:2613-2615` | 未完了通知は常に `request` / `updated_at` を更新すると読めるが、実装は `request` が変わったときだけ更新する (`app.py:2662-2670`) | C10 の lane 更新。本仕様の `updateStagnationRequest` は実装側に合わせる |
| 6 | `API.md:164` | 直近 done の `tasks.updated_at` を done 遷移時刻と同一視するが、done 後の更新でも進む (`app.py:786-805`, `app.py:853-868`) | 再通知の起点。本仕様は lane だけを扱い、再通知間隔は `TaskStagnation.lean` の範囲 |
| 7 | `API.md:160` | check 用テーブルは追加のみとするが、レガシー DB では `Store.__init__` が `tasks` に列を追加する (`app.py:485-498`) | スキーマ移行の記述漏れ。本仕様の対象外 |
| 8 | `app.py:3530` | `run_check_tick` の処理順コメントに (6.5) 滞留検出が無いが、実装は (6) と (7) の間で実行する (`app.py:3753-3774`) | コメント更新漏れ。本仕様の tick 合成は (6.5) を含む順序を前提にしない |



## 控えの保管数

[BackupRotation.lean](BackupRotation.lean) は、控えに成功した回だけ古い控えを消し、今回の控えは必ず残り、全体が指定した数を超えないことを検査する。

| モデル | 実装 |
| --- | --- |
| `kept` / `removed` | `Store.backup_into` と `scripts/update-release.py` の `prune_backups` |
| `after` の失敗側 | 控えの例外で処理を抜け、削除へ進まない |

モデルは 1 回ずつの実行を扱う。`Store.backup_into` は保存先の flock で、更新は `.update-release.lock` で、控えの作成から削除までを直列にする。名前の形式の判定、並び順の作り方、`Store.backup_into` が開いている元 DB を数えずに残す処理、`prune_backups` が知らないファイルの入ったディレクトリを飛ばす処理 (どちらの場合も指定した数より多く残る) はモデルの対象外で、`tests/test_recovery.py` と `tests/test_release_update.py` で検査する。

## 未完了タスクの滞留検出

[TaskStagnation.lean](TaskStagnation.lean) は、`app.py check tick` が持つ滞留検出の行動と、文字数上限下での通知本文予約・`done` 読み戻しの整合性を検査する。候補は `todo` / `doing` / `worker` の未完了タスク全体 (check 由来に限定しない) で、人待ちレーン (`human_decision` / `human_action`)、`done`、および通知そのもの (`kind=stagnation`) は候補にしない。age の基準は `updated_at` を使わず、`todo` / `worker` は `tasks.created_at`、`doing` は `tasks.claimed_at` が非空なら `claimed_at` (空なら `tasks.created_at`) とする。閾値は `todo` が `thresholdSeconds`、`doing` / `worker` が `activeThresholdSeconds` (未指定時は `thresholdSeconds` と同値)。候補のうち自レーンの閾値を厳密に超えたタスクが 1 件以上あるとき、無効設定では何もせず、未完了の通知が無ければ 1 件起票し、既にあれば起票せず同じタスクの `request` を更新する。境界 (`age = threshold`) と回復 (`age <= threshold`) では起票しない。通知本文 (`request`) は `TASK_LIMITS['request'] = 1000` 文字以内に収まるよう末尾 (`stagnated_count=` / `open_tasks=`、および全件を列挙しきれない場合の `stagnated_ids_sha256=`) を先に予約し、残り予算へ完全に収まる `stagnated_task_id=` 行だけを baseline 昇順に最大 20 件出力して行の途中切り詰めを起こさない。通知を `done` にした後は、直近 `done` 通知の `request` を `\n` のみで分割して読み戻し、`stagnated_ids_sha256=` が現在の全滞留集合の正規化 SHA-256 と一致するか、完全な `stagnated_task_id=` 列挙 (または旧形式の `oldest_task_id=` 1 件) に現在の滞留集合が完全に含まれるときだけ、`done` からの経過が `renotifySeconds` (未指定時は `thresholdSeconds` と同値) 未満の間は起票せず (`suppress`)、間隔ちょうどから再起票する。現在の滞留集合に前回未通知のタスク ID が 1 件でもあれば、省略が起きた `done` 通知直後でも再通知間隔内に新規起票する。旧切り詰め本文や破損本文 (`.unreadable`) は fail-closed として抑止せず再起票する。未完了の通知がある間は再通知の間隔より「今ある通知の更新」を優先する。

| モデル | 実装 |
| --- | --- |
| `decide` / `decideFromTasks` / `withinRenotify` / `hasNewStagnatedId` | `detect_task_stagnation` が `task_stagnation.enabled`、`threshold_seconds`、`active_threshold_seconds`、`renotify_seconds`、滞留集合、未完了通知の有無、直近 done 通知の時刻・`request` から `disabled` / `none` / `create` / `update` / `suppressed` を決める |
| `isCandidate` / `laneThreshold` / `effectiveAge` / `isTaskStagnated` | `detect_task_stagnation` が `tasks LEFT JOIN check_tasks` で `t.lane IN ('todo', 'doing', 'worker') AND COALESCE(ct.kind, '') != 'stagnation'` を引き、`doing` かつ `claimed_at != ''` なら `claimed_at`、それ以外は `t.created_at` を基準に baseline 昇順・ID 昇順で走査する |
| `waiting_and_done_lanes_not_candidate` / `stagnation_notice_is_not_candidate` | `human_decision` / `human_action` / `done` および滞留通知自身を候補から外す |
| `effectiveAge_ignores_updated_at` / `doing_with_claim_uses_claimed_at` / `doing_without_claim_uses_created_at` / `todo_or_worker_uses_created_at` | `updated_at` を基準に使わないため、メモやメタデータ更新だけ繰り返すタスクも滞留検知する |
| `open_notice_updates_within_interval` | 未完了の `kind='stagnation'` があれば `tasks.request` と `updated_at` だけを更新し、処理者が書く `remaining` は保持する。新規起票も再 wake もしない |
| `new_id_creates_within_interval` | 現在の滞留集合に前回通知に含まれない ID が 1 件でもあれば、再通知間隔内でも新規起票する |
| `subset_within_interval_suppresses` / `subset_within_interval_no_create` | 滞留集合が前回通知に含まれるときだけ、`now - done_at < renotify_seconds` で抑止する |
| `done_after_interval_creates` / `no_done_history_creates` | 経過 `>= renotify_seconds`、または done 通知が無い / 時刻・`request` が読めないときは起票する |
| `within_lane_threshold_not_stagnated` | 各タスクの age が自レーンの閾値以下なら滞留に含めない |
| `fitListedIds` / `fitListedIds_totalCost_le` / `fitListedIds_length_le` / `reserved_tail_fits` | `_build_stagnation_request` / `build_stagnation_request` が末尾 (`stagnated_ids_sha256=` / `stagnated_count=` / `open_tasks=`) を先に予約し、残り予算へ完全に収まる `stagnated_task_id=` 行だけを最大 20 件出力して 1000 文字上限以下と末尾保持・行途中切り詰め禁止を保つ |
| `StoredNotice` / `encodeNotice` / `hasNewFromStored` / `encodeNotice_same_set_suppresses_within_interval` / `encodeNotice_new_id_creates_within_interval` / `unreadable_done_notice_creates` / `subset_of_listed_no_new` | `_parse_stagnation_notified_request` / `parse_notified_stagnation_request` と `_has_new_stagnated_id` / `has_new_stagnated_id` が、全件列挙または省略時の正規化 SHA-256 (`stagnated_ids_sha256=`) を用いて同一集合の無限再通知ループを防ぎつつ、新規 ID の誤抑止や旧切り詰め本文による誤抑止を fail-closed で防ぐ |

前提は、tick が flock で直列化されることと、SQLite の `BEGIN IMMEDIATE` が候補の読み取りから起票・更新までを原子的に直列化すること。age はタイムゾーン付き ISO 8601 の UTC 比較にする。再通知の起点は直近 `done` 通知の `tasks.updated_at` と `tasks.request` で、列や `PRAGMA user_version = 2` は変えない。done 時刻・`request` が読めない・末尾欠落で切り詰めが疑われるときは起票する側 (通知を落とさず他タスクを誤抑止しない)、未来の時刻は経過が負になるため既存集合のみなら抑止する側に倒す。`sameIdSet` と実装の `stagnated_ids_sha256=` (ドメイン分離 + ソート済み一意 ID のバイト長接頭符号化に対する SHA-256) の対応は SHA-256 の衝突耐性を前提とする。通知本文は静的な項目と ID・時刻・件数・ハッシュだけで、タスクの題名や check 名など外部由来の文章を混ぜず、補間する `task_id` / `created_at` の `\0` / `\r` / `\n` による改行インジェクションを防ぐ (`\n` のみで分割)。既存通知の `updated_at` は、同時に別 writer が進めていても巻き戻さない。最古候補の baseline がパース不能な場合は従来どおり `none` / `invalid_created_at` で全体を停止する (別 issue の範囲)。設定は `checks.toml` の `[task_stagnation]` (`enabled` 既定 `false`、`threshold_seconds` 既定 7200、任意の `active_threshold_seconds` と `renotify_seconds` は未指定時 `threshold_seconds` と同値)。OS の時計巻き戻り、最古候補の破損タイムスタンプ、極端に長い単一 `oldest_task_id` / `oldest_created_at` (> 700 文字) のヘッダ値切り詰め、SHA-256 衝突、done 後に別 writer が同じ行の `updated_at` を進める場合はモデルの対象外 (ヘッダ超過・改行混入・旧切り詰め本文の読み戻しは Python / Rust の回帰テストと `core_difftest` で検査する)。

## TUI の回答の確定

[TuiConfirm.lean](TuiConfirm.lean) は、TUI の Enter で保存する候補が必ず人の選んだものであることを検査する。案件を開いた直後と、表示中の案件が消えて別の案件へ切り替わった直後は保存しない。

| モデル | 実装 |
| --- | --- |
| `opened` | `Desk.draft` が候補を選ばない下書きを作る |
| `held` | `Desk.refresh` が切り替えの時に `hold_until` を設定し、`Desk.save` が `SWITCH_HOLD_SECONDS` の間は断る |
| `confirm` | `Desk.save` |

時刻の扱いと、溜まった入力を捨てる処理 (`discard_input`) はモデルの対象外で、`tests/test_tui.py` で検査する。
