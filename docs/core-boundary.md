# tick 意味論コアの棚卸しと境界定義

## 0. この文書の対象

`app.py` の `check tick` が行う判断処理を、実行・保存の仕組み (グルー) から切り離して整理する。対象は現行の Python 実装で、言語・実装は変更しない。

- 対象ファイル: `app.py` (4,423 行)
- 行番号は `docs/core-boundary-844` 時点の `app.py` を指す。関数名だけではなく、根拠にした行範囲を併記する。
- 「コア」は、check の出力・DB の状態・設定を入力として、起票・更新・通知・状態遷移を決める部分とする。
- 「グルー」は、subprocess の起動・回収、SQLite 接続とトランザクション、HTTP serve、ファイル入出力、flock、時計取得とする。

用語:

| 用語 | 意味 |
| --- | --- |
| check | `checks.toml` の `[[checks]]` 1 件。`checks` テーブルに鏡同期される |
| event | check の stdout に JSONL で出る 1 行。`title` / `body` と任意の `key` を持つ |
| check task | tick が `tasks` と `check_tasks` に作るタスク。`tasks.kind` は `monitor`、`check_tasks.kind` は `event` / `fault` / `stagnation` |
| open task | `tasks.lane != 'done'` のタスク。重複抑止はこの範囲を見る |
| wake | `needs_wake=1` の check task を `run-inbox` へ通知する処理 |
| tick | `run_check_tick` 1 回の実行。flock で直列化される |

## 1. tick の全体像

### 1.1 処理順

`run_check_tick` は `app.py:3516-3818`。docstring (`app.py:3530`) は設計書の (1)〜(9) を挙げるが、実装には (6.5) の滞留検出が入る。実際の順序は次のとおり。

| 段階 | アンカー | 内容 | 区分 |
| --- | --- | --- | --- |
| 前提 | `app.py:3531-3554` | DB パス解決、tick 開始時刻・壁時計関数の決定 | グルー |
| (1) | `app.py:3556-3575` | 固定 lockfile の flock、`ensure_check_schema` による WAL 切替・テーブル作成 | グルー |
| skip | `app.py:3560-3572`, `app.py:2275-2305` | lock 不取得時に `check_ticks` へ `status='skipped'` を best-effort で 1 行記録 | グルー |
| (2) | `app.py:3577-3584` | `check_ticks` に `status='running'` を INSERT | グルー＋状態記録 |
| (3) | `app.py:3634-3651` | 開始時 wake（回収 + 配送） | コア C11 |
| (4) | `app.py:3653-3661` | checkout 検査と `checks.toml` の読込・全件検証 | コア C1＋グルー |
| (5) | `app.py:3670-3682` | `checks` テーブルへの鏡同期 | コア C1 |
| (6) | `app.py:3684-3751` | due な check の選択、実行、1 件ごとの確定 | コア C2/C3/C4/C5/C6/C7 |
| (6.5) | `app.py:3753-3774` | check 由来未完了 (`lane != 'done'`) タスクの滞留検出 | コア C10 |
| (7) | `app.py:3776-3797` | 終了時 wake（開始時に失敗した task は skip） | コア C11 |
| (8) | `app.py:3799-3804` | 30 日超過履歴のバッチ prune | コア C12＋グルー |
| (9) | `app.py:3810-3815` | `check_ticks` の最終 UPDATE | コア C12 |

`run_check_tick` は全体の予算を 4 段階に分ける。

- `tick_deadline = mono_start + tick_budget` (`app.py:3541-3542`)
- `end_work_deadline = tick_deadline - effective_reserve` (`app.py:3663-3668`)
- `commit_start_deadline = end_work_deadline - effective_commit_reserve` (`app.py:3686-3692`)
- `exec_deadline = commit_start_deadline - effective_cleanup_reserve` (`app.py:3694-3696`)

### 1.2 status と exit code

| status | 意味 | exit code | 根拠 |
| --- | --- | --- | --- |
| `skipped` | lock 不取得。skip 行だけ記録 | 0 | `app.py:3566-3572`, `app.py:2290-2297` |
| `running` | tick 実行中。異常終了すると残留し得る | - | `app.py:3580-3584` |
| `ok` | 完走。個別 check の失敗 (`failed_exit` 等) や、残り時間が timeout 未満の後続 check の延期 (未実行のまま `checks_deferred` に計上) を含み得る | 0 | `app.py:3698-3699`, `app.py:3811` |
| `aborted` | 予算切れ・中断。中断した check 自身は状態を進めないが、それ以前に commit 済みの check の状態更新は残る | 0 | `app.py:3701-3716`, `app.py:3748-3751` |
| `config_error` | checkout / TOML 検証失敗 | 1 | `app.py:3658-3661` |
| `failed` | DB エラー、commit 失敗、滞留検出失敗 | 1 | `app.py:3675-3682`, `app.py:3741-3746`, `app.py:3806-3808` |

`_finalize_tick` は `app.py:3590-3632`。最終 UPDATE 自体が失敗した場合は、戻り値の status を `config_error` 以外は `failed` に落とすが、DB の tick 行は更新されず `running` のまま残る。`unnotified_tasks` が DB へ記録されるのは UPDATE 成功時だけで、失敗時は戻り値でも `None` になり得る (`app.py:3599-3614`)。

### 1.3 関係するテーブル

スキーマは `ensure_check_schema` (`app.py:2197-2272`) と `Store.__init__` (`app.py:441-540`) にある。

| テーブル | 主な列 | 作成箇所 |
| --- | --- | --- |
| `checks` | `name`, `interval`, `command`, `timeout`, `skill`, `env`, `fault_threshold`, `enabled`, `toml_order`, `last_started`, `last_actual_started_at`, `last_outcome`, `fault_count`, `prev_command`, `updated_at` | `app.py:2208-2223` |
| `check_runs` | `id`, `tick_id`, `check_name`, `started_at`, `finished_at`, `exit_code`, `outcome`, `stdout_excerpt`, `stderr_excerpt`, `events_deferred`, `clock_anomaly` | `app.py:2224-2235` |
| `check_run_events` | `id`, `run_id`, `dedup_key`, `outcome`, `task_id`, `suppressed_by_task_id` | `app.py:2239-2245` |
| `check_ticks` | `id`, `started_at`, `finished_at`, `status`, `wake_failed`, `unnotified_tasks`, `checks_deferred`, `wake_disabled` | `app.py:2247-2257` |
| `check_tasks` | `task_id`, `check_name`, `kind`, `dedup_key`, `skill`, `needs_wake`, `notified_at`, `last_wake_attempt_at`, `created_at` | `app.py:2259-2268` |
| `tasks` | `id`, `title`, `request`, `pane`, `run`, `result`, `remaining`, `lane`, `decision_id`, `created_at`, `updated_at`, `machine`, `kind`, `done_when`, `claimed_by`, `claimed_at` | `app.py:480-498` |

`check_tasks` の `(check_name, kind, dedup_key)` 索引は非 unique (`app.py:2269`)。重複を防ぐのは DB 制約ではなく、後述する tick の問い合わせと flock による直列化である。

