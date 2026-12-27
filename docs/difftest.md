# 差分テスト基盤 (ゴールデン再生) の仕様

## 0. 目的と位置づけ

判断コアの判断一致を機械的に測るための基盤を定義する。形式検証 (Lean / Alloy) が仕様レベルの性質を担うのに対し、この基盤は過去の実台帳に記録された判断および凍結ゴールデン (`tests/fixtures/core_difftest_cases.jsonl`) を期待値の正として、判断コア (Rust 実装: `core-rs`) に同じ入力を流したときの判断が一致するかを測る。

判断の対象範囲は `docs/core-boundary.md` のコア区分に従う。

- 比較対象: `commit_check_run` の判断 (C4 outcome 決定、C5 イベント起票、C6 重複抑止、C7 fault 蓄積と故障起票)。
- 条件付きで比較対象: 滞留検出 (C10) の起票。ゴールデンの header に滞留設定が記録されている場合だけ比較する。
- 比較対象外 (抽出時に情報として記録はするが、再計算しない):
  - due 選択 (C2)。実行されなかった check は台帳に残らないため、選択そのものは再生できない。
  - wake 配送 (C11)。配送の成否・試行回数の履歴が台帳に残らないため、判断の再生に必要な入力が揃わない。
  - tick の status 再計算。予算と deadline のグルーに依存し、`check_ticks` の記録は結果としてのみ扱う。
  - 滞留通知の内容更新 (C10 の `updated`)。更新前の `request` が台帳に残らないため、更新の有無は再生できない。起票の有無だけを比較する。

## 1. ゴールデンの抽出

### 1.1 入力と制約

- 入力は台帳 DB (SQLite) のパス。必ず読み取り専用 (`mode=ro`) で開き、DDL・移行を一切行わない。`app.py` の `Store` は使わない (初期化で DDL が走るため)。
- 抽出は再実行可能でなければならない。同じ DB に対して同じゴールデン (抽出時刻などのメタ情報を除く) が得られること。
- 実台帳から抽出したゴールデンにはタスクのタイトル・本文が含まれるため、**repo にコミットしない**。repo に置いてよいのは、合成フィクスチャ台帳から抽出したゴールデンだけとする。

### 1.2 ゴールデン形式 (JSONL)

1 行 1 レコードの JSON。先頭に header、続いて tick 単位に tick / run / stagnation レコードを台帳の `id` 順 (記録順) に並べる。

header:

| フィールド | 内容 |
| --- | --- |
| `type` | `"header"` |
| `schema` | ゴールデン形式の版 (この仕様では `1`) |
| `source` | 抽出元 DB の識別情報 (ファイル名、tick の期間、抽出時刻) |
| `checks` | `checks` テーブルのスナップショット: `name`, `skill`, `fault_threshold`, `interval`, `enabled` の列。保持 run を `fault_count=0` から `commit_check_run` の意味論 (成功で 0 にリセット、未完了の fault タスクがあれば 0 のまま、なければ失敗で加算し `fault_threshold` 到達時に fault タスクを作成して 0 に戻す、`aborted` は不変) で畳み込んだ推移が、保持 run の `fault_task_created` 記録または抽出時点の `checks.fault_count` と整合しない場合は `fault_history_maybe_truncated: true` を付ける (窓の前に失敗の累積があり得ることを示す) |
| `stagnation` | 滞留設定 `{enabled, threshold_seconds}`。抽出時に checks.toml を渡された場合のみ記録する。実台帳の抽出では「現在の設定を仮定した」ことが分かるよう `assumed: true` を付ける |
| `initial_tasks` | 保持された run (および保持 tick の滞留通知) のいずれも作成していない、抽出時点で台帳に残っているタスク (保持期間より前のタスクに加え、保持期間中に時計巻き戻し等で prune された run が作ったタスクを含む): `{task_id, kind, dedup_key (タスク行から引ける場合), check_name, task_kind, skill, needs_wake, lane (抽出時点の最終状態), created_at, updated_at, after_run_id (任意)}`。`check_name` は再生での抑止照合に、`created_at` は滞留の age 計算に使う。作成元 run が保持されていないタスクのうち、作成元 run の台帳順序 (`run_id`) が保持 run のいずれかより後ろにあると判別できるものには、その先行する基準位置として `after_run_id` を記録する (全保持 run より前のタスクは位置なしとする)。保持期間より前の run / event は prune で消えているため、§2.1 の初期状態の材料にする |

tick:

