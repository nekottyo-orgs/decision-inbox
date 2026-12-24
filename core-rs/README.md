# cue-core

decision-inbox の tick 意味論コア (C1–C12) のうち、C1 (設定検証の純粋部分
と `checks` 鏡同期の差分計算)、C2 (due 判定)、C3 (check stdout の検証)、
C4–C8 (commit 判断束: outcome 優先順位、イベント起票と 20 件上限、重複抑止、
fault 蓄積、task key / id 規則)、C10 (滞留検出の判断)、C11 (wake / 通知判断)、
および C12 (tick の確定・履歴 prune・読み取り集計、計画項目 X1 の OTel 記録点) を Rust で実装した純粋コア。

## 境界

`cue-core` は判断だけを行う。

- DB を読まない。行データはすべて引数 (`CheckRow`) で受け取る。
- 時計を読まない。tick 開始時刻は `tick_started_ts` として受け取る。
- ファイル I/O・subprocess・UUID 生成をしない。
- 入力はスナップショットであり、コアは状態を持たない。
- I/O を持つのは `cue-core-adapter` バイナリの stdin/stdout だけ。

`app.py`、`proofs/`、DB スキーマには触れない。このディレクトリは独立した
Cargo workspace で、リポジトリ全体の Python 実装とはビルド時に結合しない。

## 構成

| パス | 内容 |
| --- | --- |
| `cue-core/src/config.rs` | C1: `validate_checks_config` / `parse_task_stagnation_config` / `is_strictly_inside_checkout` |
| `cue-core/src/mirror.rs` | C1: `plan_checks_mirror_sync` (`Insert` / `Update` / `Disable`) |
| `cue-core/src/commit.rs` | C4–C8: `commit_check_run` / `classify_outcome` / `process_events` / `excerpt_4k` |
| `cue-core/src/stagnation.rs` | C10: `detect_task_stagnation` / `decide` / `select_oldest_candidate` / `is_exceeded` / `within_renotify` |
| `cue-core/src/wake.rs` | C11: `select_wake_recoveries` / `select_wake_candidates` / `prepare_wake_pass` / `evaluate_wake_pass` / `plan_wake_delivery` / `should_send_wake` / `wake_delivered` / `sanitize_wake_failure_reason` / `format_wake_failure_reasons` |
| `cue-core/src/finalize.rs` | C12 + X1: `plan_finalize_tick` / `otel_duration_bucket_index` / `select_prune_targets` / `aggregate_event_keys` / `aggregate_check_list` / `aggregate_check_status` |
| `cue-core/src/events.rs` | C3: `parse_check_jsonl` |
| `cue-core/src/due.rs` | C2: `check_due_info` / `select_due_checks` / `check_grace_seconds` |
| `cue-core/src/timestamp.rs` | `_parse_iso_ts` 相当。ISO-8601 → epoch 秒 (`f64`) |
| `cue-core-adapter/src/main.rs` | stdin の JSON 1 件 (`op` 形式および `difftest` run ケース) を処理して stdout に JSON 1 件を返す |

## 仕様との対応

#1881 PR2 以降、判断コアの正は Rust 側 (`cue-core` / `cue-core-adapter`) と凍結ゴールデン
(`tests/fixtures/core_difftest_cases.jsonl`)。境界契約・グルー側の入出力仕様は
`docs/core-boundary.md` および `app.py` を参照する (旧版のアンカー行番号は使わない)。

### C1 (設定検証・鏡同期の差分計算)

現行実装: `app.py::parse_task_stagnation_config`、`app.py::load_and_validate_checks_config`
(ファイル I/O と git 検査を除く検証ポリシーおよびパス包含判定)、`app.py::sync_checks_mirror`
(SQLite 書き込みを除く差分計算)。形式モデル: `proofs/CheckRunner.lean::syncFaultCount`
および `proofs/CheckRunner.als::stepConfigSync` (`fault_count` リセット規則)。
その他の TOML 検証・鏡同期の詳細は `docs/core-boundary.md` §5.3 と `app.py` を正とする。