## 2. コア処理の一覧

| ID | コア処理 | 入口 | 主な出力 |
| --- | --- | --- | --- |
| C1 | 設定の検証と `checks` 鏡同期 | `load_and_validate_checks_config` (`app.py:2464-2608`), `sync_checks_mirror` (`app.py:2709-2753`) | 検証済み check 定義、`checks` 行の追加・更新・無効化 |
| C2 | due な check の選択 | `check_due_info` (`app.py:2761-2779`), `select_due_checks` (`app.py:2782-2810`) | 実行順の check 一覧、`clock_anomaly` |
| C3 | 出力イベントの取り込み・検証 | `parse_check_jsonl` (`app.py:2813-2857`) | 検証済み `(dedup_key, title, body)` の列、または `failed_output` |
| C4 | outcome の決定 | `run_check_command` (`app.py:2879-3020`), `commit_check_run` (`app.py:3044-3054`) | `outcome`、`check_runs` 行、`checks` 状態更新の有無 |
| C5 | イベント起票 | `commit_check_run` (`app.py:3072-3116`) | `tasks` / `check_tasks` / `check_run_events` 行、起票・抑止・延期の判断 |
| C6 | 起票の重複抑止 | `commit_check_run` (`app.py:3076-3084`, `app.py:3119-3126`), `detect_task_stagnation` (`app.py:2654-2661`) | `suppressed` / 故障起票の抑止 / 通知の更新 |
| C7 | fault の蓄積と故障起票 | `commit_check_run` (`app.py:3117-3153`), `sync_checks_mirror` (`app.py:2723-2724`, `app.py:2748-2753`) | `checks.fault_count`、故障タスク |
| C8 | task key / task id の生成 | `parse_check_jsonl` (`app.py:2846-2852`), `commit_check_run` (`app.py:3089`, `app.py:3097-3100`, `app.py:3136-3148`), `detect_task_stagnation` (`app.py:2695-2704`) | `check_tasks.dedup_key`、`tasks.id` |
| C9 | tick が起こす lane 遷移 | `commit_check_run` (`app.py:3093-3096`, `app.py:3141-3144`), `detect_task_stagnation` (`app.py:2697-2700`) | `tasks.lane='todo'` の新規行のみ |
| C10 | 滞留検出 | `detect_task_stagnation` (`app.py:2611-2706`) | 滞留通知タスクの起票・更新・抑止 |
| C11 | wake / 通知の判断 | `run_wake_pass` (`app.py:3257-3386`), `_deliver_wake_run_inbox` (`app.py:3177-3236`) | `needs_wake` / `notified_at` / `last_wake_attempt_at`、run-inbox 投入 |
| C12 | tick の確定・履歴 prune・読み取り | `_finalize_tick` (`app.py:3590-3632`), `prune_check_history` (`app.py:3435-3513`), `check_status_data` (`app.py:3938-4031`) | `check_ticks` 最終行、削除された履歴、状態表示 |

## 3. 各コア処理の入出力定義

### C1. 設定の検証と `checks` 鏡同期

**関数とアンカー**

- `parse_task_stagnation_config` (`app.py:2092-2114`)
- `load_and_validate_checks_config` (`app.py:2464-2608`)
- `sync_checks_mirror` (`app.py:2709-2753`)
- `ensure_check_schema` (`app.py:2197-2272`)

**入力**

- `checks.toml` の実ファイル (`app.py:2490-2494`)。
- checkout の状態。`git rev-parse --show-toplevel`、現在ブランチ、`git status --porcelain=v2 -z --untracked-files=no --no-renames --no-show-stash` を合計 5 秒以内で読む。台帳の変更は設定やコマンドの実体と照合する。
- `checks` テーブルの既存行 (`app.py:2714`)。
- `[task_stagnation]` の `enabled` / `threshold_seconds` (`app.py:2092-2114`)。

**出力**

- 検証済み check 定義の列。`name`, `interval`, `command`, `command_identity`, `argv`, `timeout`, `skill`, `env`, `fault_threshold`, `enabled`, `toml_order` (`app.py:2594-2606`)。
- `checks` 行の INSERT / UPDATE (`app.py:2721-2747`)。
- TOML に無い既存 check の `enabled=0`, `fault_count=0` への更新 (`app.py:2748-2753`)。
- 設定不備は `CheckConfigError` となり、tick は `config_error` で (5)〜(8) を飛ばす (`app.py:3658-3661`)。

**維持している不変条件**

- 最上位キーは `checks` と `task_stagnation` だけ。check の未知キー、name 重複、負・非有限の interval/timeout、範囲外の `fault_threshold` を拒否する (`app.py:2496-2542`)。
- `command` は checkout 配下の実在ファイルで、checkout ルート自体は拒否する (`app.py:2578-2587`)。
- `command_identity` は解決後の argv の JSON、`command` は TOML 上のパス表現の JSON として分離される (`app.py:2590-2592`)。
- `fault_count` を 0 に戻すのは、command の変更または無効化のときだけ。`env` / `timeout` だけの変更では保持する (`app.py:2723-2724`)。

**I/O からの分離**

- TOML の型・値検証は純粋な関数に近いが、実際には git 検査・ファイル読込と同じ関数に混在している。
- `sync_checks_mirror` は「既存行との差分判定」と「SQL の INSERT/UPDATE」が同じ `BEGIN IMMEDIATE` 内に混在している (`app.py:2712-2753`)。差分だけを返す純粋関数には分かれていない。

### C2. due な check の選択

**関数とアンカー**

- `check_grace_seconds` (`app.py:2756-2758`)
- `check_due_info` (`app.py:2761-2779`)
- `select_due_checks` (`app.py:2782-2810`)

**入力**

- `checks` の `enabled`, `interval`, `last_started`, `last_actual_started_at`, `last_outcome`, `toml_order` (`app.py:2764-2768`, `app.py:2786`)。
- tick 開始時刻 `tick_started_ts` (`app.py:3543-3553`)。
- TOML 側の `enabled` (`app.py:2790-2792`)。

**出力**

- `(is_due, priority_group, clock_anomaly, ls_ts, la_ts)` (`app.py:2761-2762`)。
- `select_due_checks` は due な定義を `(group, last_started, last_actual_started_at, toml_order)` で並べたリスト (`app.py:2796-2810`)。group は履歴なし 0、時計巻き戻り 1、通常 2。

**判断規則**

- `last_started` / `last_actual_started_at` / `last_outcome` のいずれかが NULL なら即 due (`app.py:2770-2771`)。
- どちらかが tick 開始時刻より未来なら `clock_anomaly=True` で即 due (`app.py:2773-2774`)。
- 成功系 (`ok_silent` / `fired` / `suppressed` / `mixed`) の後は `last_started`、失敗系 (`failed_exit` / `failed_timeout` / `failed_output`) の後は `last_actual_started_at` を基準にする (`app.py:2776`, 定数は `app.py:2073-2074`)。
- `grace = min(30, floor(interval / 10))`。due は `tick_started_ts >= base_ts + interval - grace` (`app.py:2756-2758`, `app.py:2777-2778`)。