| フィールド | 内容 |
| --- | --- |
| `type` | `"tick"` |
| `tick_id`, `started_at`, `finished_at`, `status` | `check_ticks` の記録そのまま |
| `checks_deferred`, `unnotified_tasks`, `wake_failed`, `wake_disabled` | 同上 (比較対象外の情報記録) |

run (比較対象の中核):

| フィールド | 内容 |
| --- | --- |
| `type` | `"run"` |
| `tick_id`, `check_name`, `started_at`, `finished_at` | `check_runs` の記録 |
| `exit_code`, `outcome`, `events_deferred`, `clock_anomaly` | 同上 |
| `stdout_excerpt`, `stderr_excerpt` | 同上。再生時の入力として使う (§2 の fidelity に従う) |
| `events` | `check_run_events` の列: `{dedup_key, outcome, task_id, suppressed_by_task_id}`。task_id はゴールデン内の対応付け専用で、内容の比較には使わない |
| `tasks_created` | この run が作ったタスク (event 起票 + 故障起票) の正規化した内容: `{task_id, kind ("event" / "fault"), dedup_key, title, request, lane, task_kind, done_when, skill, needs_wake, created_at}`。`created_at` は滞留の最古タスク同着判定に使う。`lane` は作成時の値 (check 起票のタスクは常に `"todo"`) とし、抽出時点の `tasks.lane` は読まない。ただし `title` / `request` / `task_kind` / `done_when` は作成後に `update_task` で変更され得るため、抽出時点の行の値が作成時の値と一致する保証はない (§1.3 の `content_maybe_updated`)。また `needs_wake` も起票時は常に `1` だが後の `run_wake_pass` で `0` に更新され得て、抽出は抽出時点の `check_tasks.needs_wake` を読む (抽出時点ドリフト) ため、実台帳の `replay` では `tasks_created[].needs_wake` の差分 (`golden=0` / `replay=1`) が `unclassified` として現れる既知の `state_reconstruction_gap` になり得る |
| `tasks_final` | この run が作ったタスクの、抽出時点での最終状態: `{task_id, lane, updated_at}`。§2.1 の完了近似の材料であり、最終 lane が `"done"` のタスクは `updated_at` を完了近似時刻とする。タスク内容の比較には使わない |
| `fault_task_created` | 故障タスクを作ったかどうか。故障タスクと run の対応付けは `check_tasks.kind='fault'` かつ同一 check かつ `created_at` が run の `finished_at` と一致することによる。一致で引けない場合は tick の区間内で最も近い run に付け、`fidelity` に `fault_link: "approx"` を記録する |

stagnation:

| フィールド | 内容 |
| --- | --- |
| `type` | `"stagnation"` |
| `tick_id` | 起票が起きた tick |
| `created` | その tick で滞留通知を作ったか (bool) |
| `task` | 作った場合の正規化した内容 (tasks_created と同じ形式、`kind` は `"stagnation"`) |
| `task_final` | 作った場合、その通知タスクの抽出時点での最終状態: `{lane, updated_at}`。通知が完了した後に条件が続くと元の検出は次の通知を作るため、§2.1 の完了近似の材料にする (tasks_final と同じ規則で適用する) |

### 1.3 fidelity (入力再現の完全さ)

ケースごとに、再生入力が元の入力とどこまで一致するかを記録する。比較の可否と不一致の分類はこの値で決まる。

- `stdout_maybe_truncated`: `stdout_excerpt` のバイト長が切り詰め上限 (4096) 付近 (4000 バイト以上) の場合に立てる。元の stdout は 4096 バイトで切り詰められる (`_excerpt_4k`) ため、このケースは入力を完全には再現できない。**比較対象から外し、件数を報告する**。
- `stdout_maybe_lossy`: `stdout_excerpt` に置換文字 (U+FFFD) を含む場合に立てる。元の stdout の解釈は厳密な UTF-8 デコードで行われ、不正なバイト列は `failed_output` になるが、抜粋は `errors='replace'` で保存されるため、再生入力からは元のバイト列を復元できない (4000 バイト未満の短い stdout でも起こる)。正当な出力に U+FFFD 自体が含まれる場合も区別できないため、このケースも**比較対象から外し、件数を報告する**。
- `timed_out` は台帳に列がないため `outcome == "failed_timeout"` から推定する。推定であることを `timed_out: "inferred"` として記録する (判断内容の比較には影響しない)。
- `content_maybe_updated`: タスク行の `updated_at` が `created_at` と異なる場合に立てる。作成後の更新 (内容変更・lane 変更) があった可能性があり、作成時の `title` / `request` / `task_kind` / `done_when` を台帳から復元できない。このフラグが立つタスクについては、内容の不一致を `state_reconstruction_gap` に分類する (存在・kind・dedup_key の比較は通常どおり行う)。
- `state_approx`: §2 のタスク完了近似に、その run の抑止判断が依存する場合に立てる。

