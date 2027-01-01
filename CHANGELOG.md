# Changelog

## [v0.0.38](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.37...v0.0.38) - 2027-01-01

- chore(deps): bump Songmu/tagpr from 1.22.0 to 1.22.1 by @dependabot[bot] in https://github.com/nekottyo-orgs/decision-inbox/pull/188
- chore(deps): bump actions/create-github-app-token from 3.4.0 to 3.5.0 by @dependabot[bot] in https://github.com/nekottyo-orgs/decision-inbox/pull/187
- chore(deps): bump @astryxdesign/core and @astryxdesign/theme-neutral to 0.7.35 (combined) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/192

## [v0.0.37](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.36...v0.0.37) - 2026-12-27

- fix(difftest): 滞留 ID のハッシュを、対応付けた集合どうしで比べる by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/185

## [v0.0.36](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.35...v0.0.36) - 2026-12-26

- chore(deps): bump @astryxdesign/core and @astryxdesign/theme-neutral to 0.7.28 by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/182
- feat: 判断に undo_count を付け、回答のときに照合できるようにする by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/184
- feat(cli): list --json と task show --id を追加 (agents#1931) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/179
- fix(tui): 候補を選ぶまで Enter で回答を保存しない by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/176
- feat(backup): 控えを新しい順に指定した数だけ残す by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/177
- ci: PR で足した行に鍵や識別子が無いかを検査する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/178

## [v0.0.35](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.34...v0.0.35) - 2026-12-24

- feat: 送信記録と完了確認を記録・照会する CLI を足す by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/171
- fix(difftest,tests): pool:nits 3 件 (claimed_at 抽出・adapter 解決・int 桁上限) を修正 by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/173
- feat(difftest): op difftest の期待値を凍結ゴールデンとして固定する (#1881 PR1) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/174
- refactor(core): engine flag と Python 判断コア分岐を撤去し Rust 固定にする (issue 1881 PR2) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/175

## [v0.0.34](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.33...v0.0.34) - 2026-12-19

- chore(deps): bump @astryxdesign/core and @astryxdesign/theme-neutral to 0.7.22 by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/166
- feat(store): reconcile-lane に --require-no-remaining を追加 by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/168
- feat(stagnation): DI-2.2 滞留検知の死角 3 件を解消 (#1771) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/169
- fix(stagnation): skip unparseable baselines instead of short-circuiting (#1777) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/170

## [v0.0.33](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.32...v0.0.33) - 2026-12-18

- fix(pool-nits): deleteTask frame 定理と claimed_by コメント by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/161
- feat(stagnation): doing / worker 等の check 由来タスクを滞留検出対象に追加 by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/163

## [v0.0.32](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.31...v0.0.32) - 2026-12-15

- OTLP 系列契約 fixture で tick 系列定義を固定する (#1034) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/157
- cue-core-adapter の release assets を multi-platform 化する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/158
- fix: 一括クローズの根拠自身に紐付く task を reconcile-lane で done にできるようにする by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/156
- fix: Python 3.11 未満で起動したとき新しい python へ差し替える by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/160

## [v0.0.31](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.30...v0.0.31) - 2026-12-14

- refactor: app.py から cue_web.py を切り出す (agents #1142 PR6) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/154

## [v0.0.30](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.29...v0.0.30) - 2026-12-13

- Host / Origin のホスト名比較を大小文字非依存にする by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/135
- chore(deps): bump actions/setup-node from 7.1.0 to 7.2.0 by @dependabot[bot] in https://github.com/nekottyo-orgs/decision-inbox/pull/148
- chore(deps): bump @astryxdesign/core and @astryxdesign/theme-neutral to 0.7.18 (combined #149+#150) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/151
- check event-keys の照合をバッチ化し回帰テストを拡充する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/152
- refactor: prune_check_history の予算配分構造を明示化 by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/153

## [v0.0.29](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.28...v0.0.29) - 2026-12-10

- fix: wake_prepare 失敗計上の残エッジ 3 件 (timeout 分類・記録順序・番兵 skip 除外) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/142
- fix: 24h ウィンドウ比較・ISO タイムスタンプ受理・JSONL 深度の Python / Rust 統一 by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/144
- feat(pr-status): TUI の PR 画面を 1 PR 1 行の表にして色と記号で状態を示す by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/145
- fix: Python 3.14 でも ISO タイムスタンプ受理・offset 小数解釈を core-rs と一致させる by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/146

## [v0.0.28](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.27...v0.0.28) - 2026-12-09

- feat(pr-status): 自分の open PR の状態一覧を追加する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/139
- feat(pr-status): merge 後の stg/prod 確認状況を記録して表示する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/141

## [v0.0.27](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.26...v0.0.27) - 2026-12-09

- fix(sessions): session 終了で閉じる行を行 ID で指定する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/137
- 既存リリース再利用時に余分なファイルを拒否する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/136

## [v0.0.26](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.25...v0.0.26) - 2026-12-08

- Board Thread の alive を effect 単位にして画面の上書き競合を修正 by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/133

## [v0.0.25](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.24...v0.0.25) - 2026-12-08

- validate_config の adapter 解析失敗を config_error に分類する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/130

## [v0.0.24](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.23...v0.0.24) - 2026-12-08

- refactor: app.py から cue_claims.py を切り出す (agents #1142 PR5) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/126

## [v0.0.23](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.22...v0.0.23) - 2026-12-07

- wake_prepare の失敗を wake_failed に計上する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/128

## [v0.0.22](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.21...v0.0.22) - 2026-12-07

- fix(store): delete_task の関連行削除と reconcile_lane の claim 解除・DB 不変条件検査を追加 (agents #1187) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/124

## [v0.0.21](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.20...v0.0.21) - 2026-12-07

- refactor: app.py から cue_store.py を切り出す (agents #1142 PR4) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/123

## [v0.0.20](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.19...v0.0.20) - 2026-12-07

- refactor: app.py から cue_gauges.py を切り出す (agents #1142 PR3) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/121

## [v0.0.19](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.18...v0.0.19) - 2026-12-07

- fix: test_m2 の fd 二重 close を直す by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/119

## [v0.0.18](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.17...v0.0.18) - 2026-12-07

- fix: close sqlite3.Connection in difftest factories and test suites by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/115
- refactor: app.py から cue_otel.py を切り出す (agents #1142 PR2) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/114

## [v0.0.17](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.16...v0.0.17) - 2026-12-07

- fix(check): run_check_tick の reserve を作業予算で cap する (agents #774) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/116

## [v0.0.16](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.15...v0.0.16) - 2026-12-06

- fix(test): close synthetic HTTPError instances in test_otel by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/112
- refactor: app.py から cue_model.py を切り出す (agents #1142 PR1) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/111

## [v0.0.15](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.14...v0.0.15) - 2026-12-06

- feat(otel): Cue 本体からタスク滞留 gauge 群を OTLP 送信する (agents #1140) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/107

## [v0.0.14](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.13...v0.0.14) - 2026-12-06

- fix: 他サイトからの GET navigate 遷移を Board の同一 origin 検査で許可する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/108

## [v0.0.13](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.12...v0.0.13) - 2026-12-06

- fix(difftest): 起票の再生差分から一時 UUID を除く by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/105

## [v0.0.12](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.11...v0.0.12) - 2026-12-06

- feat(core-rs): C2 due 判定と C3 stdout 検証の Rust 実装 by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/94
- feat(core-rs): C4–C8 commit 判断束と difftest run ケース対応を実装 by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/96
- feat(core-rs): C1 設定検証の純粋部分と checks 鏡同期の差分計算を実装 by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/97
- feat(core-rs): C10 滞留検出の純粋判断コアと detect_stagnation op を実装 by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/98
- feat(core-rs): C11 wake 判断と C12 finalize/prune/読み取り集計 (X1 含む) を実装 by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/99
- fix: OTel glue と core-rs の軽微な指摘を一括対応する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/100
- feat(#848): offline difftest 基盤の全コア化 (C1–C12) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/101
- fix(core_difftest): gate gh-152079 isoformat quirk case by probe by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/102
- fix(checks): 台帳の編集中も設定を検証する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/104
- feat: core 別 engine flag ([core_engine]) と cue-core-adapter の live 配線 + release 同梱 (#848) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/103

## [v0.0.11](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.10...v0.0.11) - 2026-12-03

- fix: OTel export ガードの polish (PR #90 の cross-check should/nit 対応) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/92

## [v0.0.10](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.9...v0.0.10) - 2026-12-03

- feat: Cue に OTel 設定と OTLP メトリクス出力を追加する (agents #851) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/90

## [v0.0.9](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.8...v0.0.9) - 2026-12-02

- docs: tick 意味論コアの棚卸しと境界を文書化する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/84
- docs: 差分テスト基盤 (ゴールデン再生) の仕様 by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/86
- tick 意味論の Lean 仕様 (C5〜C9) を追加する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/87
- feat: 差分テスト基盤 (ゴールデン再生) を実装する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/88
- fix(difftest): CodeRabbit round 5 指摘を取り込む (PR #88 follow-up) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/89

## [v0.0.8](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.7...v0.0.8) - 2026-12-01

- feat: check tick にタスク滞留検出を内蔵する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/79
- fix: Cue のチェック通知に発行記録を付ける by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/81
- fix: tick の wake 配送を --no-wake で無効化し失敗理由を記録する (#850) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/82
- fix: --no-wake 時の警告抑制と tick への wake_disabled 記録 (#900) by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/83

## [v0.0.7](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.6...v0.0.7) - 2026-11-30

- feat: CUE_WEB_ALLOWED_HOSTS で serve の許可 Host を拡張する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/73

## [v0.0.6](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.5...v0.0.6) - 2026-11-30

- feat: Cue Board に check 設定の一覧 view を追加する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/74
- feat: Cue タスクに claim (doing + claimed_by/claimed_at) を追加する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/75
- feat: Cue の起票済みイベントキーを照合する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/77

## [v0.0.5](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.4...v0.0.5) - 2026-11-29

- fix: CodeQL の ReDoS と path injection 警告を解消する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/70
- chore(deps): @astryxdesign/core と theme-neutral を 0.7.17 に同時更新する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/72

## [v0.0.4](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.3...v0.0.4) - 2026-11-28

- chore: Dependabot cooldown 7d と workflow lockfile への統一 by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/63
- chore(deps): bump actions/create-github-app-token from 3.3.0 to 3.4.0 by @dependabot[bot] in https://github.com/nekottyo-orgs/decision-inbox/pull/66
- chore(deps): bump @stylexjs/stylex from 0.19.1 to 0.19.2 in /frontend by @dependabot[bot] in https://github.com/nekottyo-orgs/decision-inbox/pull/67
- check runner (tick) の実装 by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/61

## [v0.0.3](https://github.com/nekottyo-orgs/decision-inbox/compare/v0.0.2...v0.0.3) - 2026-11-28

- feat: Board の依頼 thread に task の中身と msg の tag を出す by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/56
- ci: PR 全件で動く集約 gate チェックを追加する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/59
- ci: main の push では path filter を外し verify を常時実行する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/60
- feat: セッションの累積計測を台帳に保存する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/62
- fix: task の完了を残件と判断の照合で保護する by @nekottyo in https://github.com/nekottyo-orgs/decision-inbox/pull/64

## [v0.0.2](https://github.com/nekottyo/decision-inbox/compare/v0.0.1...v0.0.2) - 2026-11-24

- feat: 公開リリースから Cue を切り替える by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/51
- feat: Cue Web に Board 画面を追加する (所属記録の観測と依頼 thread のチャット) by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/53
- fix: Board の投稿の宛先を担当 pane の worker に限る by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/55

## [v0.0.1](https://github.com/nekottyo/decision-inbox/commits/v0.0.1) - 2026-11-23

- feat: claim / watch を request_key 接頭辞で絞る by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/2
- feat: add task lanes to track request progress by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/3
- feat: web に task の lane 別一覧を足し、TUI から担当 pane へ移れるようにする by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/4
- feat: 未回答の判断の更新と取り下げを足す by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/5
- feat: 判断に付けた下書きファイルを Web と TUI で開けるようにする by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/6
- feat: 判断への回答で紐付く human_decision の task を todo へ移す by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/7
- feat: TUI の task 画面で完了の lane を既定で畳む by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/8
- feat: 停止した判断を完了扱いで閉じる close を足す by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/9
- feat: add のエラーに項目名を出し、add / list の --help に形を載せる by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/10
- chore: CodeRabbit が draft PR も自動 review するようにする by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/11
- feat: CLI の add に pre-add を挟み、hooks で対応版かを判定できるようにする by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/13
- feat: claim の token をファイルに保存し、run の開閉を runs 表に記録する by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/12
- feat: CLI の add で run の pane からの接頭辞無しの登録を断る by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/14
- fix: complete / report の token ファイル削除失敗と claim の一時ファイル残りを直す by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/15
- feat: list の answer に lease_until を出す by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/16
- feat: task reconcile-lane を足す (reconciler 専用の lane 書き込み) by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/17
- feat: move と add の --lane を断り、回答時の lane 更新を外し、機械の欄を足す by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/19
- test: CLI の list が claim 中の回答に status と lease_until を出すことを固定する by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/20
- feat: task add で種類と完了の条件を必須にする by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/21
- test: task add の入力の検査で kind と done_when を有効にする by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/22
- feat: task add で implement は PR の URL、decision は decision_id を必須にする by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/23
- feat: task reconcile-lane に --from を足し、書く前の lane が違えば exit 3 で断る by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/24
- feat: msg の受信状態を messages 表に記録する CLI を足す by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/25
- test: claim の所有権を Lean で検証する by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/26
- feat: tagpr で Cue の配布アーカイブをリリースする by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/28
- 読み取り時の状態を確かめて担当 pane と lane を更新する by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/30
- test: Cue の実機検証スキルを追加する by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/32
- fix: 確定待ちで失効した claim をエラーにする by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/38
- ci: PR の Python 回帰テストを 1 回にする by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/39
- docs: 確定後の token ファイル削除失敗時の扱いを記載する by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/40
- fix: 判断の本文と revision を同じ時点から返す by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/41
- perf: ready の取り下げ確認に部分索引を使う by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/42
- refactor: 停止した判断の再試行と終了処理を共通化する by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/45
- refactor: TUI の判断選択と初期化をまとめる by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/46
- feat: sessions 表と session open/close/list CLI を追加する by @nekottyo in https://github.com/nekottyo/decision-inbox/pull/47