**維持している不変条件**

- この関数は DB を書き換えない。due 判定と `clock_anomaly` の記録だけを返す。
- `aborted` は `commit_check_run` が `checks` を更新しないため、通常運用では `last_outcome` に現れない (`app.py:3058-3066`)。

**I/O からの分離**

- `check_due_info` は行 dict と時刻だけを受け取る純粋関数で、分離済み。
- `select_due_checks` は DB 読み取りと純粋な due 判定・ソートを同じ関数で行うが、行を引数にすれば判定部分は切り出せる。

### C3. 出力イベントの取り込み・検証

**関数とアンカー**

- `run_check_command` (`app.py:2879-3020`) が stdout / stderr を回収する。
- `parse_check_jsonl` (`app.py:2813-2857`) が DB 書き込み前に全行を検証する。
- `commit_check_run` (`app.py:3044-3054`) が検証結果を outcome に反映する。

**入力**

- check プロセスの `raw_stdout` バイト列。
- `CHECK_STDOUT_LIMIT=65536` (`app.py:2065`)。`run_check_command` は上限 +1 バイトまで読み、超過を検出できる (`app.py:2951`)。

**イベントの契約 (`parse_check_jsonl`)**

- 空行・空白だけの行は無視する (`app.py:2828-2831`)。
- 各行は JSON オブジェクトでなければならない (`app.py:2836-2837`)。
- `title` と `body` は必須。`title` は 1〜200 文字で NUL・サロゲートを拒否。`body` はサロゲートを拒否する (`app.py:2838-2845`)。
- `key` は任意。ある場合は `^[A-Za-z0-9._/-]{1,200}$` に一致する必要がある (`app.py:2846-2850`, 定数は `app.py:2072`)。
- 同じ stdout 内で `dedup_key` が重複したら、その run 全体を不正とする (`app.py:2853-2855`)。`key` 省略は `dedup_key=''` になるため、複数の key 省略行も重複として不正になる。
- 未知のフィールドは無視される (`app.py:2838-2856`)。テストでも `extra` を許容している (`tests/test_checks.py:1208-1210`)。

**出力**

- 正常: `(True, [(dedup_key, title, body), ...])` (`app.py:2814-2815`)。
- 不正: `(False, None)`。64 KiB 超過、UTF-8 不正、JSON 不正、型不正、重複 key が該当する (`app.py:2816-2821`, `app.py:2832-2855`)。

**維持している不変条件**

- 検証は DB 書き込み前に行われ、1 行でも不正ならイベントを 1 件も起票しない。`commit_check_run` は `valid=False` を `failed_output` にする。イベント起票はしないが、失敗系 outcome として fault 蓄積の対象になり (C7)、`checks` の更新や故障タスクの起票が起こり得る (`app.py:3052-3054`, `app.py:3127-3151`)。
- 検証に到達するのは、timeout せず・aborted でなく・exit code が 0 のときだけ (`app.py:3046-3054`)。

**I/O からの分離**

- `parse_check_jsonl` はバイト列だけを受ける純粋関数で、分離済み。ここはコアの中でも境界が明確である。
- stdout の回収 (`run_check_command`) と deadline 分類は subprocess グルーに強く結び付いている。

### C4. outcome の決定

**関数とアンカー**

- `run_check_command` の deadline 分類 (`app.py:2913-2918`)。
- `commit_check_run` の outcome 決定 (`app.py:3044-3054`)。
- 定数 `CHECK_SUCCESS_OUTCOMES`, `CHECK_FAILURE_OUTCOMES`, `CHECK_ALL_OUTCOMES` (`app.py:2073-2075`)。

**入力**

- `timed_out`, `aborted`, `exit_code`, `raw_stdout` (`app.py:3033-3036`)。
- `chk['clock_anomaly']` (`app.py:3042`)。

**出力**

- `outcome` は次の優先順位で決まる (`app.py:3044-3054`)。
  1. `timed_out` → `failed_timeout`
  2. `aborted` → `aborted`
  3. `exit_code != 0` → `failed_exit`
  4. stdout が不正 → `failed_output`
  5. 正常系。`fired_count > 0 and suppressed_count > 0` → `mixed`、`fired_count > 0` → `fired`、`suppressed_count > 0` → `suppressed`、それ以外 → `ok_silent` (`app.py:3108-3115`)。
- `aborted` は `check_runs` の INSERT だけを行い、`checks` の `last_started` / `last_actual_started_at` / `last_outcome` / `fault_count` を更新しない (`app.py:3038-3039`, `app.py:3058-3066`)。

**維持している不変条件**

- `checks.last_outcome` は `aborted` にならない。
- `aborted` の run は `exit_code=NULL`, `events_deferred=0`, `created_task_ids=[]` で記録される (`app.py:3060-3066`)。
- deadline の支配関係は `timeout_at <= tick_deadline` なら `failed_timeout`、そうでなければ `aborted` (`app.py:2913-2918`)。

**I/O からの分離**

- 優先順位の判断は純粋だが、分類の実行位置は分かれる。timeout / abort / exit code / stdout 検証による分類は `BEGIN IMMEDIATE` の前 (`app.py:3045-3055`) で、正常イベントの fired / suppressed 判定と書き込みはトランザクション内にある。`run_check_command` 側の deadline 分類も subprocess 回収と同じ関数にある。

### C5. イベント起票

**関数とアンカー**

- `commit_check_run` のイベント処理 (`app.py:3072-3116`)。
- `CHECK_EVENT_CAP=20` (`app.py:2068`)。

**入力**

- `parse_check_jsonl` が返したイベント列 (`app.py:3053`)。
- `chk['name']`, `chk['skill']` (`app.py:3083`, `app.py:3091`)。
- `check_tasks` / `tasks` の既存 open event 行 (`app.py:3076-3084`)。
- `finished_iso` (`app.py:3095`, `app.py:3100`)。

**出力**

- 起票する場合:
  - `tasks` に `id=uuid4().hex`, `title=event.title`, `request=body` (NUL 除去・1000 文字上限), `lane='todo'`, `kind='monitor'`, `done_when='skill:<skill> の手順で対応し完了する'` を INSERT (`app.py:3089-3096`)。
  - `check_tasks` に `kind='event'`, `dedup_key=event.key`, `skill=chk['skill']`, `needs_wake=1` を INSERT (`app.py:3097-3101`)。
  - `check_run_events` 用に `(dedup_key, 'fired', task_id, None)` を記録 (`app.py:3104`)。
- 既存 open task がある場合:
  - `suppressed_count` を増やし、`(dedup_key, 'suppressed', None, existing_task_id)` を記録 (`app.py:3085-3087`)。
- 上限到達後:
  - `events_deferred` を増やし、タスクは作らない (`app.py:3105-3106`)。
- run の outcome は `fired` / `suppressed` / `mixed` / `ok_silent` のいずれか (`app.py:3108-3115`)。

**維持している不変条件**