## 2. 再生と比較

### 2.1 事前状態の再構成

再生はスクラッチ DB (一時ファイル) に対して行い、ゴールデンの tick / run を台帳の `id` 順 (記録順) に適用する。

- `checks` 行は header のスナップショットから作り、`fault_count=0`、`last_started` / `last_actual_started_at` / `last_outcome` は NULL で初期化する。以後の状態は再生自体が進める。
- タスクの完了は台帳に完了時刻の列がないため、ゴールデンの `tasks_final` (滞留通知については stagnation レコードの `task_final`) で最終 lane が `"done"` のタスクについて、`updated_at` を完了時刻の近似 (完了近似時刻) として使う。各 tick の再生を始める前に、完了近似時刻がその tick の開始時刻以前にあるタスクはすべてスクラッチ側でも `lane='done'` にする (前の tick の区間内に完了近似時刻があるタスクも、次の tick の開始時点でまとめて適用する)。同一 tick の区間内にある完了は、その tick の途中では適用しない。
  - 抑止 (suppressed) の有無がこの近似に依存するケース (抑止元タスクの完了近似時刻が、対象 run と同じ tick 区間内にある場合) は `state_approx` とし、不一致の分類を `state_reconstruction_gap` とする。
  - 最終 lane が `"doing"` のタスク (claim されたタスク) についても、`updated_at` をその lane への遷移時刻の近似として、tick 開始時点でスクラッチ側でも `lane='doing'` にする。claim の正確な時刻は台帳に残らないため近似であり、滞留の起票有無がこの近似に依存する場合は `state_approx` とし、不一致の分類を `state_reconstruction_gap` とする。
- 保持された run (および保持 tick の滞留通知) のいずれも作成していないタスク (保持期間 `prune_check_history` の 30 日より前のタスクや、prune された run が作ったタスク) は台帳に残るため、header の `initial_tasks` をスクラッチ DB の初期タスクとして投入する。ただし `after_run_id` が記録されたタスクは再生開始時には入れず、`run_id > after_run_id` となる最初の保持 run を再生する直前 (tick の途中であればその tick の該当 run の前) に投入し、完了・着手近似もその tick の開始時刻で適用する。完了近似は `tasks_final` と同じ規則を適用する。`dedup_key` が引けないタスクについては、そのタスクによる抑止に依存し得る run を `state_approx` とし、不一致は `state_reconstruction_gap` に分類する。
- 比較対象外とした run (切り詰め疑い・置換疑い) についても、判断の再計算はしないが、ゴールデンに記録された効果はスクラッチ DB に適用する: `tasks_created` のタスクをゴールデン側 ID との対応付けを保って挿入し、`fault_count` は記録された `outcome` と `fault_task_created` に従って進める。これにより、除外された run が作ったタスクによる後続 run の抑止が再生でも再現される。効果の適用自体が近似になる場合 (fault タスクと run の対応付けが `approx` の場合など) は、依存する後続ケースを `state_approx` とする。
- 手動タスクなど check 由来でないタスクは抑止の対象にならないため、再構成の対象外とする (ただし `initial_tasks` に含まれる check 由来のタスクは上記のとおり初期状態として投入する)。

### 2.2 アダプタ契約

再生ドライバは、ケース (run レコード + 再構成済みの事前状態を持つスクラッチ DB) をアダプタに渡し、判断結果を受け取る。判断結果は次の正規化した形式とする。

```json
{
  "outcome": "fired",
  "events": [{"dedup_key": "k1", "outcome": "fired"}, {"dedup_key": "k2", "outcome": "suppressed", "suppressed_by": "k1"}],
  "events_deferred": 0,
  "tasks_created": [{"kind": "event", "dedup_key": "k1", "title": "...", "request": "...", "lane": "todo", "task_kind": "monitor", "done_when": "...", "skill": "...", "needs_wake": 1}],
  "fault_task_created": false
}
```

