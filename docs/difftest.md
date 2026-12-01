# 差分テスト基盤 (ゴールデン再生) の仕様

## 0. 目的と位置づけ

新旧実装の判断一致を機械的に測るための基盤を定義する。形式検証 (Lean / Alloy) が仕様レベルの性質を担うのに対し、この基盤は過去の実台帳に記録された判断をゴールデンとして、新しい実装 (将来の新言語コア) に同じ入力を流したときの判断が一致するかを測る。移行時の安全網として使う。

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

1 行 1 レコードの JSON。先頭に header、続いて tick 単位に tick / run / stagnation レコードを時刻順に並べる。

header:

| フィールド | 内容 |
| --- | --- |
| `type` | `"header"` |
| `schema` | ゴールデン形式の版 (この仕様では `1`) |
| `source` | 抽出元 DB の識別情報 (ファイル名、tick の期間、抽出時刻) |
| `checks` | `checks` テーブルのスナップショット: `name`, `skill`, `fault_threshold`, `interval`, `enabled` の列 |
| `stagnation` | 滞留設定 `{enabled, threshold_seconds}`。抽出時に checks.toml を渡された場合のみ記録する。実台帳の抽出では「現在の設定を仮定した」ことが分かるよう `assumed: true` を付ける |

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
| `tasks_created` | この run が作ったタスク (event 起票 + 故障起票) の正規化した内容: `{task_id, kind ("event" / "fault"), dedup_key, title, request, lane, task_kind, done_when, skill, needs_wake}`。`lane` は作成時の値 (check 起票のタスクは常に `"todo"`) とし、抽出時点の `tasks.lane` は読まない |
| `tasks_final` | この run が作ったタスクの、抽出時点での最終状態: `{task_id, lane, updated_at}`。§2.1 の完了近似の材料であり、最終 lane が `"done"` のタスクは `updated_at` を完了近似時刻とする。タスク内容の比較には使わない |
| `fault_task_created` | 故障タスクを作ったかどうか。故障タスクと run の対応付けは `check_tasks.kind='fault'` かつ同一 check かつ `created_at` が run の `finished_at` と一致することによる。一致で引けない場合は tick の区間内で最も近い run に付け、`fidelity` に `fault_link: "approx"` を記録する |

stagnation:

| フィールド | 内容 |
| --- | --- |
| `type` | `"stagnation"` |
| `tick_id` | 起票が起きた tick |
| `created` | その tick で滞留通知を作ったか (bool) |
| `task` | 作った場合の正規化した内容 (tasks_created と同じ形式、`kind` は `"stagnation"`) |

### 1.3 fidelity (入力再現の完全さ)

ケースごとに、再生入力が元の入力とどこまで一致するかを記録する。比較の可否と不一致の分類はこの値で決まる。

- `stdout_maybe_truncated`: `stdout_excerpt` のバイト長が切り詰め上限 (4096) 付近 (4000 バイト以上) の場合に立てる。元の stdout は 4096 バイトで切り詰められる (`_excerpt_4k`) ため、このケースは入力を完全には再現できない。**比較対象から外し、件数を報告する**。
- `stdout_maybe_lossy`: `stdout_excerpt` に置換文字 (U+FFFD) を含む場合に立てる。元の stdout の解釈は厳密な UTF-8 デコードで行われ、不正なバイト列は `failed_output` になるが、抜粋は `errors='replace'` で保存されるため、再生入力からは元のバイト列を復元できない (4000 バイト未満の短い stdout でも起こる)。正当な出力に U+FFFD 自体が含まれる場合も区別できないため、このケースも**比較対象から外し、件数を報告する**。
- `timed_out` は台帳に列がないため `outcome == "failed_timeout"` から推定する。推定であることを `timed_out: "inferred"` として記録する (判断内容の比較には影響しない)。
- `state_approx`: §2 のタスク完了近似に、その run の抑止判断が依存する場合に立てる。

## 2. 再生と比較

### 2.1 事前状態の再構成

再生はスクラッチ DB (一時ファイル) に対して行い、ゴールデンの tick / run を時刻順に適用する。