- 1 check 実行で新規起票するイベントは 20 件以下。`suppressed` は上限枠を消費しない (`app.py:3085-3106`)。
- イベントの `title` / `body` は検証済みで、`request` への切詰めは起票時に行う。
- `tasks` と `check_tasks` の INSERT、`check_run_events` の記録、`check_runs` の INSERT、`checks` の UPDATE は同じ `BEGIN IMMEDIATE` 内で確定する (`app.py:3056-3057`, `app.py:3155-3173`)。

**I/O からの分離**

- 起票判断 (既存 open の照合、上限、suppressed / deferred の分類) と SQL が同じループに混在している。純粋な `processEvents` に相当する判断は `proofs/CheckRunner.lean:320-435` にあるが、実装側には対応する関数がない。
- 既存 task の問い合わせが判断の一部になっており、DB スナップショットなしに判断だけを呼ぶことはできない。

### C6. 起票の重複抑止

**関数とアンカー**

- イベント: `commit_check_run` (`app.py:3076-3087`)。
- 故障: `commit_check_run` (`app.py:3119-3129`)。
- 滞留通知: `detect_task_stagnation` (`app.py:2654-2670`)。
- 照合 CLI: `check_event_keys` (`app.py:3844-3860`)。

**入力**

- `check_tasks.check_name`, `check_tasks.kind`, `check_tasks.dedup_key`。
- `tasks.lane`。open の判定は `tasks.lane != 'done'` (`app.py:3080`, `app.py:3123`, `app.py:2658`)。

**出力と規則**

- event は `(check_name, kind='event', dedup_key)` が一致し、`tasks.lane != 'done'` の行を `created_at ASC, task_id ASC` で 1 件引く。あれば起票せず `suppressed`、なければ起票する (`app.py:3076-3106`)。
- fault は `(check_name, kind='fault', dedup_key='')` が一致し、`tasks.lane != 'done'` の行があれば故障カウンタを進めず、故障タスクも作らない (`app.py:3119-3129`)。
- stagnation は `kind='stagnation'` かつ `tasks.lane != 'done'` の通知があれば、新規起票せず `request` の更新だけを行う (`app.py:2654-2670`)。
- `check_event_keys` は `check_tasks` の `kind='event'` を `tasks` と結合せずに読み、完了済みも含めてキーを返す (`app.py:3849-3859`)。

**維持している不変条件**

- `event` と `fault` は `kind` が異なるため、`dedup_key=''` でも互いに抑制しない (`app.py:3080` と `app.py:3123`)。
- 同一 tick 内では flock と `BEGIN IMMEDIATE` により、同じキーの二重起票は起きない。
- DB には `(check_name, kind, dedup_key)` の部分 unique 制約がない (`app.py:2269`)。外部 writer や過去の不整合で open 行が複数ある場合、event は最も古い 1 件を `suppressed_by_task_id` に記録し、残りはそのまま残る (`app.py:3081-3087`)。

**I/O からの分離**

- 重複判定は SQL の `SELECT` そのもので、判断と読み取りが分離されていない。`hasIncomplete` に相当する純粋な判定はモデル (`proofs/CheckRunner.lean:113-125`) にしかない。

### C7. fault の蓄積と故障起票

**関数とアンカー**

- `commit_check_run` の失敗系処理 (`app.py:3117-3153`)。
- `sync_checks_mirror` の `fault_count` リセット (`app.py:2723-2724`, `app.py:2748-2753`)。
- 設定検証の `fault_threshold` (`app.py:2538-2542`)。
- 定数 `CHECK_FAULT_SKILL='check-fault'` (`app.py:2071`)。

**入力**

- `outcome` が失敗系かどうか (`app.py:3117-3118`)。
- `checks.fault_count` と `checks.fault_threshold` (`app.py:3131-3133`)。
- 未完了の故障タスクの有無 (`app.py:3119-3126`)。
- `exit_code` と `stderr_excerpt` (`app.py:3138`)。

**出力**

- 成功系: `fault_count=0` (`app.py:3116`)。
- 失敗系で open fault がある: `fault_count=0` のまま、故障タスクは作らない (`app.py:3127-3129`)。
- 失敗系で open fault がない: `next_fc = fault_count + 1`。
  - `next_fc >= fault_threshold` なら、`tasks` と `check_tasks(kind='fault', dedup_key='')` に故障タスクを 1 件作り、`fault_count=0` に戻す (`app.py:3134-3151`)。
  - しきい値未満なら `fault_count=next_fc` (`app.py:3152-3153`)。
- 故障タスクの `tasks.kind` は `monitor`、`done_when` は `skill:check-fault ...` (`app.py:3139-3148`)。

**維持している不変条件**

- `fault_count` は通常 `fault_threshold` 未満で、閾値到達時に 0 に戻る。例外として、設定変更で `fault_threshold` を既存の `fault_count` 以下に下げた場合、鏡同期は count を保持するため (C1)、同期直後は `fault_count >= fault_threshold` になり得る。間に成功系 outcome が来れば count は 0 に戻って起票は起きず、成功を挟まず次の失敗系 outcome が来た場合に故障起票と 0 へのリセットが起きる (`app.py:2722-2734`)。
- open fault がある間は `fault_count=0` が維持され、二重起票しない。
- `command` 変更または無効化で `fault_count=0`。`env` / `timeout` の変更では保持する (`app.py:2723-2724`, `app.py:2748-2753`)。

**I/O からの分離**

- 故障カウンタの判断、open fault の照合、タスク INSERT、`checks` UPDATE が同じ `commit_check_run` のトランザクションに混在している。モデル側の `applyOutcome` (`proofs/CheckRunner.lean:127-160`) は純粋関数だが、実装は対応する純粋関数を持たない。

### C8. task key / task id の生成規則

**関数とアンカー**

- `parse_check_jsonl` の key 検証 (`app.py:2846-2852`)。
- 定数 `CHECK_KEY_RE` (`app.py:2072`)。
- `commit_check_run` の task id と `check_tasks.dedup_key` (`app.py:3089`, `app.py:3097-3100`, `app.py:3136-3148`)。
- `detect_task_stagnation` の task id と `dedup_key=''` (`app.py:2695-2704`)。
- スキーマと索引 (`app.py:2259-2269`)。

**規則**

| 種別 | `tasks.id` | `check_tasks.dedup_key` | 備考 |
| --- | --- | --- | --- |
| event (key あり) | `uuid.uuid4().hex` | JSON の `key` | `key` は `^[A-Za-z0-9._/-]{1,200}$` |
| event (key 省略) | `uuid.uuid4().hex` | `''` | 複数の key 省略行は同一 stdout 内で不正 |
| fault | `uuid.uuid4().hex` | `''` | `kind='fault'` で名前空間を分離 |
| stagnation | `uuid.uuid4().hex` | `''` | `kind='stagnation'`、`tasks.kind='monitor'` |

- task key はイベントの `key` をそのまま `dedup_key` に写すだけで、`tasks.id` から決定的に導出しない。`tasks.id` は毎回ランダムな 32 桁 hex (`app.py:3089`, `app.py:3136`, `app.py:2695`)。
- 実質的な一意性の単位は `(check_name, kind, dedup_key)` で、`check_tasks` の非 unique 索引がそれを補助する (`app.py:2269`)。
- check task は `tasks.decision_id=NULL` で作られ、`request_key` は付かない (`app.py:3093-3095`, `app.py:3141-3143`, `app.py:2697-2699`)。`request_key` は判断 (`decisions`) の再送キーであり、tick の task key とは別物である。