- タスクの同一性は raw の `tasks.id` (UUID) では比較しない。`suppressed_by` は dedup_key への対応付けに読み替えて比較する。タスク内容のテキストに埋め込まれたタスク ID (滞留通知の `request` に含まれる `oldest_task_id` 等) も同様に、ゴールデン側と再生側の対応付けで読み替えてから比較する。`stagnated_ids_sha256` は、再生側の滞留 ID をゴールデン側の ID に読み替えた集合のハッシュがゴールデンの値と等しいときだけ一致とみなす。`created_at` が同一のタスクが複数あり、ゴールデン側と再生側で選ばれた `oldest_task_id` が同着により異なる場合 (両タスクのゴールデン記録上の `created_at` が一致する場合) は、埋め込み ID をプレースホルダへ置換して一致とみなす。
- Python アダプタは `app.py` の `commit_check_run` を直接呼び、コミット後の DB 差分から判断結果を組み立てる。
- 外部アダプタ (Rust 実装 `cue-core-adapter` 等) は `--adapter-cmd` で指定し、UTF-8 エンコードのケース JSON を標準入力で受け取り、UTF-8 エンコードの判断 JSON を標準出力に返す形とする。ケース JSON には run の判断入力 (check 設定、時刻、`exit_code`、`aborted` (run の `outcome` が `"aborted"` の場合 `true`)、`stdout_excerpt` / `stderr_excerpt`、`clock_anomaly`、入力側 `fidelity`) と、事前状態として必要な `checks` 行・open タスク一覧 (`dedup_key` と `kind`)・`tick`・`stagnation` 設定を含める。**ケース JSON には期待結果 (`outcome` / `events` / `events_deferred` / `tasks_created` / `tasks_final` / `fault_task_created`) を含めない**。
- `--adapter-cmd` には**信頼できるアダプタだけを指定すること**。外部アダプタは記録済み check 出力と再構成状態を受け取り、呼び出し元と同じ権限 (identity)・環境変数・作業ディレクトリを継承して実行され (文字列指定時はシェル経由)、タイムアウトは強制終了のための上限であって sandbox ではない。
- 滞留の比較は、header に滞留設定がある場合に限り、tick ごとに `detect_task_stagnation` 相当を tick の終了時に呼び、起票の有無と作られたタスクの正規化内容を比較する。呼び出しの時刻引数にはその tick の開始時刻 (`check_ticks.started_at`) を渡す (`app.py` が `tick_started_ts` を渡す実装に合わせる)。ただし外部アダプタ (`--adapter-cmd`) 使用時は Python 実装による肩代わりを避けるため滞留レコードを比較対象外とし、レポートのサマリで `excluded` に理由 `adapter_stagnation_unsupported` 付きで数える。

### 2.3 比較とレポート

比較項目は run ごとに: `outcome`、`events` (dedup_key ごとの fired / suppressed と抑止先)、`events_deferred`、`tasks_created` (正規化内容)、`fault_task_created`。tick ごとに: 滞留の起票有無と、起票されたタスクの正規化内容 (条件付き)。滞留通知の内容比較にも §1.3 の `content_maybe_updated` の規則を適用する (フラグが立つ通知については内容の不一致を `state_reconstruction_gap` に分類する)。

header の `checks` で `fault_history_maybe_truncated` が立っている check については、`fault_count` の状態が既知になり (保持 run の両側成功でリセットされるか、両側一致する fault タスク作成が起きる)、かつ fault タスクの open 状態 (`kind='fault'` かつ `lane != 'done'` の有無) が両側で一致するまでの `fault_task_created` (および対応する `tasks_created[fault:]`) の不一致を `state_reconstruction_gap` に分類する。既知の限界として、前史フラグの解除判定は fault の open 状態が両側で同じ boolean (あり / なし) かどうかまでを見ており、open な fault タスク同士のタスク同一性 (どの run が起票し、いつ完了するか) の対応付けまでは行わない。そのため、ゴールデン側だけに存在する fault と再生側だけに存在する fault が同時に open になっている状態で成功 run 等を通過すると、open 状態の boolean が一致してフラグが解除され、その後片方の fault だけが先に完了した後の失敗 run で生じる fault 作成差分が `unclassified` になり得る。

レポートは JSON で出力し、次を含む。

- サマリ: 全ケース数、比較したケース数、一致数、不一致数 (分類別)、滞留検出の曖昧ケース数 (`detection_ambiguous_cases`)、比較対象外のケース数 (理由別)。
- 不一致の明細: tick / run の識別、フィールド、ゴールデン側の値、再生側の値、分類。
- 警告 (`warnings`): 比較したケース数 (`compared_cases`) が 0 件の場合など、再生結果の解釈に注意が必要な場合に警告メッセージを記録する (CLI は標準エラーにも警告を出力する)。終了コードは不一致の有無のみに依存し、既存フィールドの互換は変えない。

不一致の分類:

