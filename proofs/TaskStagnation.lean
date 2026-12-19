namespace TaskStagnation

/-- tick が行う滞留検出の結果。既存の通知タスクがあれば起票せず更新する。
    直近の通知が done になり再通知の間隔内かつ新規の滞留タスク ID が無ければ起票しない。 -/
inductive Action where
  | none
  | create
  | update
  | suppress
  deriving DecidableEq, Repr

structure Config where
  /-- 有効なら候補を読む。 -/
  enabled : Bool
  /-- todo レーンの滞留とみなす age (秒)。 -/
  thresholdSeconds : Nat
  /-- doing / worker レーンの滞留とみなす age (秒)。未指定時は thresholdSeconds と同値。 -/
  activeThresholdSeconds : Nat
  /-- 再通知の間隔 (秒)。未指定時は thresholdSeconds と同値。 -/
  renotifySeconds : Nat
  deriving DecidableEq, Repr

inductive Lane where
  | todo
  | doing
  | worker
  | humanDecision
  | humanAction
  | done
  deriving DecidableEq, Repr

/-- レーン別の閾値。人待ちレーン (`humanDecision` / `humanAction`) と `done` は対象外 (`none`)。 -/
def laneThreshold (cfg : Config) : Lane → Option Nat
  | .todo => some cfg.thresholdSeconds
  | .doing => some cfg.activeThresholdSeconds
  | .worker => some cfg.activeThresholdSeconds
  | .humanDecision => none
  | .humanAction => none
  | .done => none

structure TaskRecord where
  taskId : Nat
  lane : Lane
  /-- check_tasks.kind = 'stagnation' の通知自身か。 -/
  isStagnationNotice : Bool
  createdAgeSeconds : Nat
  /-- tasks.claimed_at が非空なら some (経過秒)、空なら none。 -/
  claimedAgeSeconds : Option Nat
  /-- tasks.updated_at からの経過秒 (モデル上、滞留基準には使わない)。 -/
  updatedAgeSeconds : Nat
  deriving DecidableEq, Repr

/-- 滞留検出の候補は `todo` / `doing` / `worker` の未完了タスク全体 (check 由来に限定しない)。
    `human_decision` / `human_action` / `done` と滞留通知自身は候補にしない。 -/
def isCandidate (t : TaskRecord) : Bool :=
  match t.lane with
  | .todo => !t.isStagnationNotice
  | .doing => !t.isStagnationNotice
  | .worker => !t.isStagnationNotice
  | .humanDecision => false
  | .humanAction => false
  | .done => false

/-- 候補 1 件の age 基準。`updated_at` は使わない。
    - `todo`: `tasks.created_at`
    - `doing`: `claimed_at` が非空なら `claimed_at`、空なら `tasks.created_at`
    - `worker`: `tasks.created_at` -/
def effectiveAge (t : TaskRecord) : Nat :=
  match t.lane with
  | .doing => t.claimedAgeSeconds.getD t.createdAgeSeconds
  | _ => t.createdAgeSeconds

/-- 「閾値を超えた」は厳密な超過。境界 (age = threshold) では滞留とみなさない。 -/
def isTaskStagnated (cfg : Config) (t : TaskRecord) : Bool :=
  if isCandidate t then
    match laneThreshold cfg t.lane with
    | none => false
    | some th => th < effectiveAge t
  else
    false

/-- 滞留中のタスク ID 一覧。 -/
def stagnatedIds (cfg : Config) (tasks : List TaskRecord) : List Nat :=
  (tasks.filter (isTaskStagnated cfg)).map (fun t => t.taskId)

/-- 直近に done になった通知からの経過が `renotifySeconds` 未満なら抑止窓の内側。
    経過 = 間隔ちょうどは再起票する (実装は elapsed < renotifySeconds で抑止)。
    none は done 通知が無い (または時刻が読めない) 状態で、抑止しない。 -/
def withinRenotify (cfg : Config) : Option Nat → Bool
  | none => false
  | some elapsed => elapsed < cfg.renotifySeconds

/-- 現在の滞留集合に、直近 done 通知に含まれていないタスク ID が 1 件でもあるか。 -/
def hasNewStagnatedId (currentIds prevIds : List Nat) : Bool :=
  currentIds.any (fun tid => !prevIds.contains tid)

/-- 滞留タスクの有無、未完了通知の有無、直近 done 通知からの経過、
    前回通知に含まれない新規滞留 ID の有無から 1 tick の行動を決める。
    無効設定では何もしない。未完了の通知があれば更新を優先する。
    新規滞留 ID が 1 件でもあれば、再通知間隔内でも新規起票する。 -/