**維持している不変条件**

- event の `key` は形式検査を通り、同一 stdout 内で重複しない。
- `dedup_key` は `check_tasks` に保存され、後続 tick の重複抑止と `check event-keys` の照合に使われる (`app.py:3078-3080`, `app.py:3854-3857`)。
- task id の一意性は UUID の確率に依存し、DB の採番ではない。

**I/O からの分離**

- task id の生成は各 INSERT の直前に `uuid.uuid4().hex` を書いており、キー生成規則を表す関数がない。イベント key の検証だけは `parse_check_jsonl` に分離されている。

### C9. tick が引き起こす lane 遷移

**関数とアンカー**

- tick の起票 (`app.py:3093-3096`, `app.py:3141-3144`, `app.py:2697-2700`)。
- 下流の lane 変更: `Store.add_task` (`app.py:758-778`), `Store.claim_task` (`app.py:1253-1270`), `Store.reconcile_lane` (`app.py:807-868`), `Store.update_task` (`app.py:786-805`), `Store.refuse_lane` (`app.py:780-784`)。
- lane の定義 (`app.py:31`)。

**tick 自身の出力**

- event / fault / stagnation のいずれも `lane='todo'` で INSERT する。tick は既存 task の lane を UPDATE しない。
- tick が書くのは `tasks` の新規行と `check_tasks` の新規行、`checks` / `check_runs` / `check_run_events` / `check_ticks` である。

**下流の lane 遷移**

- `Store.add_task` は新規 task を `todo` で作る (`app.py:774-777`)。
- `Store.claim_task` は `lane='todo'` の行だけを `doing` にし、`claimed_by` / `claimed_at` を入れる (`app.py:1253-1270`)。
- `Store.reconcile_lane` は比較条件が一致したときだけ lane と machine を書き、`done` のときは claim を空にする (`app.py:807-868`)。
- `Store.update_task` は lane を書けない (`refuse_lane` が `lane` / `machine` を拒否する, `app.py:780-784`)。

**維持している不変条件**

- tick が作る task は必ず `todo` で始まる。
- `wake` の候補は `todo` かつ `pane=''` かつ `run=''` の task だけ (`app.py:3314-3317`)。lane が進むか pane/run が入ると wake 対象から外れる。
- `stagnation` の候補は `lane != 'done'` かつ `kind != 'stagnation'` の check task (`todo` は `ct.created_at`、それ以外の未完了 lane は `t.updated_at` を age 基準にする)。

**I/O からの分離**

- tick 側の lane 判断は「新規行を todo にする」だけで、意味論的な遷移判断は持たない。下流の `claim_task` / `reconcile_lane` は lane の検証と SQL が同じ関数に混在している。

### C10. 滞留検出

**関数とアンカー**

- `parse_task_stagnation_config` (`app.py:2092-2114`)。
- `detect_task_stagnation` (`app.py:2611-2706`)。
- 定数 (`app.py:2079-2085`)。

**入力**

- `[task_stagnation]` の `enabled` と `threshold_seconds` (`app.py:2618-2620`)。
- `check_tasks` と `tasks` の結合。`ct.kind != 'stagnation'` かつ `tasks.lane != 'done'` の全候補について、`todo` は `ct.created_at`、`doing` / `worker` 等の他 lane は `tasks.updated_at` を基準にした最古行 (基準時刻昇順、`tasks.id` 昇順)。基準時刻が解釈不能な場合はフォールバックせず `action='none'` (`reason='invalid_created_at'`) として fail-closed に倒す (`detect_task_stagnation`)。
- 未完了の通知 (`kind='stagnation'`, `tasks.lane != 'done'`) の有無 (`app.py:2654-2661`)。
- 直近に done になった通知の `MAX(tasks.updated_at)` (`app.py:2674-2680`)。

**出力**

- action は `disabled` / `none` / `updated` / `suppressed` / `created`。`invalid_created_at` と `within_threshold` は action ではなく `action=none` のときの `reason` の値である (他の reason に `no_candidates`、`suppressed` の `renotify_interval` がある) (`app.py:2618-2706`)。
- 起票時は `tasks` に `title=CHECK_STAGNATION_TITLE`, `request=固定行`, `remaining=固定行`, `lane='todo'`, `kind='monitor'`, `done_when=CHECK_STAGNATION_DONE_WHEN` を INSERT し、`check_tasks` に `kind='stagnation'`, `dedup_key=''`, `needs_wake=1` を INSERT する (`app.py:2695-2706`)。
- 未完了の通知があるときは、`request` が変わった場合だけ `tasks.request` と `tasks.updated_at` を更新する (`app.py:2665-2669`)。`remaining` は上書きしない。

**維持している不変条件**

- 候補の age が `threshold_seconds` を厳密に超えたときだけ起票する。境界 (`age == threshold`) では起票しない (`app.py:2638-2639`)。
- 人待ち lane (`human_decision` / `human_action`) の check 由来タスクも候補に含む (候補は `lane != 'done'` の全般とする決定による)。人待ちのまま `tasks.updated_at` から閾値を超えて止まれば滞留として通知する。
- 通知自身 (`kind='stagnation'`) と完了済み (`lane='done'`) は候補にしない。manual task は `check_tasks` に載らないため候補外。`doing` / `worker` 等の非 `todo` lane で `tasks.updated_at` が更新され続けている間は、経過が閾値以下に保たれるため誤通知しない。
- 未完了の通知 (`kind='stagnation'` かつ `tasks.lane != 'done'`) は 1 件だけ保つ。`todo` 以外の lane から滞留が起票された場合や、起票後に候補の lane が変わった場合でも、あれば新規起票せず更新する (`app.py:2654-2670`)。
- done 後の再通知は、直近 done の `updated_at` から `threshold_seconds` 未満なら抑止する (`app.py:2672-2693`)。
- 既存通知の `updated_at` は `timestamp_after` で進めるため、同時 writer が進めた時刻を巻き戻さない (`app.py:2667-2669`)。

**I/O からの分離**

- 候補の読み取り、閾値判定、通知の有無、再通知間隔の判定、INSERT/UPDATE が同じ関数の同じ `BEGIN IMMEDIATE` 内に混在している (`app.py:2622-2706`)。
- 判断だけのモデルは `proofs/TaskStagnation.lean` の `decide` (`proofs/TaskStagnation.lean:33-43`) に分離されているが、実装には対応する純粋関数がない。

### C11. wake / 通知の判断

**関数とアンカー**

- `run_wake_pass` (`app.py:3257-3386`)。
- `_deliver_wake_run_inbox` (`app.py:3177-3236`)。
- 定数 `CHECK_WAKE_PASS_BUDGET_SEC=20`, `CHECK_WAKE_ITEM_TIMEOUT_SEC=5`, `CHECK_WAKE_CB_LIMIT=2` (`app.py:2055-2057`)。