| 分類 | 意味 |
| --- | --- |
| `input_truncated` | §1.3 の切り詰め疑い / 置換疑いで入力を再現できない (原則は比較対象外だが、比較した場合の不一致に付ける) |
| `state_reconstruction_gap` | 事前状態の再構成 (完了近似・初期状態・窓前の fault 累積) の曖昧さで説明できる不一致 |
| `detection_ambiguous` | 滞留 `created` の不一致のうち `golden=false` かつ `replay=true` のもの。元 tick で予算不足等により検出自体が skip されたかを台帳から判別できないため、明細に分類付きで残しつつサマリに別掲し、不一致数と終了コードには数えない (`golden=true` / `replay=false` は通常の不一致とする) |
| `unclassified` | 上記で説明できない不一致。人が次の 3 つに切り分ける |
| `spec_error` | 仕様 (モデル・文書) の誤り |
| `impl_error` | 実装の誤り (新旧どちらか) |
| `past_decision_error` | 過去の判断自体が誤りだった (ゴールデン側が正しくない) |

## 3. 基盤自体の検証 (完了条件との対応)

- 抽出と再生が再実行可能な形 (スクリプトまたはテスト) になっていること → `scripts/difftest.py` の `extract` / `replay` サブコマンドと `tests/test_difftest.py`。
- ゴールデンとの照合で全件一致すること (台帳再生ハーネスの自己整合テストでは Python アダプタ経路を使用):
  - 合成フィクスチャ台帳 (実際の tick を scripted check で駆動して作る台帳) では、**全ケース一致**をテストで要求する。フィクスチャは ok_silent / fired / suppressed / failed_exit / failed_output / fault 閾値到達による故障起票 / 滞留起票を含むこと。
  - 実台帳では、fidelity が完全なケース (切り詰め疑い・置換疑いなし、抑止が完了近似に依存しない) の全件一致を確認し、対象外ケースは件数と理由を報告する。
- 基盤が差分を検出できることの証跡として、ゴールデンの判断を 1 件人為的に書き換えた場合に、レポートがそのケースだけを不一致として挙げることをテストで確認する。

## 4. 運用上の注意

- 実台帳の DB は読み取り専用で開く。抽出・再生のどちらも実台帳を変更しない (再生はスクラッチ DB だけを書く)。ライブラリから明示的な `scratch_dir` を指定する場合、`scratch_dir` が存在しない場合は欠けた祖先ディレクトリを 1 段ずつ作成し、新規作成した各ディレクトリ (`scratch_dir` を含む) の mode を 0700 にする (既存ディレクトリの mode は変更しない)。その配下の `scratch.sqlite3` が既に存在する (シンボリックリンクを含む) ときは開かずに拒否する。
  - Linux では、umask が owner read を削る場合でも新規作成したディレクトリの mode 確定に `O_PATH` + `/proc/self/fd` を使い、これらを使えない環境ではエラーになる。
- レポートとゴールデンは台帳と同等の機微なものとして扱う。`replay` の不一致明細には台帳由来のタスクタイトル・本文 (`request`)・完了条件 (`done_when`) 等が含まれ、`--out` 省略時は標準出力にそのまま出力される。`--out` で私的なファイルへ保存した場合も、外部アダプタ失敗時にはアダプタの標準エラー出力がエラーメッセージに含まれて中継され得るため (タイムアウト時を除く)、標準出力・標準エラー・端末ログを含めて機微情報として管理する。
- 出力ファイル (`extract --out` のゴールデン、`replay --out` のレポート) にはタスク本文等の機微な情報が含まれ得るため、出力先ディレクトリ内の `mode 0600` の一時ファイルへ書き込み、正常に閉じられた後にだけ既存パスを置き換えない形で原子的に公開する (失敗時は一時ファイルを削除する)。既存ファイルへの上書きや、入力 DB / 入力ゴールデンと同一ファイル (シンボリックリンク・ハードリンク・`~` 展開を含む) への出力はエラー (終了コード 2) として拒否する。
- 実台帳から抽出したゴールデンと、その再生レポートの明細 (タスク本文を含むもの) は repo にコミットしない。PR 等に載せてよいのは件数レベルの集計だけとする。
- 外部から得たゴールデンについて、`replay` の成功 (終了コード 0) は入力の完全性・網羅性の主張ではない (header のみや有効なレコード境界で途切れたゴールデンでも比較 0 件で終了コード 0 になり得るため、`warnings` と `summary.compared_cases` を確認する)。
- ゴールデンの `checks` スナップショットは抽出時点の鏡であり、過去の設定変更は台帳に残らない。設定が変わった期間を含む台帳では、設定依存の判断 (fault_threshold 等) に `state_reconstruction_gap` が出得ることを前提に読む。