| 対象 | 規則 | 実装 | Rust テスト |
| --- | --- | --- | --- |
| 最上位・未知キー | 最上位は `checks` (配列必須) と任意の `task_stagnation` のみ (`core_engine` は #1881 PR2 で後方互換のため無視 / strip し、応答にも含めない)。それ以外の未知キーは fail-closed で拒否、`checks[i]` も `CHECK_ALLOWED_KEYS` のみ許容 | `validate_checks_config` | `c1_empty_checks_unknown_keys_and_type_boundaries` / `c1_core_engine_is_ignored_and_other_unknown_keys_rejected` |
| 値・範囲・重複 | `name` / `skill` 非空 (Python 空白・NUL・制御文字拒否、印字可能文字と `Zs` 空白は許容)、`name` 重複拒否、`0 < timeout <= 180`、`interval > 0`、`1 <= fault_threshold <= i64::MAX` (厳密整数)、`env` キー (`""` / `=` / NUL 拒否) | `validate_checks_config` | `c1_rejects_bad_check_fields_matching_python_test_cases` / `c1_fault_threshold_int64_bounds_and_types` / `c1_check_name_rejects_control_chars_and_accepts_printable_and_zs` |
| command 表現・包含 | 文字列形と配列形で `command` / `command_identity` を配列 JSON (`", "` 区切り) として区別。`resolved_commands` が無い場合は拒否、`real_path` は `checkout_root` 配下かつルート自身不可・`is_file=true` 必須 | `validate_checks_config` / `is_strictly_inside_checkout` | `c1_command_string_and_array_forms_have_distinct_canonical_command_and_identity` / `c1_rejects_command_outside_checkout_and_checkout_root_itself_and_missing_file` |
| `[task_stagnation]` | 省略時は `{enabled: false, threshold_seconds: 7200}`。未知キー・非真偽値・非整数 (`3.0` / `bool` / `1 << 63`) を拒否 | `parse_task_stagnation_config` | `c1_task_stagnation_validation_and_defaults` |
| 鏡同期差分・冪等性 | 未登録は `Insert(fault_count=0)`、既存は `prev_command != command_identity` または `enabled=false` 時のみ `fault_count=0` (`env`/`timeout`/並び順変更は保持)、TOML 外は `Disable`。同一状態なら操作列が空 | `plan_checks_mirror_sync` | `c1_mirror_sync_disables_removed_and_disabled_checks_and_is_idempotent` / `c1_mirror_sync_preserves_fault_count_on_env_timeout_and_resets_on_command_change` / `c1_mirror_sync_boundary_empty_inputs_all_disabled_and_reordered` / `c1_mirror_sync_handles_re_enable_same_identity_symlink_and_lowered_threshold` |

### C2 (due 判定)

現行実装: `app.py::check_due_info`、`app.py::select_due_checks`、
`app.py::check_grace_seconds`。形式モデル: `proofs/CheckRunner.lean` の
`grace` / `isClockAnomaly` / `dueBase` / `isDue`。

| 規則 | 実装 | Rust テスト |
| --- | --- | --- |
| `last_started` / `last_actual_started_at` / `last_outcome` のいずれかが NULL なら即 due、group 0 | `check_due_info` | `c2_each_null_history_field_is_immediately_due` |
| どちらかの開始時刻が tick 開始より未来なら clock anomaly で即 due、group 1 | `check_due_info` | `c2_future_timestamp_is_clock_anomaly_and_due` |
| 成功系は `last_started`、失敗系 (およびその他) は `last_actual_started_at` を基準 | `check_due_info` + `CHECK_SUCCESS_OUTCOMES` | `c2_success_uses_last_started_and_equal_boundary_is_due` / `c2_failure_uses_last_actual_started_at` |
| `grace = min(30, floor(interval / 10))` (下限 0) | `check_grace_seconds` | `c2_grace_floors_to_whole_seconds` |
| `tick_started_ts >= base_ts + interval - grace` (等号は due) | `check_due_info` | `c2_success_uses_last_started_and_equal_boundary_is_due` |
| 並び順 `(priority_group, last_started, last_actual_started_at, toml_order)`、group は履歴なし 0 / 巻き戻り 1 / 通常 2 | `select_due_checks` | `c2_order_is_no_history_then_clock_anomaly_then_oldest` / `c2_order_uses_oldest_then_toml_order` |
| DB 無効または TOML 無効の check は選択しない | `select_due_checks` | `c2_toml_disabled_and_db_disabled_are_excluded` |
| 不正な保存時刻は例外 (Python) = `Err` (Rust) | `parse_iso_ts` | `c2_invalid_timestamp_is_an_error` / `timestamp::tests::rejects_malformed_values` |

成功系の集合は `["ok_silent", "fired", "suppressed", "mixed"]`、失敗系は
`["failed_exit", "failed_timeout", "failed_output"]` で、`app.py` の定数に
合わせている。それ以外の非 NULL outcome は Python の `else` と同じく
`last_actual_started_at` を基準にする。

### C3 (check stdout)

現行実装: `app.py::parse_check_jsonl`。

| 契約 | 実装 | Rust テスト |
| --- | --- | --- |
| 入力は stdout の生バイト列。64 KiB 超は不正 | `CHECK_STDOUT_LIMIT` | `c3_stdout_byte_limit_is_64_kib` |
| UTF-8 不正は不正 | `InvalidUtf8` | `c3_invalid_utf8_is_rejected` |
| 空行・空白のみの行は無視。空 stdout は 0 件で正常 | line loop | `c3_empty_or_whitespace_only_stdout_is_valid_and_empty` |
| 各行は JSON オブジェクト。非 JSON・非オブジェクトは不正 | `InvalidJson` / `NotAnObject` | `c3_non_json_and_non_object_lines_are_invalid` |
| `title` 必須、1〜200 コードポイント、NUL 拒否、サロゲート拒否 | `valid_title` | `c3_title_length_200_ok_201_invalid` / `c3_title_rejects_empty_and_nul` / `c3_surrogate_escape_is_rejected` |
| `body` 必須、文字列 (サロゲート拒否) | `valid_body` | `c3_missing_or_wrong_typed_fields_are_invalid` / `c3_surrogate_escape_is_rejected` |
| `key` 任意。`^[A-Za-z0-9._/-]{1,200}$`。省略時は空文字列 | `valid_key` | `c3_key_length_200_ok_201_invalid_and_charset` |
| 同一 stdout 内の dedup_key 重複は run 全体が不正 (key 省略行の複数も重複) | `HashSet` | `c3_two_omitted_keys_are_a_duplicate` / `c3_duplicate_key_is_invalid_even_with_different_content` |
| 未知フィールドは無視 | `Value` のオブジェクト参照 | `c3_accepts_well_formed_lines_and_ignores_unknown_fields` / `c3_ignored_out_of_range_number_is_accepted` |
| 1 行でも不正ならイベントを一切返さない (fail-closed) | 全行検証後に `Ok` | `c3_fail_closed_after_a_valid_line` |

補足:

- 文字数は Python の `len()` と同じ Unicode コードポイント数
  (`chars().count()`) で数える。バイト数でも書記素数でもない。
- Python の `json.loads` は lone surrogate を文字列として通すため現行コードが
  明示的に拒否している。Rust の `String` はサロゲートを表現できず、
  `serde_json` は `\udXXX` の unpaired surrogate をパース時に拒否する。
  結果として stdout 全体が不正になり、fail-closed の意味は同じ。
- 1 つの JSON オブジェクト内で同じキーが重複した場合は後勝ち。
  `serde_json::Value` の `Map` も後勝ちなので Python と一致する
  (`c3_duplicate_json_object_key_is_last_wins_like_python`)。
- このコアは stdout 上限も自分で検査する。呼び出し側グルーが事前に同じ上限を
  見ていても二重検査になるだけで、判断結果は変わらない。

## adapter 契約

`cue-core-adapter` は stdin から JSON オブジェクトを 1 件読み、stdout に JSON を 1 件返す。
複数行の入力や配列などの非オブジェクト入力は想定しない (`invalid_request`)。`op` 以外の未知フィールドは無視する。
入力オブジェクトに文字列 `"op"` が含まれる場合は、`schema` / `run` フィールドの有無にかかわらず `op` 形式として優先解釈する。

### 共通

成功時は `"ok": true`、要求自体が不正または未対応なら `"ok": false` と
`error.code` / `error.message` を返す。要求の解釈に失敗した場合と未対応 op は
終了コード 1、stdin が JSON でない場合や読込上限を超えた場合は終了コード 2。

stdin 読込上限は op の入力種別に応じて次の 3 段階の有界上限を設け、無制限なメモリ確保を防ぐ:

- **一般 op (`MAX_STDIN_BYTES = 1 MiB` = 1,048,576 バイト)**:
  `parse_events`, `due_info`, `select_due`, `validate_config`, `wake_plan_delivery`, `wake_format_reasons`, `finalize_tick`, および未知・重複 `op` / `schema`・`run` を持たない非オブジェクト・汎用 JSON 入力。`parse_events` の正当な最大入力は 64 KiB stdout の base64 (~88 KiB)、`due_info` / `wake_plan_delivery` / `finalize_tick` は ~1 KiB、`select_due` は設定済み `checks` 定義のみ (履歴行を含まず `validate_config` より行サイズが小さいため 1 MiB 内に収まる) であり、1 MiB の fail-closed 上限を維持する。
- **`plan_mirror_sync` (`MAX_PLAN_MIRROR_SYNC_STDIN_BYTES = 8 MiB` = 8,388,608 バイト)**:
  `validate_config` の応答 (`checks`) は引数を `command` / `command_identity` / `argv` に 3 重に繰り返し (`real_path` 解決による絶対パス展開や既定値補完も含む)、さらに `plan_mirror_sync` はそれに加えて DB の `existing` 行 (`command` / `prev_command` / `env` 等) も受け取るため、1 MiB 以内の `validate_config` 入力から生成した `checks` をそのまま handoff すると 1 MiB を超えることがある。そのため 3 重化 + `existing` 行分を見込んだ 8 倍 (8 MiB) を上限とする。
- **スナップショット系 op および `difftest` run ケース (`MAX_SNAPSHOT_STDIN_BYTES = 64 MiB` = 67,108,864 バイト)**:
  `check_status_data`, `select_prune_targets`, `check_list_data`, `check_event_keys`, `wake_prepare`, `wake_evaluate_pass`, `detect_stagnation`, および `op` を持たない `difftest` run ケース (`schema` / `run` を持ち `open_tasks` スナップショットを含む)。
  これらは表示件数等で入力を間引くと集計や削除対象・重複抑止の正確性が壊れるため、全スナップショット行をそのまま受け取る (`difftest` run ケースでも生の check stdout 自体は `CHECK_STDOUT_LIMIT = 64 KiB` のまま維持する)。想定ワーストケースの算定根拠は次の通り:
  - **保持 30 日 (`CHECK_RETENTION_DAYS = 30`) × 毎分 tick (`1,440` ticks/日) = 最大約 43,200 ticks**。
  - `check_status_data`: `check_ticks` 43,200 行 (1 行 ~215–230 バイト ≒ **9.3–9.9 MB**) + 30 日分の `check_runs` (例: 毎分 10 check 実行で 432,000 行 × ~72–75 バイト ≒ **31–32.4 MB**) + `checks` 行 (数百件で ~0.1–0.2 MB) で合計約 **41–42.5 MB**。
  - `select_prune_targets`: `ticks` 43,200 行 (~86 バイト/行 ≒ **3.7 MB**) + `runs` 432,000 行 (~85 バイト/行 ≒ **36.7 MB**) で合計約 **40.4 MB**。
  - `check_list_data`: `checks` (~0.5 MB) + 30 日分の `check_runs` (例: 216,000 行 × ~180 バイト ≒ **38.9 MB**) で合計約 **39.4 MB**。
  - `check_event_keys` / `wake_prepare` / `wake_evaluate_pass` / `detect_stagnation`: prune 対象外の `check_tasks` 累積スナップショット (数万〜十数万行 × ~100–450 バイト/行 ≒ **10–45 MB**。`wake_evaluate_pass` は `wake_prepare` 出力 `candidates` + `outcomes` を受ける)。
  - 上記 30 日ワーストケース (~40–42 MB) に対し、prune 遅延による数日分の滞留や check 名・キー長の上振れを見込んだ約 1.5 倍以上の余裕として **64 MiB** を有界上限に設定している (無制限にはしない)。
`parse_events` は `stdout_b64` を `CHECK_STDOUT_LIMIT + 1` (65,537)
バイトで上限付きデコードし、超過時は全量デコードせず `stdout_too_large` を返す。
`due_info` / `select_due` の数値フィールドは有限な JSON 数値リテラルのみを受理し、
`1e400` 等の非有限数や `$serde_json::private::Number` 形式のオブジェクトは
`invalid_request` として拒否する。

### `parse_events`

```json
{"op": "parse_events", "stdout_b64": "<base64>"}
```

`stdout_b64` は check プロセスの stdout 生バイト列の標準 base64。UTF-8 不正を
含み得るため文字列ではなく base64 で受ける。

検証成功 (0 件を含む):

```json
{
  "ok": true,
  "op": "parse_events",
  "valid": true,
  "count": 1,
  "events": [
    {"dedup_key": "k1", "title": "t", "body": "b"}
  ]
}
```

stdout が不正 (この場合も `ok` は true、`valid` が false):

```json
{
  "ok": true,
  "op": "parse_events",
  "valid": false,
  "error": {"code": "duplicate_dedup_key", "message": "..."}
}
```

`error.code` は `stdout_too_large` / `invalid_stdout_utf8` / `invalid_json` /
`not_an_object` / `missing_field` / `invalid_title` / `invalid_body` /
`invalid_key` / `duplicate_dedup_key`。

### `due_info`

```json
{
  "op": "due_info",
  "tick_started_ts": 1700000270.0,
  "row": {
    "interval": 300,
    "last_started": "2023-11-14T22:13:20.000000+00:00",
    "last_actual_started_at": "2023-11-14T22:13:20.000000+00:00",
    "last_outcome": "ok_silent"
  }
}
```

`last_*` は `null` または省略で NULL。時刻は ISO-8601
(`YYYY-MM-DDTHH:MM:SS.ffffff+00:00`、`Z` 可)。`tick_started_ts` は epoch 秒。

```json
{
  "ok": true,
  "op": "due_info",
  "is_due": true,
  "priority_group": 2,
  "clock_anomaly": false,
  "last_started_ts": 1700000000.0,
  "last_actual_started_at_ts": 1700000000.0
}
```

### `select_due`

```json
{
  "op": "select_due",
  "tick_started_ts": 1700001000.0,
  "checks": [
    {
      "name": "a",
      "interval": 60,
      "toml_order": 0,
      "enabled": true,
      "toml_enabled": true,
      "last_started": null,
      "last_actual_started_at": null,
      "last_outcome": null
    }
  ]
}
```

`enabled` (DB 側) と `toml_enabled` (TOML 側) は省略時 `true`。どちらかが
false の行は選択されない。`checks` は省略時空配列。

```json
{
  "ok": true,
  "op": "select_due",
  "count": 1,
  "due": [
    {
      "name": "a",
      "interval": 60,
      "toml_order": 0,
      "priority_group": 0,
      "clock_anomaly": false,
      "last_started": null,
      "last_actual_started_at": null,
      "last_outcome": null,
      "last_started_ts": null,
      "last_actual_started_at_ts": null
    }
  ]
}
```

### `difftest` run ケース (`docs/difftest.md` §2.2 / shadow run 契約)

`op` を持たず `schema` / `run` を持つ JSON オブジェクトは `docs/difftest.md` §2.2 の
run ケース契約として処理する (`scripts/difftest.py --adapter-cmd` から直接起動できる)。
同じ入力スナップショットを `cue-core-adapter` バイナリに与えて判断 JSON だけを返す
形が shadow run の駆動方法になる (グルー側は DB 更新や UUID 採番を行わずに、
凍結ゴールデンとの一致比較や後続の書き込み計画入力として利用できる)。

入力:

```json
{
  "schema": 1,
  "tick": {"started_at": "2023-11-14T22:13:20.000000+00:00"},
  "run": {
    "check_name": "c1",
    "started_at": "2023-11-14T22:13:21.000000+00:00",
    "finished_at": "2023-11-14T22:13:22.000000+00:00",
    "exit_code": 0,
    "aborted": false,
    "stdout_excerpt": "{\"key\":\"k1\",\"title\":\"t\",\"body\":\"b\"}\n",
    "stderr_excerpt": "",
    "clock_anomaly": 0,
    "fidelity": {"timed_out": false}
  },
  "checks": [
    {"name": "c1", "skill": "ev-skill", "fault_threshold": 3, "fault_count": 0}
  ],
  "open_tasks": []
}
```

- `schema` は `1` のみ受理 (`unsupported_schema`)。`run.check_name` が `checks`
  スナップショットに存在しない (`unknown_check`)、重複している、または
  `fault_threshold < 1` / `fault_count < 0` / 不正な `timed_out` / 不正な
  `clock_anomaly` / 必須項目欠落は fail-closed (`invalid_request`) として拒否する。
- `fidelity.timed_out` は `false` / `null` / 省略を `false`、`true` / `"inferred"`
  を `true` と解釈し、それ以外は拒否する。
- 任意の `parsed_events` (`[{"dedup_key", "title", "body"}, ...]`) が渡された場合、`exit_code == 0 && !timed_out && !aborted` に限り C3 検証済みイベントとしてそのまま使用し、`stdout_excerpt` の再パースや 64 KiB 生 stdout 制限の再適用は行わない (重複 `dedup_key` 等の不整合は `invalid_request` で拒否)。

出力 (`docs/difftest.md` §2.2 の正規化判断 JSON):

```json
{
  "outcome": "fired",
  "events": [{"dedup_key": "k1", "outcome": "fired"}],
  "events_deferred": 0,
  "tasks_created": [
    {
      "kind": "event",
      "dedup_key": "k1",
      "title": "t",
      "request": "b",
      "lane": "todo",
      "task_kind": "monitor",
      "done_when": "skill:ev-skill の手順で対応し完了する",
      "skill": "ev-skill",
      "needs_wake": 1
    }
  ],
  "fault_task_created": false
}
```

### `validate_config`

```json
{
  "op": "validate_config",
  "config": {
    "checks": [
      {
        "name": "c1",
        "interval": 300,
        "command": "scripts/ok.sh",
        "timeout": 30,
        "skill": "s1"
      }
    ],
    "task_stagnation": {"enabled": true, "threshold_seconds": 600}
  },
  "command_context": {
    "checkout_root": "/repo",
    "resolved_commands": {
      "scripts/ok.sh": {"real_path": "/repo/scripts/ok.sh", "is_file": true}
    }
  }
}
```

`config` (TOML をパースしたスナップショット) と `command_context` (グルーが
解決した `checkout_root` と `resolved_commands`) を検証する。整数フィールドへの
小数 (`3.0`) や重複キー、非有限数 (`1e400` / `10**400`)、深いネスト (`>= 128` 段)
は fail-closed で拒否する (`invalid_request` または `valid: false`)。`config`
ペイロードの非有限数 (`non_finite_number`) および再帰上限超過
(`recursion_limit_exceeded`) は、設定ミスとして分類できるよう構造化応答
(`"ok": true, "valid": false, "error": {...}`) を返す (`command_context` 欠落・
重複キー等のプロトコル違反は従来どおり `invalid_request`)。`config` は `RawValue`
から直接 `ConfigValue` に変換するため、`{"$serde_json::private::Number": ...}`
形式のオブジェクトも通常の JSON オブジェクトとして扱われ、数値フィールドでは
`valid: false`、`env` キーでは通常文字列キーとして Python と一致して処理される。
検証成功時は `"valid": true` と `checks` / `task_stagnation` を返し、
ポリシー拒否時は `"ok": true, "valid": false, "error": {...}` を返す。

### `plan_mirror_sync`

```json
{
  "op": "plan_mirror_sync",
  "existing": [],
  "checks": []
}
```

`existing` (`checks` テーブルの既存行スナップショット。`enabled` は真偽値または
`0`/`1` 整数) と `checks` (`validate_config` 済みの check 定義列) を受け取り、
`ops` (`"action": "insert" | "update" | "disable"`) を返す。既存行と一致して
変更が不要な場合は `"count": 0, "ops": []` になる。stdin 入力上限は
`validate_config` 応答の `command` / `command_identity` / `argv` 3 重化と
`existing` 行の加算を見込み `MAX_PLAN_MIRROR_SYNC_STDIN_BYTES = 8 MiB`
(8,388,608 バイト) としている。

### `detect_stagnation`

```json
{
  "op": "detect_stagnation",
  "config": {"enabled": true, "threshold_seconds": 7200},
  "now_ts": 1700000000.0,
  "candidates": [
    {
      "task_id": "old-event",
      "kind": "event",
      "lane": "todo",
      "created_at": "2023-11-14T20:13:19.000000+00:00",
      "updated_at": "2023-11-14T20:13:19.000000+00:00"
    }
  ],
  "open_notice": null,
  "last_done_at": null
}
```

必須項目 (`config`, `now_ts`, `candidates`, `open_notice`, `last_done_at` と
その内側フィールド) の欠落・型違い・`threshold_seconds < 1`・非有限または
UTC 日時範囲外 (`-62_135_596_800.0 <= now_ts < 253_402_300_800.0` 外) の `now_ts`・
`candidates` 内の `task_id` 重複・`lane != "todo" && lane != "done" && kind != "stagnation"` 候補の `updated_at` 欠落・`open_notice` と `candidates` の不整合
(`open_notice` の空/NUL `task_id`、`kind="stagnation" && lane!="done"` 行があるのに
`open_notice: null`、`open_notice.task_id` が非 `stagnation` または `done` 行と一致、
任意指定の `open_notice.kind != "stagnation"` / `open_notice.lane == "done"`、
および `open_notice.lane` と `candidates` 内同一 `task_id` 行の `lane` 不一致)
はデフォルトで埋めず fail-closed で拒否する (`invalid_request` または
`invalid_threshold`)。`open_notice.kind` / `open_notice.lane` の明示 `null` は
他 op の optional フィールドと同様に未指定と同等に扱う。`action` は `disabled` / `none` (`reason`:
`no_candidates` / `invalid_created_at` / `within_threshold`) / `updated`
(`task_id` / `oldest_task_id` / `request` / `request_changed` を返し、`remaining` は返さず上書きしない契約) / `suppressed`
(`reason`: `renotify_interval`) / `created` (`task` 仕様を返す)。

- 入力の `task_id` はグルーが採番する UUID を前提とする (改行等を含む id の整形はしない。Python と同一の振る舞い)。
- `candidates` は adapter のスナップショット系 stdin 上限 (`MAX_SNAPSHOT_STDIN_BYTES = 64 MiB`) で有界であり、上限を超えた場合は拒否 (終了コード 2) になる可用性境界がある。

### C11 / C12 op 群

- `wake_prepare`: 回収 (`select_wake_recoveries`) と候補選択 (`select_wake_candidates`) を実行する。`delivery_enabled=false` では `selection_skipped: true`, `candidates: null` を返す。各行の `created_at` / `last_wake_attempt_at` / `notified_at` を `parse_iso_ts` で fail-closed 検証し、不正時刻による候補順序乗っ取りを防ぐ。
- `wake_evaluate_pass`: 順序付き候補と配送結果から状態遷移・`failed_task_ids`・`truncated`・`attempted_count` を返す (`evaluate_wake_pass`)。候補の `created_at` / `last_wake_attempt_at` を `parse_iso_ts` で検証し、`outcomes` 完全性契約 (完了・予算打ち切り・CB 停止までの接頭辞と 1 対 1 一致、予算打ち切りスロットは `attempt_at=null` かつ `delivered=false` 必須、break 後の余剰 `outcomes` 拒否) を課す。
- `wake_plan_delivery`: `check=... kind=... task_id=... skill=...` 本文構築と `issue-periodic` の fallback (`[check] --periodic check` / `[info]`) 判断を返す (`plan_wake_delivery`)。`build_wake_body` / `plan_wake_delivery` は全 4 欄の NUL と非印字制御文字 (`!is_python_printable` かつ `Zs` 空白以外: `\n`/`\r`/ESC/bidi 制御等。判定テーブルは **CPython 3.12.3 / Unicode 15.0** 基準) を拒否し、`check_name` 非空白 (`is_non_blank_no_nul`)・`kind ∈ {event, fault, stagnation}`・`task_id` 非空を検証する (`skill` は `kind` に依らず空文字を許容し、U+00A0 等の `Zs` 空白は許容し NUL・制御文字のみ拒否)。C1 設定検証 (`validate_checks_config`) も同じく `check_name` と `skill` の制御文字を拒否し `Zs` 空白を許容するため、設定検証が受理するすべての check 名・skill をそのまま配送できる。根拠: `run-inbox` へ渡す単一行メタデータ本文での改行・制御文字インジェクションを C1 入口と配送境界の両方で遮断しつつ正当な check 名・skill を配送可能にするため。
- `wake_format_reasons`: 失敗理由のサニタイズと ` reasons=[...]` 整形を返す (`sanitize_wake_failure_reason` / `format_wake_failure_reasons`)。
- `finalize_tick`: `tick_update`, `result_body`, `exit_code`, `end_wake_truncated`, および X1 (`otel.status`, `otel.duration_sec`, `otel.duration_buckets`) を返す (`plan_finalize_tick`)。`tick_update` は当該 `run_check_tick` 開始時に `status = 'running'` で作成した自 tick 行 (`WHERE id = tick_id`) の確定更新を表す (lock 不取得の skipped tick は `plan_finalize_tick` を通さず、`check_ticks` 記録と OTel `cue.tick.runs` / `cue.tick.duration` (`status="skipped"`) の記録点はグルー `app.py` 側に残る)。`(proposed_status, proposed_exit_code)` の整合 (`ok`/`aborted` は `0`、`config_error`/`failed` は `1`) を検証し、`db_error` がある場合は DB 更新を適用禁止とするため `tick_update` を `null` (`None`) で返す (一方 `result_body` / `exit_code` / `otel` はフォールバック後の値を維持する)。
- `select_prune_targets`: cutoff と batch 上限から 1 バッチ分の削除対象 `run_ids` / `tick_ids` を返す (`select_prune_targets`)。`runs` 各行に `tick_id` を必須とし、2 段階契約 (`has_runs` は期限切れ runs の削除後に採取する) を前提に、当該 batch の `run_ids` に含まれない残存 run (非期限切れ、または `batch_size` 超過で残る期限切れ run) の親 tick に `has_runs: false` が渡された場合は矛盾として拒否する。
- `check_event_keys`: `check_tasks` テーブル欠落を `check_tasks: null` で区別し、`table_present: false`, `keys: []` を返す (キー省略は `invalid_request`)。テーブル存在時は確定済みキーを初出順で返す (`aggregate_event_keys`)。
- `check_list_data`: `checks` / `check_runs` から一覧を返す (`include_diagnostics=false` では `fault_count` を出力しない)。`checks: null` で `checks` テーブル欠落 (`table_present: false`, `checks: []`)、`check_runs: null` で `check_runs` テーブル欠落 (`last_run: null`) を表す (キー省略は `invalid_request`)。`checks` の `name` 非空白・NUL 拒否、`interval > 0`、`timeout > 0`、`toml_order >= 0` を検証し、`checks: null` の場合も `check_runs` が非 `null` なら重複 `id` と `started_at` / `finished_at` を検証する。
- `check_status_data`: `check_ticks` / `unnotified_tasks` / `check_runs` / `checks` から状態集計を返す。
  - **テーブル欠落の表現 (`_table_exists` ガード対応)**: `check_status_data` は `check_tasks` 配列を入力に持たず、グルーが `SELECT COUNT(*) FROM check_tasks WHERE needs_wake=1` を評価した結果を必須キー **`unnotified_tasks`** (`u64 | null`) として受け取る。`check_tasks` テーブルが DB に存在しない場合 (`app.py::_table_exists(connection, 'check_tasks') == False`) は **`"unnotified_tasks": null`** を渡し、コアは `app.py::check_status_data` と一致させて応答の `unnotified_tasks` を **`0`** として返す。同様に `check_ticks: null` / `check_runs: null` / `checks: null` がそれぞれのテーブル欠落を表し、空配列 (`[]`) と区別した上で Python 側の `empty` 既定値 (`last_ok_tick_at: null`, `recent_ticks: []`, `running_leftover_count: 0`, `running_in_progress_count: 0`, `last_completed_wake_failed: null`, `checks_deferred_24h: {"total": 0, "ticks": 0}`, `events_deferred_24h: 0`, `max_overdue_sec: 0.0`, `max_overdue_check: null`) を返す。なお、これら 4 つの JSON キー自体の省略は誤欠落を防ぐため許容せず、`invalid_request` で fail-closed に拒否する。
  - `check_ticks[].status` は 6 値 (`running` / `skipped` / `ok` / `aborted` / `config_error` / `failed`)、`wake_disabled` は欠落時のみ `0` (明示 `null` 拒否、値 `0`/`1` のみ)、`checks[].name` 非空白・NUL 拒否、`checks[].interval > 0` を fail-closed 検証する。

いずれも必須項目の欠落・null 混同・型違い・位置配列を拒否し、ネストしたスナップショットオブジェクトは `deny_unknown_fields` で未知フィールドを `invalid_request` として拒否する。

### 未対応 op

未知の `op` (`{"op": "commit", ...}` 等、上記サポート済み op 以外の文字列 `op`) は

```json
{
  "ok": false,
  "error": {
    "code": "unsupported_op",
    "message": "unsupported op \"commit\"; supported: parse_events, due_info, select_due, validate_config, plan_mirror_sync, detect_stagnation, wake_prepare, wake_evaluate_pass, wake_plan_delivery, wake_format_reasons, finalize_tick, select_prune_targets, check_event_keys, check_list_data, check_status_data"
  }
}
```

を返し、終了コード 1 になる (commit 判断は `op` ではなく上記の `difftest` run
ケース形式を使用する)。エラー時は `difftest.py` の失敗診断用に stderr にも
`error.code` と `error.message` を出力する。

## 実行

```sh
export PATH="$HOME/.cargo/bin:$PATH"
cargo test --manifest-path core-rs/Cargo.toml --workspace --locked
```

アダプタの手動実行:

```sh
printf '%s' '{"op":"parse_events","stdout_b64":"eyJ0aXRsZSI6InQiLCJib2R5IjoiYiJ9Cg=="}' \
  | cargo run -q --manifest-path core-rs/Cargo.toml -p cue-core-adapter
```

## 検証範囲と前提

- C1 の形式検証との対応は `proofs/CheckRunner.lean::syncFaultCount` と
  `proofs/CheckRunner.als::stepConfigSync` (`fault_count` リセット規則) に限られ、
  TOML の型・値域・パス検査および鏡同期の差分規則全体はモデルがないため
  `docs/core-boundary.md` §5.3 と `app.py` を正としている。
- C1 のうち git checkout 検査 (`main` ブランチ・tracked clean・5 秒上限)、
  `checks.toml` のファイル読込・TOML パース、および `realpath` / `is_file` の
  システムコールはグルー (`app.py`) 側に残し、コアは `ConfigValue` と
  `CommandResolutionContext` の純粋な検証だけを行う。
- `scripts/difftest.py` は台帳 DB の `check_runs` (C4–C8) と `stagnation` (C10)
  を抽出・再生対象とするが、`--adapter-cmd` 指定時は C10 滞留レコードを比較対象外
  (`adapter_stagnation_unsupported`) とする契約 (`docs/difftest.md` §2.2 / `docs/core-boundary.md` PR4 行)
  のため、C10 のゴールデン再生は対象外。C1 (`validate_config` / `plan_mirror_sync`) も
  ゴールデン生成・再生経路を持たない (`docs/difftest.md` §4 のとおり設定変更履歴は台帳に保存されない)。
  同様に C11 (wake) と C12 (finalize / prune / 読み取り集計) も `docs/difftest.md` §0 の
  比較対象外 (`check_ticks` は結果記録のみで予算・deadline と配送の成否/試行履歴が台帳に残らない、
  prune / 読み取り CLI は台帳再生ケースを生成しない) であるため、ゴールデン再生の対象外。
- `cue-core-adapter` の `validate_config` は `config` を `serde_json::value::RawValue`
  として受け取り、RFC 8259 数値文法に基づく専用パーサ (`parse_raw_config_value`) で
  `ConfigValue` へ変換することで、`serde_json` (`arbitrary_precision`) の
  `deserialize_any` による `$serde_json::private::Number` 誤認を解消している。
  これにより `{"$serde_json::private::Number": "10.5"}` 等のオブジェクト
  (Unicode エスケープ鍵を含む) は数値フィールドで `valid: false` として拒否され、
  `env` のキー名 `"$serde_json::private::Number"` や数値 `-0` (`Int(0)` として
  ポリシー判定へ委譲) も Python と一致する。なお `config` 内の非有限数値
  (`1e400` や `f64` 範囲外の巨大整数 `10**400`) および `MAX_CONFIG_JSON_DEPTH`
  (128) 以上のネスト超過は、`validate_config` に限り `"ok": true, "valid": false`
  (`non_finite_number` / `recursion_limit_exceeded`) として返す。
- adapter の `f64` 出力テキスト表現は `[1e-9, 1e-4)` の範囲で Python `json.dumps`
  と異なる (値はビット一致) ため、凍結ゴールデン比較 (`scripts/core_difftest.py` /
  `scripts/difftest.py`) はパース済み JSON 値で行う前提とする。
- C2 / C4–C8 の Lean モデル (`proofs/CheckRunner.lean`) との対応は上表の規則単位。
  Lean 証明そのものはこの crate では再実行しない (CI の `Check the models` が担う)。
- C4–C8 のタスク本文 (`title` / `request` / `done_when`) と `dedup_key` 規則、および
  `exit_code=None` の `"None"` 表記は `proofs/CheckRunner.lean` の対象外のため、
  `docs/core-boundary.md` §5.3 と `app.py::commit_check_run` を正としている。
- コアは UUID 生成・DB 書き込み・時計取得を行わない。`tasks.id` の採番および
  `check_runs` / `check_run_events` / `checks` への永続化はグルー側が担い、
  同一性は `dedup_key` で表す。
- `cue-core-adapter` 経由の `difftest` run ケースでは、`checks` / `open_tasks`
  スナップショットが最新かつ `open_tasks` が `created_at ASC, task_id ASC`
  順で渡される前提で `suppressed_by` を決定する。また `run.stdout_excerpt` が
  入力として渡されるため、`stdout_maybe_truncated` / `stdout_maybe_lossy` の
  ケース除外は `scripts/difftest.py` 側が担う (`docs/difftest.md` §1.3)。
- ISO-8601 パーサは `datetime.isoformat()` が生成する形式
  (`YYYY-MM-DD`、`T`/空白区切り、任意の秒・小数秒、`Z`/`±HH[:MM[:SS[.ffffff]]]`)
  を対象とする。週日付・序数日付など Python の拡張形式は対象外。
- offset 小数秒の契約は本番 CPython 3.12 (gh-152079) に合わせる: offset の
  時・分・秒がすべて 0 のときは小数秒を無視し、それ以外では適用する。
- 保存値が不正な時刻文字列だった場合は Python と同じく判断不能として `Err` を返す。
  NULL とは区別する。
- `parse_check_jsonl` (C3): 未知フィールドの lone surrogate やネスト深度上限 (`CHECK_EVENT_JSON_MAX_DEPTH = 256` 段) を超えるネストは Python・Rust ともパース時に拒否し、stdout 全体が不正になる。
- JSON オブジェクト内のキー重複は後勝ちで Python と一致し、`1e400` のような f64 範囲外の未知数値や `{"$serde_json::private::Number":...}` のような通常のキーも Python・Rust とも同じルールで受理する。
- `{"title":"\ud800","title":"valid","body":"b"}` のように重複キーの上書きされる側に lone surrogate がある場合も、Rust 側 (および凍結ゴールデン契約) でパース時に拒否する。

### C4–C8 (commit 判断束)

現行実装: `app.py::commit_check_run`、`app.py::_excerpt_4k`。形式モデル:
`proofs/CheckRunner.lean` (`Outcome` / `classifyOutcome` / `hasIncomplete` /
`applyOutcome` / `processEvents`)。モデルがない部分 (task の `title` /
`request` / `done_when` 生成および `dedup_key` / `task_id` 規則) は
`docs/core-boundary.md` §5.3 と `app.py` を正とする。

| 対象 | 規則 | 実装 | Rust テスト |
| --- | --- | --- | --- |
| C4 outcome | 優先順位 `failed_timeout` > `aborted` > `failed_exit` (`exit_code != 0` / `None`) > `failed_output` > 正常系 (`mixed` / `fired` / `suppressed` / `ok_silent`) | `classify_outcome` / `commit_check_run` | `c4_outcome_priority_is_timeout_over_aborted_over_exit_over_output` / `c4_commit_priority_timeout_beats_aborted_even_with_bad_stdout_and_nonzero_exit` / `c4_commit_exit_none_without_aborted_is_failed_exit_and_formats_none_in_fault_body` / `c4_commit_bad_stdout_with_exit_zero_is_failed_output_and_increments_fault` |
| C4 aborted | `aborted` は `checks` 状態 (`check_update`) を更新せず (`None`)、task も作らない | `commit_check_run` | `c4_commit_aborted_preserves_check_state_and_ignores_nonzero_exit_and_bad_stdout` |
| C5 イベント起票 | 1 run あたり新規起票は上限 20 件 (`CHECK_EVENT_CAP`)。超過分は `events_deferred` に計上 | `process_events` | `c5_empty_stdout_first_run_is_ok_silent` / `c5_c6_exactly_20_new_events_has_zero_deferred` / `c5_c6_20_cap_and_suppressed_does_not_consume_cap_even_after_cap` |
| C6 重複抑止 | `(check_name, kind='event', dedup_key)` かつ `lane != 'done'` で抑止。`suppressed` は 20 件枠を消費せず、上限到達後の行も `events` に記録 | `find_open_task` / `process_events` | `c5_c6_20_cap_and_suppressed_does_not_consume_cap_even_after_cap` / `c6_all_suppressed_outcome_is_suppressed_and_done_task_re_fires` |
| C7 fault 蓄積 | 成功で `fault_count=0`。失敗時に未完了の `fault` (`dedup_key=""`, `lane != 'done'`) があれば `fault_count=0` で起票なし。無ければ `fault_count + 1` し `fault_threshold` 以上で故障タスクを 1 件起票して `fault_count=0` | `has_open_fault` / `commit_check_run` | `c7_fault_threshold_exact_boundaries_and_lowered_threshold` / `c7_open_fault_blocks_counter_and_duplicate_while_event_empty_key_does_not` |
| C8 key / id・本文 | `event`: `dedup_key` を写し、`request` は NUL 除去・1000 文字上限、`done_when` は `skill:<skill> ...` 1000 文字上限。`fault`: `dedup_key=""`、`skill="check-fault"`、`title` 200 文字、`request` (`exit_code=None` を含む) は Python 空白 `strip` 後 1000 文字。UUID は採番せずグルーへ委譲 (`lane="todo"`, `task_kind="monitor"`, `needs_wake=1`) | `build_event_task_spec` / `build_fault_task_spec` | `c8_event_task_spec_strips_nul_and_truncates_by_code_points` / `c8_fault_task_spec_strips_trailing_whitespace_and_truncates_title_and_body` |
| 抜粋・fail-closed | `raw_stdout` / `raw_stderr` は 4 KiB UTF-8 抜粋 (`excerpt_4k`)。空 `check_name`・`fault_threshold < 1`・`fault_count` オーバーフローは `Err` | `excerpt_4k` / `commit_check_run` | `excerpt_4k_handles_utf8_boundary_and_replacement_overflow` / `commit_check_run_rejects_invalid_inputs_fail_closed` |

### C10 (滞留検出の判断)

現行実装: `app.py::detect_task_stagnation`、`app.py::CHECK_STAGNATION_*` 定数。
形式モデル: `proofs/TaskStagnation.lean` (`decide` / `isExceeded` / `withinRenotify` /
`candidateAges` / `oldestCandidateAge` と定理群)。設定型は C1 の `TaskStagnationConfig`
をそのまま利用する。

- `last_done_at` が `None`・空文字・または ISO-8601 解釈不能のときは、Python 実装の
  「通知を落とさない側 (起票)」に合わせ、`since_done = None` (done 通知なし) として
  扱う (`detect_task_stagnation` → `decide`)。
- 候補走査は SQL (`tasks t LEFT JOIN check_tasks ct ON ct.task_id = t.id`、`t.lane IN ('todo', 'doing', 'worker') AND COALESCE(ct.kind, '') != 'stagnation'`) の
  `ORDER BY CASE WHEN t.lane = 'doing' AND t.claimed_at != '' THEN t.claimed_at ELSE t.created_at END ASC, t.id ASC` と一致させ、基準時刻が解釈不能な候補は読み飛ばして次候補へ進む。
  有効候補が 1 件以上あるのに全て解釈不能なときだけ `action=none` / `reason=invalid_created_at` を返す。
  `open_tasks` 件数は読み飛ばした候補を含めた全有効候補数を数え、`doing` で `claimed_at` が非空かつ不正な場合に `created_at` へフォールバックして誤通知しない。
- 未完了通知 (`open_notice`) がある場合は再通知間隔より更新が優先し、`request_changed`
  フラグを返す (グルーは変化時のみ `request` と `updated_at` を更新し、`remaining` は上書きしない)。

| `proofs/TaskStagnation.lean` 定理 / 例 | Rust テスト (`stagnation::tests`) |
| --- | --- |
| `disabled_no_action` | `c10_lean_disabled_no_action` |
| `no_candidates_no_action` | `c10_lean_no_candidates_no_action` |
| `within_threshold_no_action` | `c10_lean_within_threshold_no_action` |
| `exceeded_without_notice_creates` | `c10_lean_exceeded_without_notice_creates` |
| `exceeded_with_notice_updates` | `c10_lean_exceeded_with_notice_updates` |
| `recovery_no_create` | `c10_lean_recovery_no_create` |
| `repeated_detection_does_not_create_second` | `c10_lean_repeated_detection_does_not_create_second` |
| `done_within_interval_suppresses` | `c10_lean_done_within_interval_suppresses` |
| `done_within_interval_no_create` | `c10_lean_done_within_interval_no_create` |
| `done_after_interval_creates` | `c10_lean_done_after_interval_creates` |
| `open_notice_updates_within_interval` | `c10_lean_open_notice_updates_within_interval` |
| `oldestCandidateAge_example` | `c10_lean_oldest_candidate_age_example` |
| 全経路例 (`TaskStagnation.lean:157`) | `c10_lean_full_pipeline_example` |
| `stagnation_notice_is_not_candidate` | `c10_lean_stagnation_notice_is_not_candidate` |
| `done_task_is_not_candidate` | `c10_done_task_is_not_candidate` |
| `doing_or_worker_active_no_action` / `doing_or_worker_stalled_creates` | `c10_doing_and_worker_use_updated_at_baseline` |
| `stagnation_only_never_fires` | `c10_lean_stagnation_only_never_fires` |
| 境界例 (L180 / L185 / L189 / L194) | `c10_lean_boundary_examples` |

### C11 / C12 (wake・finalize・prune・読み取り)

- C11 現行実装: `app.py::run_wake_pass`、`app.py::_deliver_wake_run_inbox`、`app.py::_sanitize_wake_failure_reason`、`app.py::_format_wake_failure_reasons`。
  形式モデル: `proofs/CheckRunner.lean` の `shouldSendWake` / `wakeDelivered` (`wake_requires_send`, `wake_stops_when_issue_fails_or_time_expires` → `wake::tests::c11_lean_should_send_wake_and_wake_delivered`)。
  回収 (`(lane='todo' AND pane='' AND run='')` を満たさない全タスク・`notified_at` 不変)、候補順 (`COALESCE(last_wake_attempt_at, created_at)` の `parse_iso_ts` 昇順, `fault` 先, `task_id`)、CB、予算打ち切りにはモデルがないため `docs/core-boundary.md` §5.3・§6 #4 および `app.py` を正とする。
  - `evaluate_wake_pass` の outcomes 完全性契約と `stop_on_db_contention`: `evaluate_wake_pass` は候補列の先頭から実際に検査されたスロット (全件完了、予算打ち切り、または CB 停止) と 1 対 1 対応する完全な `outcomes` 接頭辞だけを許し、余剰 `outcomes` や打ち切りスロットでの `attempt_at` / `delivered=true` を拒否する。SQLite `busy`/`locked` 競合 (`stop_on_db_contention`) は純粋コア外であり、配送後の `UPDATE check_tasks` で競合中断した場合は不完全・未コミットの末尾を `evaluate_wake_pass` へ渡さず、グルーが途中結果 (`failed_ids`, `truncated=true`, `attempted`) を直接扱う (既に完了した接頭辞がある場合はその分だけを評価または適用し、競合打ち切り分の戻り値を合成する)。
  - `build_wake_body` / `plan_wake_delivery` の制御文字拒否: `config.rs::is_non_blank_no_nul` は `checks.toml` の `name` / `skill` で NUL のみ拒否するが、wake 配送境界 (`run-inbox` へ渡す単一行メッセージ) では全 4 欄 (`check_name` / `kind` / `task_id` / `skill`) で `!is_python_printable` かつ `Zs` 空白 (U+00A0 等) 以外の改行・制御文字・bidi 文字を fail-closed で拒否する (`skill` は `kind` に依らず空文字を許容)。
- C12 現行実装: `app.py::run_check_tick::_finalize_tick`、`app.py::prune_check_history`、`app.py::check_event_keys`、`app.py::check_list_data`、`app.py::check_status_data`。
  形式モデルなし (`docs/core-boundary.md` §5.3)。X1 要件として `plan_finalize_tick` はフォールバック後の最終 `status` と `max(0.0, elapsed_sec)` を `otel` フィールドで返し、OTLP export 本体はグルーに残す。なお、lock 競合で早期終了する skipped tick (`status = 'skipped'`) は `_finalize_tick` / `plan_finalize_tick` を通らないため、OTel 記録点 (`cue.tick.runs` / `cue.tick.duration`) もグルー側の経路に残る。
  - `select_prune_targets` の 2 段階契約: Python の `prune_check_history` は (1) 期限切れ `check_runs` を全バッチ削除完了後に (2) `NOT EXISTS (SELECT 1 FROM check_runs WHERE tick_id = check_ticks.id)` で `check_ticks` を選択・削除する。`select_prune_targets` では `PruneTickRow.has_runs` を「期限切れ `check_runs` 削除後に採取する」ことを基本契約とし、同一バッチ `run_ids` に含まれない残存 run (非期限切れ、または `batch_size` 超過の未削除期限切れ run) の親 tick に `has_runs: false` が渡された場合は `InconsistentPruneState` で拒否する。同一バッチ `run_ids` に含まれる期限切れ run の親 tick は、グルーが `run_ids` (と `check_run_events`) を削除してから `tick_ids` を削除する前提でのみ `has_runs: false` を許容するため、Python の「runs 全バッチ削除 → ticks 選択」と同等の参照整合性を保つ。
  - `aggregate_check_status` の丸め・カットオフ・時刻検証: `max_overdue_sec` は 2 進中間値 `* 1000.0` の二重丸めを行わず Python `round(x, 3)` と同じ 10 進 ties-to-even で丸め、24 時間カットオフ (`now_ts - 86400`) もマイクロ秒精度へ丸めた epoch 数値で `started_at >= cutoff_ts` を比較する。SQLite 側は 2 日前 (`cutoff_ts - 86400`) の `YYYY-MM-DD` で候補絞り込みのみ行い、Python・Rust とも `_parse_iso_ts` / `parse_iso_ts` による数値比較および不正時刻文字列の fail-closed 拒否で一致する。