**入力**

- `check_tasks.needs_wake`, `notified_at`, `last_wake_attempt_at`, `check_name`, `kind`, `dedup_key`, `skill`, `created_at` (`app.py:3309-3320`)。
- `tasks.lane`, `tasks.pane`, `tasks.run` (`app.py:3313-3317`)。
- パス予算、1 件の timeout、連続失敗の上限、skip する task id、配送有無 (`app.py:3257-3266`)。
- `run-inbox` のパスと run id (`app.py:3333-3334`)。

**出力と判断**

1. 回収: `needs_wake=1` のうち、`tasks` が `(lane='todo' AND pane='' AND run='')` を満たさない行を `needs_wake=0` にする。`notified_at` は NULL のまま (`app.py:3284-3299`)。
2. `delivery_enabled=False` ならここで終了。候補取得・配送・打ち切り判定をしない (`app.py:3301-3303`)。
3. 候補: `needs_wake=1` かつ `(lane='todo' AND pane='' AND run='')` の task。`COALESCE(last_wake_attempt_at, created_at) ASC`、`kind='fault'` を先、`task_id` の順 (`app.py:3309-3321`)。
4. 配送: 1 件ごとに `_deliver_wake_run_inbox` を呼ぶ。run id が指定されていればそれを使い、無ければ `run-inbox active` で解決する。`issue-periodic --periodic check`、続いて `send --periodic check` を同じ期限で呼ぶ。例外として、受信側が periodic 未対応を明示した場合 (rc=2 と特定のエラー文) は `send` を `--periodic check` なしで呼び、本文の接頭辞も `[info]` になる (`app.py:3177-3236`)。通知本文は `check` / `kind` / `task_id` / `skill` だけで、event の title / body を含めない (`app.py:3197-3201`)。
5. 成功: `needs_wake=0`, `notified_at=attempt_iso`, `last_wake_attempt_at=attempt_iso` (`app.py:3369-3373`)。
6. 失敗: `last_wake_attempt_at` だけ更新し、`needs_wake=1` のまま (`app.py:3374-3378`)。連続失敗が `cb_limit` に達したらそのパスを打ち切る (`app.py:3383-3384`)。
7. 残り予算が 1 件分に満たなければ `truncated=True` で打ち切る (`app.py:3336-3340`)。

**維持している不変条件**

- 回収は配送 I/O より前に無条件で行う (`app.py:3284-3299`)。
- 通知済み (`notified_at`) は送信成功時だけ記録する。回収では記録しない。
- `needs_wake` が 0 になるのは、送信成功または回収のときだけ。
- 開始時 wake で失敗した task は終了時 wake の `skip_task_ids` に入り、同じ tick で再試行しない (`app.py:3783-3786`)。
- `--no-wake` でも回収だけは行う (`app.py:3301-3303`, `app.py:3643`, `app.py:3791`)。

**I/O からの分離**

- `deliver_fn` を受け取るため配送部分は差し替え可能 (`app.py:3343-3354`)。ただし、回収 SQL、候補選択 SQL、1 件ごとの `needs_wake` / `notified_at` UPDATE は同じ関数内にあり、判断と DB 書き込みは分離されていない。
- 候補取得は配送ループ前に一度だけ行い、配送直前に lane を再確認しない。候補取得後に外部 writer が task を claim した場合、そのパスでは通知され得る。次の回収で `needs_wake=0` になる。

### C12. tick の確定・履歴 prune・読み取り

**関数とアンカー**

- `_finalize_tick` (`app.py:3590-3632`)。
- `prune_check_history` (`app.py:3435-3513`)。
- `check_status_data` (`app.py:3938-4031`)。
- `check_list_data` (`app.py:3888-3913`)。
- `check_event_keys` (`app.py:3844-3860`)。

**入力**

- `tick_id`, 最終 status, exit code, `checks_deferred`, 期限 (`app.py:3590-3592`)。
- `check_tasks.needs_wake=1` の件数 (`app.py:3602`)。
- prune の cutoff (`app.py:3800`)。`CHECK_RETENTION_DAYS=30`, `CHECK_PRUNE_BATCH=200` (`app.py:2069-2070`)。

**出力**

- `check_ticks` の `finished_at`, `status`, `wake_failed`, `unnotified_tasks`, `checks_deferred` を更新 (`app.py:3603-3606`)。
- `check_runs` / `check_run_events` / それらを持たない `check_ticks` を 30 日 cutoff で削除 (`app.py:3463-3512`)。
- `check_status_data` は `last_ok_tick_at`、直近 tick、`running` 残留/実行中、未通知数、24 時間の deferred 集計、最大 overdue を返す (`app.py:3943-4031`)。
- `check_list_data` は `checks` の鏡一覧と各 check の最新 `check_runs` を返す (`app.py:3888-3913`)。
- `check_event_keys` は `check_tasks` の event key を入力順・重複除去で返す (`app.py:3844-3860`)。

**維持している不変条件**

- `unnotified_tasks` は `check_tasks.needs_wake=1` の全件数 (`app.py:3602`)。
- prune は run を持つ親 tick を削除しない (`app.py:3496-3501`)。
- 読み取り系は `_check_readonly_db` を使い、WAL 切替・DDL・DB 新規作成をしない (`app.py:3822-3837`)。

**I/O からの分離**

- finalize は状態判断と UPDATE が小さくまとまっているが、DB エラー時の status フォールバックも同じ関数にある (`app.py:3607-3613`)。
- prune は期限判定と削除SQLが同じループにあり、純粋な「削除対象の選択」関数には分かれていない。
- 読み取り系は SQL と表示用の集計が同じ関数に混在している。

## 4. グルーとコアの境界

### 4.1 グルーとして扱うもの

| グルー | アンカー | コアとの接点 |
| --- | --- | --- |
| flock と lockfile | `check_lock_path` (`app.py:2168-2171`), `run_check_tick` (`app.py:3556-3559`) | tick 全体を直列化する前提。コアの判断には現れない |
| skip 記録 | `_record_skipped_tick` (`app.py:2275-2305`) | lock 不取得時の `check_ticks` 1 行。判断は「記録する/しない」だけ |
| SQLite 接続 | `_check_db` (`app.py:2182-2194`), `Store.db` (`app.py:542-551`) | すべてのコア判断の入出力基盤 |
| スキーマ作成・移行 | `ensure_check_schema` (`app.py:2197-2272`), `Store.__init__` (`app.py:441-540`) | tick の前に WAL と additive テーブルを作る |
| check の subprocess | `run_check_command` (`app.py:2879-3020`) | stdout/stderr 回収と deadline 分類。イベント検証は `parse_check_jsonl` に分離 |
| プロセスグループ停止 | `_terminate_process_group` (`app.py:2321-2418`), `_run_subprocess_bounded` (`app.py:2419-2448`) | cleanup 予算の実装。判断は呼び出し側 |
| git 検査 | `_run_git_checked` (`app.py:2451-2462`) | config 検証の前提。checkout の外部状態を読む |
| 設定ファイル I/O | `load_and_validate_checks_config` (`app.py:2490-2494`) | TOML の読み込み。検証ポリシーと同じ関数 |
| run-inbox 呼び出し | `_deliver_wake_run_inbox` (`app.py:3177-3236`), `_run_subprocess_bounded` | wake の配送。判断は `run_wake_pass` |
| HTTP serve | `Handler` (`app.py:1437`), `make_server` (`app.py:1594`), `/api/checks` (`app.py:1527-1530`) | tick は HTTP から呼ばれない。`check_list_data` の読み取り経路だけ |
| 時計 | `_parse_check_now_env` (`app.py:2117-2131`), `mono_fn` / `now_fn` | 判断の入力時刻を注入するテスト境界 |