## 5. op 単位の offline difftest ハーネス (C1–C12 全コア対応)

### 5.1 位置づけと目的

§1–§4 の台帳ゴールデン再生 (`scripts/difftest.py`) は `commit_check_run` の run ケース (C4–C9) を扱うが、設定変更履歴や wake 試行履歴、tick 予算・deadline 等は台帳 DB に残らず、外部アダプタ使用時は滞留 (C10) も比較対象外 (`adapter_stagnation_unsupported`) となる。

この不足を埋めるため、`cue-core-adapter` の 15 op (stdin に JSON 1 件 → stdout に JSON 1 件) に対する op 単位ハーネス (`scripts/core_difftest.py` / テスト `tests/test_core_difftest.py`) を併用する。

agents issue #1881 の決定 (2026-12-24) により、判断コアは Rust 側 (`core-rs` の `cue-core` / `cue-core-adapter`) を正とし、op 単位 difftest の期待値は `tests/fixtures/core_difftest_cases.jsonl` に凍結したゴールデンを正とする。#1881 PR2 により `app.py` の Python 判断コア分岐・`[core_engine]` flag および `scripts/core_difftest.py` の `generate` 経路は撤去されたため、**ゴールデンの再生成は不可能であり、凍結 fixture が最終形である**。

切り戻し (ロールバック) が必要な場合は、`[core_engine]` flag による Python エンジンへの切替は存在しないため、**release 自体のロールバック (`cue-release-update` / `scripts/update-release.py` による前 release への復帰)** を実施する。

#### 凍結ゴールデンの由来

| 項目 | 値 |
| --- | --- |
| ファイル | `tests/fixtures/core_difftest_cases.jsonl` |
| 生成元 commit | `844f54a0502f2ce7dfbf6cdf60c38638c94c8360` |
| 生成時コマンド (撤去済み) | `python3 scripts/core_difftest.py generate --out tests/fixtures/core_difftest_cases.jsonl` |
| 乱数シード | `848` (既定 `DEFAULT_SEED`) |
| ケース数 | `1055` (全 15 op、既定 `DEFAULT_RANDOM_COUNTS` + curated ケース) |
| SHA-256 | `3952b45305a02ff60cc2b15708f89d085e28a0085a1b7d74ca04ef72283a3707` |
| 生成時 Python | `Python 3.12.3` |

`tests/fixtures/core_difftest_cases.jsonl` は無変更のまま維持し、`tests/test_core_difftest.py` と `core-rs/cue-core-adapter/tests/difftest_golden.rs` の両方で件数 (`1055`) と SHA-256 を厳密に assert する。#1881 PR2 で `core-rs` の `validate_config` が `[core_engine]` を無視 (strip) して応答から除外するよう変更されたため、`scripts/core_difftest.py run` は意図した仕様差分として以下を明示的に検証・計上する:

- `validate_config` の `valid=true` ケース (32 件): `expected` の `core_engine` を除いたうえで厳密比較し、`actual` に `core_engine` が含まれていれば不一致 (`$.core_engine`) とする。
- `validate_config` の `valid=false` ケース (計 90 件、`core_engine` なし 62 件 + `core_engine` を含む 28 件) のうち、`core_engine` を含む 28 件の内訳は単体 15 件 + 他エラー併存 13 件。`core_engine` 単体が原因だった 15 件 (canonical input SHA-256 で固定) は、応答が `ok=true, valid=true` かつ期待キー集合 (`ok`, `op`, `valid`, `checks`, `task_stagnation`) に一致し `core_engine` 非返却であることを検証したうえで、`excluded_by_reason['legacy_core_engine_stripped']` として計上する (他エラー併存 13 件および `core_engine` なし 62 件は従来どおり `valid=false` として比較される)。

### 5.2 両ハーネスの実行方法

事前に `cue-core-adapter` をビルドする:

```sh
export PATH="$HOME/.cargo/bin:$PATH"
cargo build --release --manifest-path core-rs/Cargo.toml -p cue-core-adapter --locked
```

1. **台帳ゴールデン再生 (`scripts/difftest.py`)**:

```sh
# 抽出前に repo 外の私的ディレクトリ (mode 0700) を作成する
PRIV_DIR="$(mktemp -d)"

# 抽出 (実台帳 DB は必ず mode=ro で開き、出力先は私的ディレクトリ配下に置く)
python3 scripts/difftest.py extract \
  --db ~/.local/share/cue-muse/decisions.sqlite3 \
  --config ~/.local/share/cue-muse/checks.toml \
  --out "$PRIV_DIR/golden.jsonl"

# Rust アダプタで再生 (repo ルートから相対パスまたは shlex.quote 済みの絶対パスを指定)
python3 scripts/difftest.py replay \
  --golden "$PRIV_DIR/golden.jsonl" \
  --adapter-cmd ./core-rs/target/release/cue-core-adapter \
  --out "$PRIV_DIR/replay-report.json"
```

2. **op 単位 difftest (`scripts/core_difftest.py`、run 専用)**:

```sh
# 凍結ゴールデンを使って Rust アダプタを検証する (不一致・エラー・比較 0 件のいずれかがあれば終了コード 1、JSONL 構文不正や引数不正・fixture 欠落は終了コード 2)
PRIV_DIR="${PRIV_DIR:-$(mktemp -d)}"
python3 scripts/core_difftest.py run \
  --cases tests/fixtures/core_difftest_cases.jsonl \
  --adapter-cmd ./core-rs/target/release/cue-core-adapter \
  --out "$PRIV_DIR/core-report.json"
```

`generate` サブコマンドは #1881 PR2 で撤去された (呼び出すと終了コード `2` で拒否される)。CI では `tests/test_core_difftest.py` (`CoreDifftestRustAdapterTests.test_frozen_golden_cases_match_rust_adapter_and_cli_failure_injection`、`cargo` 不在時は fail-closed で失敗) と `core-rs/cue-core-adapter/tests/difftest_golden.rs` (`core_difftest_frozen_golden_matches_adapter`) が、この凍結ゴールデンの件数 (`1055`)・SHA-256 と Rust アダプタの一致を自動検証する。

3. **回帰テスト一式**:

```sh
python3 -m unittest tests/test_difftest.py tests/test_core_difftest.py
cargo test --manifest-path core-rs/Cargo.toml --workspace --locked
```

### 5.3 コア別カバー対応表 (C1–C12)

| コア | 内容 | 担保するハーネス | 対象 op / 経路・補足 |
| --- | --- | --- | --- |
| C1 | 設定検証と `checks` 鏡同期 | op 単位 | `validate_config`, `plan_mirror_sync` (型・範囲・未知キー・command 包含・`fault_count` リセット) |
| C2 | due な check の選択 | op 単位 | `due_info`, `select_due` (grace 境界・clock anomaly・成功/失敗基準時刻・優先順) |
| C3 | 出力イベントの取り込み・検証 | op 単位 (＋台帳再生で一部) | `parse_events` (64 KiB 境界・不正 UTF-8/JSON・重複 `dedup_key`・Unicode コードポイント数) |
| C4 | outcome の決定 | 台帳ゴールデン再生 | `difftest.py` run ケース (`failed_timeout` / `aborted` / `failed_exit` / `failed_output` / 正常系) |
| C5 | イベント起票と 20 件上限 | 台帳ゴールデン再生 | `difftest.py` run ケース (`events_deferred` / `tasks_created`) |
| C6 | 起票の重複抑止 | 台帳ゴールデン再生 ＋ op 単位 | run ケース (`suppressed_by` / open fault 抑止)、op 単位 (`detect_stagnation` の通知更新、`check_event_keys`) |
| C7 | fault 蓄積と故障起票 | 台帳ゴールデン再生 ＋ op 単位 | run ケース (閾値到達・成功リセット)、op 単位 (`plan_mirror_sync` の `fault_count` リセット境界) |
| C8 | task key / task id 規則 | 台帳ゴールデン再生 ＋ op 単位 | run ケース (`dedup_key` / 故障タスク仕様)、op 単位 (`parse_events` の `key` 検証、`detect_stagnation` の通知仕様) |
| C9 | tick が起こす lane 遷移 | op 単位 (＋台帳再生で一部) | op 単位 (`detect_stagnation`) で通知起票時の DB 上の `task.lane` (`'todo'`) と `detect_stagnation` / `wake_prepare` での `lane` 条件分岐を担保。台帳ゴールデン再生 (`difftest.py`) では、外部アダプタ経路で明示された非空の `tasks_created[].lane` との比較のみ行い (欠落・`null`・空文字は `'todo'` に補完)、Python 再生経路 (`_decision_from_db` / `_compare_stagnation`) および抽出は `_normalize_task` に常に `lane='todo'` を渡して `tasks.lane` を読まないため、この経路では DB 上の `lane` 自体は未比較 (下流の Store 遷移も対象外) |
| C10 | 滞留検出 | op 単位 | **台帳再生では `--adapter-cmd` 指定時に `adapter_stagnation_unsupported` として比較対象外**のため、`detect_stagnation` で担保 |
| C11 | wake / 通知の判断 | op 単位 | `wake_prepare`, `wake_evaluate_pass`, `wake_plan_delivery`, `wake_format_reasons` |
| C12 | tick 確定・prune・読み取り・X1 | op 単位 | `finalize_tick` (X1 OTel 記録点含む), `select_prune_targets`, `check_event_keys`, `check_list_data`, `check_status_data` |