def decide (cfg : Config) (hasStagnated : Bool) (hasOpenNotice : Bool)
    (sinceDone : Option Nat) (hasNewId : Bool) : Action :=
  if !cfg.enabled then
    .none
  else if !hasStagnated then
    .none
  else if hasOpenNotice then
    .update
  else if hasNewId then
    .create
  else if withinRenotify cfg sinceDone then
    .suppress
  else
    .create

/-- タスク一覧と直近 done 履歴から決定する全経路。 -/
def decideFromTasks (cfg : Config) (tasks : List TaskRecord) (hasOpenNotice : Bool)
    (sinceDone : Option Nat) (prevNotifiedIds : List Nat) : Action :=
  let curr := stagnatedIds cfg tasks
  decide cfg (!curr.isEmpty) hasOpenNotice sinceDone (hasNewStagnatedId curr prevNotifiedIds)

/-- 無効設定では、滞留タスクがあっても何もしない。 -/
theorem disabled_no_action (cfg : Config) (hasStag hasOpen hasNew : Bool)
    (sinceDone : Option Nat) (h : cfg.enabled = false) :
    decide cfg hasStag hasOpen sinceDone hasNew = .none := by
  simp [decide, h]

/-- 滞留タスクが無ければ何もしない。 -/
theorem no_stagnated_no_action (cfg : Config) (hasOpen hasNew : Bool) (sinceDone : Option Nat) :
    decide cfg false hasOpen sinceDone hasNew = .none := by
  cases h : cfg.enabled <;> simp [decide, h]

/-- 閾値以内 (境界を含む) ではそのタスクは滞留にならない。 -/
theorem within_lane_threshold_not_stagnated (cfg : Config) (t : TaskRecord) (th : Nat)
    (hTh : laneThreshold cfg t.lane = some th)
    (hAge : effectiveAge t ≤ th) :
    isTaskStagnated cfg t = false := by
  have hNotLt : ¬ (th < effectiveAge t) := Nat.not_lt.mpr hAge
  cases hCand : isCandidate t <;> simp [isTaskStagnated, hCand, hTh, hNotLt]

/-- 人待ちレーン (`humanDecision` / `humanAction`) と `done` は候補にならない。 -/
theorem waiting_and_done_lanes_not_candidate (t : TaskRecord)
    (hLane : t.lane = .humanDecision ∨ t.lane = .humanAction ∨ t.lane = .done) :
    isCandidate t = false := by
  rcases hLane with h | h | h <;> simp [isCandidate, h]

/-- 滞留通知自身はどのレーンでも候補にならない。 -/
theorem stagnation_notice_is_not_candidate (t : TaskRecord) (h : t.isStagnationNotice = true) :
    isCandidate t = false := by
  cases hLane : t.lane <;> simp [isCandidate, hLane, h]

/-- `effectiveAge` は `updated_at` (`updatedAgeSeconds`) の更新に影響されない。 -/
theorem effectiveAge_ignores_updated_at (t : TaskRecord) (newUpdated : Nat) :
    effectiveAge { t with updatedAgeSeconds := newUpdated } = effectiveAge t := by
  cases t.lane <;> rfl

/-- `doing` は `claimed_at` が非空なら `claimed_at` を基準にする。 -/
theorem doing_with_claim_uses_claimed_at (t : TaskRecord) (c : Nat)
    (hLane : t.lane = .doing) (hClaim : t.claimedAgeSeconds = some c) :
    effectiveAge t = c := by
  simp [effectiveAge, hLane, hClaim]

/-- `doing` は `claimed_at` が空なら `created_at` を基準にする。 -/
theorem doing_without_claim_uses_created_at (t : TaskRecord)
    (hLane : t.lane = .doing) (hClaim : t.claimedAgeSeconds = none) :
    effectiveAge t = t.createdAgeSeconds := by
  simp [effectiveAge, hLane, hClaim]

/-- `todo` / `worker` は常に `created_at` を基準にする。 -/
theorem todo_or_worker_uses_created_at (t : TaskRecord)
    (hLane : t.lane = .todo ∨ t.lane = .worker) :
    effectiveAge t = t.createdAgeSeconds := by
  rcases hLane with h | h <;> simp [effectiveAge, h]

/-- 未完了の通知があれば、再通知間隔や新規 ID の有無によらず更新になる。 -/
theorem open_notice_updates_within_interval (cfg : Config) (sinceDone : Option Nat) (hasNew : Bool)
    (hEnabled : cfg.enabled = true) :
    decide cfg true true sinceDone hasNew = .update := by
  simp [decide, hEnabled]

/-- 新規の滞留 ID が 1 件でもあれば、再通知間隔内でも抑止せず起票する。 -/
theorem new_id_creates_within_interval (cfg : Config) (elapsed : Nat)
    (hEnabled : cfg.enabled = true) :
    decide cfg true false (some elapsed) true = .create := by
  simp [decide, hEnabled]