### 4.2 コアごとの分離可能性

| コア | 現状 | 分離を妨げる具体的な絡み |
| --- | --- | --- |
| C1 設定検証・鏡同期 | 一部分離 | TOML 検証は関数内で完結するが、git 検査・ファイル I/O と同じ関数。鏡同期は差分判定と SQL が同一トランザクション (`app.py:2712-2753`) |
| C2 due 選択 | 分離済みに近い | `check_due_info` は純粋。`select_due_checks` が DB 読み取りとソートを兼ねる (`app.py:2782-2810`) |
| C3 イベント検証 | 分離済み | `parse_check_jsonl` は純粋。stdout 回収は `run_check_command` に残る |
| C4 outcome 決定 | 一部分離 | 優先順位は純粋だが、`commit_check_run` の SQL トランザクション内で決定と書き込みが連続 (`app.py:3044-3054`) |
| C5 イベント起票 | 混在 | 既存 open の SELECT、上限判定、INSERT が同じループ (`app.py:3072-3106`) |
| C6 重複抑止 | 混在 | 判断が SQL の `SELECT` そのもの (`app.py:3076-3084`, `app.py:3119-3126`) |
| C7 fault 蓄積 | 混在 | カウンタ読み取り、open fault 照合、INSERT、UPDATE が同じ関数 (`app.py:3117-3153`) |
| C8 task key / id | 混在 | `uuid.uuid4().hex` を INSERT 直前に書く。キー規則の関数がない (`app.py:3089`, `app.py:3136`, `app.py:2695`) |
| C9 lane 遷移 | tick 側は単純 | tick は `todo` INSERT のみ。下流の `claim_task` / `reconcile_lane` は判断と SQL が混在 |
| C10 滞留検出 | 混在 | 候補 SELECT、閾値判定、通知有無、再通知判定、INSERT/UPDATE が同一関数 (`app.py:2622-2706`) |
| C11 wake | 一部分離 | `deliver_fn` で配送は差し替え可能。回収・候補 SELECT・状態 UPDATE は同じ関数 (`app.py:3284-3384`) |
| C12 finalize/prune/読み取り | 混在 | 状態判断と UPDATE、期限判定と DELETE、SQL と表示集計がそれぞれ同一関数 |

### 4.3 境界を引くときに残る結合

1. **トランザクションが判断の単位になっている。** `commit_check_run` は outcome 決定、イベント重複判定、上限判定、故障カウント、タスク INSERT、`checks` UPDATE を 1 つの `BEGIN IMMEDIATE` にまとめる (`app.py:3056-3173`)。判断だけを先に確定してから書き込む二段階にはなっていない。
2. **「open task の照合」が SQL に埋まっている。** `hasIncomplete` に相当する判断は、`tasks.lane != 'done'` を含む SELECT (`app.py:3076-3084`, `app.py:3119-3126`) でしか表現されていない。
3. **キー生成と INSERT が不可分。** event / fault / stagnation の task id は INSERT の直前に生成され (`app.py:3089`, `app.py:3136`, `app.py:2695`)、生成規則を単体で検査する入口がない。
4. **wake の配送判断と状態更新が交互に進む。** `run_wake_pass` は候補を取得した後、1 件ごとに配送し、その結果で `check_tasks` を UPDATE する (`app.py:3336-3384`)。配送結果の列を先に作り、状態遷移を後段で適用する形にはなっていない。
5. **予算判断が意味論の呼び出し順を決めている。** `run_check_tick` の `exec_deadline` / `commit_start_deadline` / `end_work_deadline` が、due 実行、滞留検出、終了時 wake、prune の実行可否を直接決める (`app.py:3686-3804`)。時間のグルーと意味論の順序が同じ関数にある。

## 5. 既存の形式資産との対応

### 5.1 `proofs/CheckRunner.lean` が扱う範囲

`proofs/CheckRunner.lean` (697 行) は次を扱う。

| モデル | 行 | 対応する実装 |
| --- | --- | --- |
| `Outcome` と優先順位 | `proofs/CheckRunner.lean:5-36` | C4。`commit_check_run` の outcome 優先順位 (`app.py:3044-3054`) |
| `TaskKind` / `TaskRecord` | `proofs/CheckRunner.lean:38-54` | C5/C6/C7 の `check_tasks.kind` と open 判定 |
| `grace` / `isClockAnomaly` / `dueBase` / `isDue` | `proofs/CheckRunner.lean:73-111` | C2。`check_grace_seconds` と `check_due_info` (`app.py:2756-2779`) |
| `hasIncomplete` / `findIncompleteId` | `proofs/CheckRunner.lean:113-125` | C6。event / fault の open task 照合 |
| `applyOutcome` | `proofs/CheckRunner.lean:127-160` | C4/C7。成功時の reset、失敗時の fault_count と故障起票 |
| `syncFaultCount` | `proofs/CheckRunner.lean:162-171` | C7。`sync_checks_mirror` の reset (`app.py:2723-2724`) |
| `ValidState` と保存定理 | `proofs/CheckRunner.lean:173-303` | `last_outcome != aborted`、履歴の揃い、`fault_count < threshold`、open fault 時の 0 |
| `processEvents` と 20 件上限 | `proofs/CheckRunner.lean:320-435` | C5/C6。20 件上限、suppressed 非消費、deferred |
| `runFailureStreak` と Liveness | `proofs/CheckRunner.lean:438-474` | C7。閾値回目の失敗で故障タスクが起票される |
| `TickBudget` / `phaseDeadline` / `cappedMirrorBusy` | `proofs/CheckRunner.lean:476-587` | tick の 4 段階予算と mirror の busy timeout |
| `shouldSendWake` / `wakeDelivered` | `proofs/CheckRunner.lean:671-695` | C11 の配送可否の最小モデル。DB 回収・候補選択は扱わない |

### 5.2 `proofs/CheckRunner.als` が扱う範囲

`proofs/CheckRunner.als` (292 行) は、1 Check・4 Task・有限ステップの有界モデルで、due 判定、重複抑止、故障カウンタ、aborted、設定同期を検査する。