- `checks` 行は header のスナップショットから作り、`fault_count=0`、`last_started` / `last_actual_started_at` / `last_outcome` は NULL で初期化する。以後の状態は再生自体が進める。
- タスクの完了は台帳に完了時刻の列がないため、ゴールデンの `tasks_final` で最終 lane が `"done"` のタスクについて、`updated_at` を完了時刻の近似 (完了近似時刻) として使う。各 tick の再生を始める前に、完了近似時刻がその tick の開始時刻以前にあるタスクはすべてスクラッチ側でも `lane='done'` にする (前の tick の区間内に完了近似時刻があるタスクも、次の tick の開始時点でまとめて適用する)。同一 tick の区間内にある完了は、その tick の途中では適用しない。
  - 抑止 (suppressed) の有無がこの近似に依存するケース (抑止元タスクの完了近似時刻が、対象 run と同じ tick 区間内にある場合) は `state_approx` とし、不一致の分類を `state_reconstruction_gap` とする。
- 手動タスクなど check 由来でないタスクは抑止の対象にならないため、再構成の対象外とする。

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

- タスクの同一性は raw の `tasks.id` (UUID) では比較しない。`suppressed_by` は dedup_key への対応付けに読み替えて比較する。
- Python アダプタは `app.py` の `commit_check_run` を直接呼び、コミット後の DB 差分から判断結果を組み立てる。
- 外部アダプタ (将来の新言語実装) は `--adapter-cmd` で指定し、ケース JSON を標準入力で受け取り、判断 JSON を標準出力に返す形とする。ケース JSON には run レコードと、事前状態として必要な `checks` 行・open タスク一覧 (dedup_key と kind) を含める。
- 滞留の比較は、header に滞留設定がある場合に限り、tick ごとに `detect_task_stagnation` 相当を「tick 終了時刻」で呼び、起票の有無と作られたタスクの正規化内容を比較する。

### 2.3 比較とレポート

比較項目は run ごとに: `outcome`、`events` (dedup_key ごとの fired / suppressed と抑止先)、`events_deferred`、`tasks_created` (正規化内容)、`fault_task_created`。tick ごとに: 滞留の起票有無と、起票されたタスクの正規化内容 (条件付き)。

レポートは JSON で出力し、次を含む。

- サマリ: 全ケース数、比較したケース数、一致数、不一致数 (分類別)、比較対象外のケース数 (理由別)。
- 不一致の明細: tick / run の識別、フィールド、ゴールデン側の値、再生側の値、分類。

不一致の分類:

| 分類 | 意味 |
| --- | --- |
| `input_truncated` | §1.3 の切り詰め疑い / 置換疑いで入力を再現できない (原則は比較対象外だが、比較した場合の不一致に付ける) |
| `state_reconstruction_gap` | 事前状態の再構成 (完了近似・初期状態) の曖昧さで説明できる不一致 |
| `unclassified` | 上記で説明できない不一致。人が次の 3 つに切り分ける |
| `spec_error` | 仕様 (モデル・文書) の誤り |
| `impl_error` | 実装の誤り (新旧どちらか) |
| `past_decision_error` | 過去の判断自体が誤りだった (ゴールデン側が正しくない) |

## 3. 基盤自体の検証 (完了条件との対応)

- 抽出と再生が再実行可能な形 (スクリプトまたはテスト) になっていること → `scripts/difftest.py` の `extract` / `replay` サブコマンドと `tests/test_difftest.py`。
- 現行 Python 実装同士で全件一致すること:
  - 合成フィクスチャ台帳 (実際の tick を scripted check で駆動して作る台帳) では、**全ケース一致**をテストで要求する。フィクスチャは ok_silent / fired / suppressed / failed_exit / failed_output / fault 閾値到達による故障起票 / 滞留起票を含むこと。
  - 実台帳では、fidelity が完全なケース (切り詰め疑い・置換疑いなし、抑止が完了近似に依存しない) の全件一致を確認し、対象外ケースは件数と理由を報告する。
- 基盤が差分を検出できることの証跡として、ゴールデンの判断を 1 件人為的に書き換えた場合に、レポートがそのケースだけを不一致として挙げることをテストで確認する。

## 4. 運用上の注意

- 実台帳の DB は読み取り専用で開く。抽出・再生のどちらも実台帳を変更しない (再生はスクラッチ DB だけを書く)。
- 実台帳から抽出したゴールデンと、その再生レポートの明細 (タスク本文を含むもの) は repo にコミットしない。PR 等に載せてよいのは件数レベルの集計だけとする。
- ゴールデンの `checks` スナップショットは抽出時点の鏡であり、過去の設定変更は台帳に残らない。設定が変わった期間を含む台帳では、設定依存の判断 (fault_threshold 等) に `state_reconstruction_gap` が出得ることを前提に読む。
