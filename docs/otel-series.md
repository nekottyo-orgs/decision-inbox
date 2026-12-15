# OTLP メトリクス系列の契約

tick が OTLP/HTTP JSON で送出するメトリクスのうち、tick 系列
(`cue.tick.*`) の定義の正は、機械可読な fixture
`tests/fixtures/otel_series_contract.json` とする。本書はその読み方と、
系列を変えるとき・export を移植するときの規律を定める。

背景: #1034。現行の export 実体は Python の `cue_otel.py` にあり、tick の
意味論コア (C12) は Rust の `cue-core` にある。将来 tick ドライバ自体を
Rust 化する際は export 実体も Rust へ移植することになるが、そのときに
系列が silently 変わると Grafana 側の系列が切替点で分断される。この fixture
は、その移植が「現行と等価」であることを機械的に示すための照合ターゲット
として先に固定するものである。

## fixture の適用範囲

fixture が正とするのは tick 系列 2 つだけである。同じペイロードで送られる
残りの系列は fixture の対象外で、それぞれ既存テストが固定している:

| 系列 | 種別・属性 | 固定している場所 |
|---|---|---|
| `cue.check.runs` | sum、`check` / `outcome` | `tests/test_otel.py` のペイロード形状テスト (系列集合と属性のリテラル照合) |
| `cue.check.duration` | histogram (単位 `s`、bounds は tick と共通)、`check` | 同上 |
| `cue.tasks.created` | sum、`kind` / `source` | 同上 |
| gauge 10 系列 (`cue_tasks{check,lane}`、`cue_tasks_claimed{check}`、`cue_tasks_claimed_by{claimed_by}`、`cue_tasks_unprocessed{check}`、`cue_tasks_todo{check}`、`cue_task_oldest_claim_age_seconds{check}`、`cue_task_oldest_unprocessed_age_seconds{check}`、`cue_task_oldest_todo_age_seconds`、`cue_check_tasks_unnotified`、`cue_check_last_run_age_seconds{check}`) | gauge | `tests/test_otel.py` の gauge parity テスト群 |

移植の完了条件は、fixture の契約テスト (`tests/test_otel_contract.py` と
`cue-core` 側テスト) と、上記の既存テストの双方を、fixture・既存テストの
期待値を実装に合わせて書き換えることなく通すこととする。

## 系列の対応

| OTLP 名 | 種別 | 属性 | Prometheus 名 |
|---|---|---|---|
| `cue.tick.runs` | sum (monotonic, delta) | `status` | `cue_tick_runs_total` |
| `cue.tick.duration` | histogram (delta, unit `s`) | `status` | `cue_tick_duration_seconds` (`_bucket` / `_count` / `_sum`) |

- temporality は delta (`aggregationTemporality: 1`)。Prometheus 側は
  OTLP receiver の `otlp-deltatocumulative` が前提で、この前提は変えない。
- histogram の `explicitBounds` は fixture の `duration_bounds_seconds` が正。
  Python の `cue_otel.OTEL_DURATION_BUCKETS` と Rust の
  `cue_core::OTEL_DURATION_BUCKETS` はどちらもこの値と一致しなければならず、
  両側のテストがそれを固定する。fixture 単独では固定にならないため、
  tick 系列の期待値は `tests/test_otel_contract.py` 内にもリテラルで持ち、
  fixture と突き合わせている。
- resource 属性 `service.name` は env `OTEL_SERVICE_NAME` の値 (未設定時は
  `cue`)。Prometheus 側では `job` ラベルになる (本番は `cue-muse`)。
- scope 名は `cue`。

## 送出の契約 (現行仕様の要約)

詳細な仕様と回帰テストは `cue_otel.py` と `tests/test_otel.py` が正で、
ここでは要約だけを置く。

- env `OTEL_EXPORTER_OTLP_ENDPOINT` 未設定時は送信ゼロで、tick の振る舞いは
  従来と同一。
- 送信失敗 (connection refused / timeout / HTTP 500 等) は fail-open で、
  tick を止めない。export の in-flight ガード等の安全弁も現行どおり保つ。

## 系列を変えるとき・移植するとき

- 系列 (名前・属性・バケット・temporality) を意図して変える場合は、fixture・
  `tests/test_otel_contract.py` のリテラルアンカー・本書・Grafana dashboard の
  クエリを同じ変更で更新する。fixture だけを実装に合わせて書き換えてテストを
  通すことはしない (それでは固定にならない)。
- ドライバ Rust 化で export を移植する場合は、上記「fixture の適用範囲」の
  完了条件を満たすこと。fixture 自体は移植で変更しない。