- `isClockAnomaly` / `isDue` (`proofs/CheckRunner.als:59-70`)
- `hasIncomplete` (`proofs/CheckRunner.als:55-58`)
- `stepRunCheck` (`proofs/CheckRunner.als:118-176`): 成功系・失敗系・aborted、event 1 件の起票、故障タスクの起票
- `stepCompleteTask` (`proofs/CheckRunner.als:178-185`): 完了による抑止解除
- `stepConfigSync` (`proofs/CheckRunner.als:187-205`): command 変更・無効化による `fault_count` リセット
- Safety: `LastOutcomeNeverAborted`, `FaultCounterBoundedAndGated`, `NoDuplicateIncompleteTasks`, `AbortedLeavesCheckStateIntact`, `FailureDueRespectsActualStart`, `IntervalThreeGraceBoundary` (`proofs/CheckRunner.als:221-268`)
- Witness: 名前空間分離、故障ライフサイクル、aborted を挟む失敗列 (`proofs/CheckRunner.als:273-292`)

Als は静的に `interval=3`, `faultThreshold=2` とし、20 件上限や JSONL 検証はモデル化していない。実装の全設定値に対する証明ではなく、有限の反例探索である。

### 5.3 モデルがないコア処理

次の処理は `CheckRunner.lean` / `CheckRunner.als` の対象外、またはごく一部だけである。

| コア | 状況 |
| --- | --- |
| C1 設定検証・checkout 検査 | `syncFaultCount` の reset 以外はモデルなし。TOML の型・範囲・command のパス検査はテストのみ |
| C3 JSONL の取り込み・検証 | モデルなし。`processEvents` は「検証済みで重複キーなしのイベント列」を前提にする (`proofs/CheckRunner.lean:320`) |
| C5 のタスク本文・title / body / done_when の生成 | モデルなし。モデルは `TaskRecord` の存在と kind / key だけを扱う |
| C6 の `check_event_keys` 照合 | モデルなし |
| C8 task id / dedup key の生成 | モデルなし。モデルは `dedupKey` を既知の抽象値として扱う |
| C9 tick の `todo` INSERT と lane 全体の遷移 | `stepCompleteTask` が完了だけを扱う。tick の起票時 lane、claim、reconcile、wake の pane/run 条件はモデルなし |
| C10 滞留検出 | `CheckRunner.lean` / `.als` ではなく `proofs/TaskStagnation.lean` が扱う。非 `done` 候補、lane 別 age 基準 (`todo` は `created_at`、それ以外は `updated_at`)、open notice、再通知間隔、自己除外をモデル化する (`proofs/TaskStagnation.lean`) |
| C11 wake の回収・候補順・`notified_at` | `shouldSendWake` / `wakeDelivered` は配送可否だけ。回収 SQL、候補の並び、成功時の `notified_at` 更新、CB、予算打ち切りはモデルなし |
| C12 `check_ticks` の status、skip、finalize、prune、読み取り | モデルなし |
| 予算の実装詳細 | `TickBudget` は期限の単調順を扱うが、実装の finalize / commit の 10% cap や cleanup の比例縮小はモデル化していない |

## 6. 仕様と実装の食い違い

以下は、コードを読む過程で見つけた「文書・コメントの記述」と「実装の振る舞い」の差である。本文の説明は実装を基準にし、ここではどちらかへ寄せずに列挙する。

| # | 参照 | 文書・コメント側 | 実装側 | 種類 |
| --- | --- | --- | --- | --- |
| 1 | `proofs/README.md:102` | due 判定の実装を `check_is_due` と呼ぶ | 実際の関数名は `check_due_info` (`app.py:2761`) | 名称のずれ |
| 2 | `proofs/README.md:98` | mirror skip の判断を `app.py:3264-3266` とする | 実際は `run_check_tick` の `mirror_rem <= 0` (`app.py:3671-3673`)。3264 行目は `run_wake_pass` の引数部 | 行番号のずれ |
| 3 | `proofs/README.md:98`, `proofs/CheckRunner.lean:525-538` | cleanup の各フェーズを `min(phaseStart + configured, cleanupDeadline)` で上限するとする | `_terminate_process_group` は cleanup 残量が `grace + kill_wait + tail` 未満のとき、猶予と kill 待ちを比例縮小する (`app.py:2343-2355`)。`phaseDeadline` の min だけではこの縮小を表さない | モデルと実装の差 |
| 4 | `API.md:160`, `app.py:3268-3271` | wake の回収は「claim 済み・終了済みタスクの `needs_wake=0` 化」と読める | 実際は `(lane='todo' AND pane='' AND run='')` を満たさない全タスクを回収する。pane だけ入った todo、human/worker などの lane も対象 (`app.py:3288-3298`) | 挙動の記述不足 |
| 5 | `API.md:164`, `app.py:2613-2615` | 未完了の通知があれば `request` / `updated_at` を更新する | `request` が変わったときだけ UPDATE する。同じ `request` なら `updated_at` も進めず、戻り値だけ `updated` になる (`app.py:2662-2670`) | 挙動の差 |
| 6 | `API.md:164` | 直近に done になった通知の `tasks.updated_at` を「done への遷移時刻」と同一視する | `Store.update_task` は done の行も更新でき、そのたびに `updated_at` を進める (`app.py:786-805`)。`Store.reconcile_lane` も done の行を更新し得る (`app.py:853-868`)。done 後に更新されると再通知の起点がずれる | 不変条件の未保証 |
| 7 | `API.md:160` | check 用テーブルは追加のみで「既存の `tasks` 表は変更せず」 | `ensure_check_schema` は `Store(resolved)` を呼び (`app.py:2200`)、レガシー DB では `Store.__init__` が `tasks` に `machine` / `kind` / `done_when` / `claimed_by` / `claimed_at` を ALTER で追加する (`app.py:485-498`) | スキーマ移行の記述漏れ |
| 8 | `app.py:3530` | `run_check_tick` は設計書の処理順 (1)〜(9) を厳密に実行する | 実装は (6) と (7) の間に (6.5) 滞留検出を持つ (`app.py:3753-3774`)。`API.md:160` は (6.5) を記載済み | コメントの更新漏れ |

件数: 8 件（名称・行番号のずれ 2 件、モデルと実装の差 1 件、挙動・記述の差 3 件、スキーマ記述 1 件、コメント更新漏れ 1 件）。

## 付録 A. 引用した行番号の確認方法

この文書の `app.py:NNNN` は、次のように関数定義と根拠行を実ファイルで確認した。

```sh
grep -n '^def run_check_tick\|^def commit_check_run\|^def parse_check_jsonl\|^def check_due_info\|^def select_due_checks\|^def detect_task_stagnation\|^def run_wake_pass\|^def prune_check_history\|^def check_status_data\|^def check_list_data\|^def check_event_keys\|^def ensure_check_schema\|^def sync_checks_mirror\|^def load_and_validate_checks_config' app.py
sed -n '3088,3116p' app.py
sed -n '3117,3153p' app.py
sed -n '3284,3299p' app.py
sed -n '3663,3673p' app.py
```

`grep -n` の結果が本文の関数開始行と一致し、`sed -n` の範囲が本文で説明した SQL・分岐・更新を含むことを確認する。モデル側は `grep -n '^def \|^theorem \|^pred \|^assert ' proofs/CheckRunner.lean proofs/CheckRunner.als` で参照箇所を確認する。