### 5.4 fail-closed と比較規約

- 凍結ゴールデンは生成元 commit (`844f54a0502f2ce7dfbf6cdf60c38638c94c8360`) において決定的乱数シードと境界・異常系 curated ケースから合成入力だけを作って生成されたものであり、実台帳 DB には一切アクセスしていない。DB 結合関数 (`select_due`, `plan_mirror_sync`, `detect_stagnation`, `wake_prepare`, `wake_evaluate_pass`, `finalize_tick`, `select_prune_targets`, `check_*`) も一時ディレクトリのスクラッチ DB 等のみを使った。#1881 PR2 で `generate` 経路および `app.py` 内の Python 判断コア分岐は撤去済みであり、凍結ゴールデン (`tests/fixtures/core_difftest_cases.jsonl`) が最終形である。
- `due_info` の curated ケースのうちオフセット後ろの小数秒 (`2023-11-14T22:13:20+00:00.500`) は CPython 3.12.3 の `datetime.fromisoformat` における 2 つの癖の複合 — (a) 秒を省略したオフセット小数 (`+HH:MM.fff`) の受理 (gh-115225 系) と (b) ゼロオフセット時の小数部無視 (gh-152079、`+00:00:00.500` でも起きる) — に合わせた仕様であり、`core-rs` (`parse_iso_ts`) と `app._parse_iso_ts` の両方が Python バージョン非依存の直接パースで同じ契約を実装している。
- `scripts/core_difftest.py run` はパース済み JSON 値で比較し、`bool` と `int`/`float` を厳密に区別する。`parse_events` / `validate_config` の `valid=false` は Python 実装が機械エラーコードを持たないため、`valid=false` と有効な `error.code` / `error.message` の存在を検証する。
- `--cases` JSONL の読み込み段階 (`_read_jsonl`) で不正な JSON (RFC 8259 外の `NaN`/`Infinity` や `1e400` 等の非有限 float を含む) または JSON オブジェクト以外の行を検出した場合は、ケース実行・レポート生成に進む前に標準エラーへメッセージを出して終了コード `2` で失敗する (レポート JSON は出力されず、`error_cases` にも計上されない)。
- JSON オブジェクト行として読み込まれた後の `run` 実行中におけるケース形式不正 (`op` 欠落・未対応 / `input` 不正 / `expected` 欠落または非オブジェクト) およびアダプタ応答エラー (非ゼロ終了・タイムアウト・不正 JSON / `NaN` / `Infinity` / オーバーフロー float を含む) はすべて `error_cases` として失敗計上してレポートを出力し、1 件でも不一致・エラーまたは `compared_cases == 0` があれば終了コード `1` を返す (fail-closed)。`compared_cases == 0` の場合は `warnings` (`no_compared_cases`) と標準エラーに警告を出す。
- `run` が検証するケース形式は外形 (`op` の対応と `input.op == op`、`input` が JSON オブジェクトであること、`expected` が JSON オブジェクトであること) までであり、op ごとの入力スキーマ (必須フィールドの有無等) までは検証しない。したがって、§4 のゴールデンに対する注意と同様に、`run` の成功 (終了コード `0`) はケースファイル自体の完全性・網羅性の主張ではない (入力フィールドを欠く退化したケースでもアダプタ応答と `expected` が一致すれば成功し得る)。そのため凍結 fixture に対しては件数 (`1055`) と SHA-256 をテストで厳密に検証する。
- `--adapter-cmd` の信頼境界は §2.2 および §4 に準ずる: CLI 等から文字列で渡されたコマンドはシェル経由で実行され、呼び出し元と同じ権限・環境変数・作業ディレクトリを継承するため、**信頼できるアダプタだけを指定すること**。アダプタが非ゼロ終了した場合の標準エラー出力はレポート (`mismatches[].error`) に中継されるため、出力ファイル (既定で既存上書きを拒否し、上書きする場合は `--overwrite` を明示する。新規作成する親ディレクトリは mode `0700`、一時ファイルは mode `0600`) と合わせて機微情報として管理する。