/-- 滞留集合が前回通知に含まれるときだけ、間隔未満なら抑止する。 -/
theorem subset_within_interval_suppresses (cfg : Config) (elapsed : Nat)
    (hEnabled : cfg.enabled = true)
    (hSince : elapsed < cfg.renotifySeconds) :
    decide cfg true false (some elapsed) false = .suppress := by
  simp [decide, hEnabled, withinRenotify, hSince]

/-- 抑止中は起票しない。 -/
theorem subset_within_interval_no_create (cfg : Config) (elapsed : Nat)
    (hEnabled : cfg.enabled = true)
    (hSince : elapsed < cfg.renotifySeconds) :
    decide cfg true false (some elapsed) false ≠ .create := by
  rw [subset_within_interval_suppresses cfg elapsed hEnabled hSince]
  simp

/-- 間隔ちょうど以降は前回と同じ集合でも再起票する。 -/
theorem done_after_interval_creates (cfg : Config) (elapsed : Nat)
    (hEnabled : cfg.enabled = true)
    (hSince : cfg.renotifySeconds ≤ elapsed) :
    decide cfg true false (some elapsed) false = .create := by
  have hnot : withinRenotify cfg (some elapsed) = false := by
    simp [withinRenotify, Nat.not_lt.mpr hSince]
  simp [decide, hEnabled, hnot]

/-- done 通知が無い (または読めない) ときは抑止せず起票する。 -/
theorem no_done_history_creates (cfg : Config) (hasNew : Bool)
    (hEnabled : cfg.enabled = true) :
    decide cfg true false none hasNew = .create := by
  cases hasNew <;> simp [decide, hEnabled, withinRenotify]

/-- 例: `activeThresholdSeconds` の分離。`todo` が 7200 秒以下でも `doing` が 300 秒超過なら起票する。 -/
example :
    decideFromTasks
      { enabled := true, thresholdSeconds := 7200, activeThresholdSeconds := 300, renotifySeconds := 600 }
      [
        { taskId := 1, lane := .todo, isStagnationNotice := false, createdAgeSeconds := 1000, claimedAgeSeconds := none, updatedAgeSeconds := 1000 },
        { taskId := 2, lane := .doing, isStagnationNotice := false, createdAgeSeconds := 5000, claimedAgeSeconds := some 301, updatedAgeSeconds := 1 }
      ]
      false none [] = .create := by
  decide

/-- 例: `renotifySeconds` の間隔内でも新規 ID があれば起票し、既存集合のみなら抑止する。 -/
example :
    decideFromTasks
      { enabled := true, thresholdSeconds := 7200, activeThresholdSeconds := 300, renotifySeconds := 600 }
      [
        { taskId := 1, lane := .todo, isStagnationNotice := false, createdAgeSeconds := 7201, claimedAgeSeconds := none, updatedAgeSeconds := 1 },
        { taskId := 2, lane := .worker, isStagnationNotice := false, createdAgeSeconds := 301, claimedAgeSeconds := none, updatedAgeSeconds := 1 }
      ]
      false (some 599) [1] = .create ∧
    decideFromTasks
      { enabled := true, thresholdSeconds := 7200, activeThresholdSeconds := 300, renotifySeconds := 600 }
      [
        { taskId := 1, lane := .todo, isStagnationNotice := false, createdAgeSeconds := 7201, claimedAgeSeconds := none, updatedAgeSeconds := 1 },
        { taskId := 2, lane := .worker, isStagnationNotice := false, createdAgeSeconds := 301, claimedAgeSeconds := none, updatedAgeSeconds := 1 }
      ]
      false (some 599) [1, 2] = .suppress ∧
    decideFromTasks
      { enabled := true, thresholdSeconds := 7200, activeThresholdSeconds := 300, renotifySeconds := 600 }
      [
        { taskId := 1, lane := .todo, isStagnationNotice := false, createdAgeSeconds := 7201, claimedAgeSeconds := none, updatedAgeSeconds := 1 },
        { taskId := 2, lane := .worker, isStagnationNotice := false, createdAgeSeconds := 301, claimedAgeSeconds := none, updatedAgeSeconds := 1 }
      ]
      false (some 600) [1, 2] = .create := by
  decide

/-- 例: 人待ちレーン (`humanDecision` / `humanAction`) はいくら古くても起票しない。 -/
example :
    decideFromTasks
      { enabled := true, thresholdSeconds := 100, activeThresholdSeconds := 100, renotifySeconds := 100 }
      [
        { taskId := 1, lane := .humanDecision, isStagnationNotice := false, createdAgeSeconds := 99999, claimedAgeSeconds := none, updatedAgeSeconds := 99999 },
        { taskId := 2, lane := .humanAction, isStagnationNotice := false, createdAgeSeconds := 99999, claimedAgeSeconds := none, updatedAgeSeconds := 99999 }
      ]
      false none [] = .none := by
  decide

end TaskStagnation
