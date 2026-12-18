namespace TaskStagnation

/-- tick が行う滞留検出の結果。既存の通知タスクがあれば起票せず更新する。
    直近の通知が done になり再通知の間隔内なら起票しない。 -/
inductive Action where
  | none
  | create
  | update
  | suppress
  deriving DecidableEq, Repr

structure Config where
  /-- 有効なら候補を読む。 -/
  enabled : Bool
  /-- 滞留とみなす age。再通知の間隔にも同じ値を使う (専用設定は持たない)。 -/
  thresholdSeconds : Nat
  deriving DecidableEq, Repr

/-- 「閾値を超えた」は厳密な超過。境界 (age = threshold) では起票しない。 -/
def isExceeded (cfg : Config) (age : Nat) : Bool := cfg.thresholdSeconds < age

/-- 直近に done になった通知からの経過が再通知の間隔 (thresholdSeconds) 未満なら
    まだ起票しない。経過 = 間隔ちょうどは再起票する (実装は elapsed < threshold で抑止)。
    none は done になった通知が無い状態で、抑止しない。 -/
def withinRenotify (cfg : Config) : Option Nat → Bool
  | none => false
  | some elapsed => elapsed < cfg.thresholdSeconds

/-- 候補 (check 由来の未完了タスク: `lane != done`) の最古 age、未完了の通知タスクの有無、
    直近に done になった通知からの経過から 1 tick の行動を決める。
    無効設定では候補を読まずに何もしない。未完了の通知があれば再通知の間隔より
    「今ある通知を更新する」を優先する。 -/
def decide (cfg : Config) (oldestAge : Option Nat) (hasOpenNotice : Bool)
    (sinceDone : Option Nat) : Action :=
  if !cfg.enabled then
    .none
  else
    match oldestAge with
    | none => .none
    | some age =>
        if isExceeded cfg age then
          if hasOpenNotice then .update
          else if withinRenotify cfg sinceDone then .suppress else .create
        else .none

inductive Kind where
  | event
  | fault
  | stagnation
  deriving DecidableEq, Repr

inductive Lane where
  | todo
  | doing
  | worker
  | humanDecision
  | humanAction
  | done
  deriving DecidableEq, Repr

structure TaskRecord where
  lane : Lane
  kind : Kind
  createdAgeSeconds : Nat
  updatedAgeSeconds : Nat
  deriving DecidableEq, Repr

/-- 候補 1 件の age 基準。
    todo は従来の起票時刻 (`created_at`) からの経過を使い、
    doing / worker 等の他 lane は最終更新時刻 (`updated_at`) からの経過を使う。 -/
def effectiveAge (t : TaskRecord) : Nat :=
  match t.lane with
  | .todo => t.createdAgeSeconds
  | _ => t.updatedAgeSeconds

/-- 滞留検出の候補は check 由来の未完了タスク (`lane != done`, `event` / `fault`)。
    滞留通知そのもの (`stagnation`) は候補にしない。 -/
def candidateAges (tasks : List TaskRecord) : List Nat :=
  (tasks.filter (fun t => t.lane != .done && t.kind != .stagnation)).map effectiveAge

/-- 2 つの age の大きい方。 -/
def maxAge (a b : Nat) : Nat := if a ≤ b then b else a

/-- 候補の最古 age。候補が無ければ none。 -/
def oldestCandidateAge : List Nat → Option Nat
  | [] => none
  | a :: rest =>
      match oldestCandidateAge rest with
      | none => some a
      | some b => some (maxAge a b)

/-- 無効設定では、候補があっても何もしない。 -/
theorem disabled_no_action (cfg : Config) (age : Option Nat) (noticeOpen : Bool)
    (sinceDone : Option Nat) (h : cfg.enabled = false) :
    decide cfg age noticeOpen sinceDone = .none := by
  simp [decide, h]

/-- 候補が無ければ何もしない。 -/
theorem no_candidates_no_action (cfg : Config) (noticeOpen : Bool) (sinceDone : Option Nat) :
    decide cfg none noticeOpen sinceDone = .none := by
  cases h : cfg.enabled <;> simp [decide, h]

/-- 閾値以内 (境界を含む) では何もしない。 -/
theorem within_threshold_no_action (cfg : Config) (age : Nat) (noticeOpen : Bool)
    (sinceDone : Option Nat) (h : age ≤ cfg.thresholdSeconds) :
    decide cfg (some age) noticeOpen sinceDone = .none := by
  have hnot : isExceeded cfg age = false := by
    simp [isExceeded, Nat.not_lt.mpr h]
  cases hEnabled : cfg.enabled <;> simp [decide, hEnabled, hnot]

/-- 閾値を超え、未完了の通知が無く、再通知の間隔も過ぎていれば 1 件起票する。 -/
theorem exceeded_without_notice_creates (cfg : Config) (age : Nat) (sinceDone : Option Nat)
    (hEnabled : cfg.enabled = true) (h : cfg.thresholdSeconds < age)
    (hSince : withinRenotify cfg sinceDone = false) :
    decide cfg (some age) false sinceDone = .create := by
  simp [decide, hEnabled, isExceeded, h, hSince]

/-- 閾値を超え、未完了の通知があれば、再通知の間隔によらず起票せず更新する。 -/
theorem exceeded_with_notice_updates (cfg : Config) (age : Nat) (sinceDone : Option Nat)
    (hEnabled : cfg.enabled = true) (h : cfg.thresholdSeconds < age) :
    decide cfg (some age) true sinceDone = .update := by
  simp [decide, hEnabled, isExceeded, h]

/-- 回復 (候補 age が閾値以下) したら、通知と done 履歴の有無によらず起票しない。 -/
theorem recovery_no_create (cfg : Config) (age : Nat) (noticeOpen : Bool) (sinceDone : Option Nat)
    (h : age ≤ cfg.thresholdSeconds) :
    decide cfg (some age) noticeOpen sinceDone ≠ .create := by
  rw [within_threshold_no_action cfg age noticeOpen sinceDone h]
  simp

/-- 起票した次の tick でも同じ候補が閾値超過なら、二件目は起票せず更新になる。 -/
theorem repeated_detection_does_not_create_second (cfg : Config) (age : Nat)
    (sinceDone : Option Nat) (hEnabled : cfg.enabled = true) (h : cfg.thresholdSeconds < age)
    (hSince : withinRenotify cfg sinceDone = false) :
    decide cfg (some age) false sinceDone = .create ∧
      decide cfg (some age) true sinceDone = .update := by
  exact ⟨exceeded_without_notice_creates cfg age sinceDone hEnabled h hSince,
         exceeded_with_notice_updates cfg age sinceDone hEnabled h⟩

/-- 通知を done にした直後 (経過が間隔未満) は、滞留が続いていても起票しない。 -/
theorem done_within_interval_suppresses (cfg : Config) (age elapsed : Nat)
    (hEnabled : cfg.enabled = true) (h : cfg.thresholdSeconds < age)
    (hSince : elapsed < cfg.thresholdSeconds) :
    decide cfg (some age) false (some elapsed) = .suppress := by
  simp [decide, hEnabled, isExceeded, h, withinRenotify, hSince]

/-- 抑止中は起票しない (create にならない)。 -/
theorem done_within_interval_no_create (cfg : Config) (age elapsed : Nat)
    (hEnabled : cfg.enabled = true) (h : cfg.thresholdSeconds < age)
    (hSince : elapsed < cfg.thresholdSeconds) :
    decide cfg (some age) false (some elapsed) ≠ .create := by
  rw [done_within_interval_suppresses cfg age elapsed hEnabled h hSince]
  simp

/-- 間隔ちょうどから再起票する。done への遷移時刻が基準。 -/
theorem done_after_interval_creates (cfg : Config) (age elapsed : Nat)
    (hEnabled : cfg.enabled = true) (h : cfg.thresholdSeconds < age)
    (hSince : cfg.thresholdSeconds ≤ elapsed) :
    decide cfg (some age) false (some elapsed) = .create := by
  have hnot : withinRenotify cfg (some elapsed) = false := by
    simp [withinRenotify, Nat.not_lt.mpr hSince]
  simp [decide, hEnabled, isExceeded, h, hnot]

/-- 未完了の通知があれば、done 履歴が間隔内でも起票ではなく更新になる。 -/
theorem open_notice_updates_within_interval (cfg : Config) (age elapsed : Nat)
    (hEnabled : cfg.enabled = true) (h : cfg.thresholdSeconds < age)
    (_hSince : elapsed < cfg.thresholdSeconds) :
    decide cfg (some age) true (some elapsed) = .update := by
  simp [decide, hEnabled, isExceeded, h]

/-- 最古 age は候補の最大 age になる。 -/
theorem oldestCandidateAge_example : oldestCandidateAge [1, 100, 50] = some 100 := by decide

/-- 例: candidateAges から oldestCandidateAge、decide までの全経路。 -/
example :
    decide ⟨true, 7200⟩
      (oldestCandidateAge (candidateAges [
        { lane := .todo, kind := .event, createdAgeSeconds := 7201, updatedAgeSeconds := 7201 },
        { lane := .todo, kind := .fault, createdAgeSeconds := 10, updatedAgeSeconds := 10 }
      ])) false none = .create := by
  decide

/-- 滞留通知はどの open lane でも候補ではない。 -/
theorem stagnation_notice_is_not_candidate (lane : Lane) (c u : Nat) :
    candidateAges [{ lane := lane, kind := .stagnation, createdAgeSeconds := c, updatedAgeSeconds := u }] = [] := by
  cases lane <;> rfl

/-- done lane のタスクは event / fault でも候補ではない。 -/
theorem done_task_is_not_candidate (kind : Kind) (c u : Nat) :
    candidateAges [{ lane := .done, kind := kind, createdAgeSeconds := c, updatedAgeSeconds := u }] = [] := by
  cases kind <;> rfl

/-- 滞留通知だけがある状態では、いくら古くても滞留検出は何もしない。 -/
theorem stagnation_only_never_fires (cfg : Config) (noticeOpen : Bool) (sinceDone : Option Nat) :
    decide cfg
      (oldestCandidateAge (candidateAges [
        { lane := .todo, kind := .stagnation, createdAgeSeconds := 9999, updatedAgeSeconds := 9999 }
      ]))
      noticeOpen sinceDone = .none := by
  have hnone : oldestCandidateAge (candidateAges [
      { lane := .todo, kind := .stagnation, createdAgeSeconds := 9999, updatedAgeSeconds := 9999 }
    ]) = none := by
    simp [oldestCandidateAge, candidateAges]
  rw [hnone]
  exact no_candidates_no_action cfg noticeOpen sinceDone

/-- doing / worker は created_at が閾値を超えていても updated_at が閾値以下なら起票しない。 -/
theorem doing_or_worker_active_no_action (cfg : Config) (t : TaskRecord)
    (noticeOpen : Bool) (sinceDone : Option Nat)
    (hLane : t.lane = .doing ∨ t.lane = .worker)
    (hKind : t.kind ≠ .stagnation)
    (hActive : t.updatedAgeSeconds ≤ cfg.thresholdSeconds) :
    decide cfg (oldestCandidateAge (candidateAges [t])) noticeOpen sinceDone = .none := by
  have hEff : effectiveAge t = t.updatedAgeSeconds := by
    rcases hLane with h | h <;> simp [effectiveAge, h]
  have hNotDone : (t.lane != .done) = true := by
    rcases hLane with h | h <;> simp [h]
  have hNotStag : (t.kind != .stagnation) = true := by
    cases hk : t.kind <;> simp_all
  have hAge : oldestCandidateAge (candidateAges [t]) = some t.updatedAgeSeconds := by
    simp [candidateAges, hNotDone, hNotStag, oldestCandidateAge, hEff]
  rw [hAge]
  exact within_threshold_no_action cfg t.updatedAgeSeconds noticeOpen sinceDone hActive

/-- doing / worker で updated_at からの経過が閾値を超え、open 通知も抑止も無ければ起票する。 -/
theorem doing_or_worker_stalled_creates (cfg : Config) (t : TaskRecord)
    (sinceDone : Option Nat)
    (hEnabled : cfg.enabled = true)
    (hLane : t.lane = .doing ∨ t.lane = .worker)
    (hKind : t.kind ≠ .stagnation)
    (hStalled : cfg.thresholdSeconds < t.updatedAgeSeconds)
    (hSince : withinRenotify cfg sinceDone = false) :
    decide cfg (oldestCandidateAge (candidateAges [t])) false sinceDone = .create := by
  have hEff : effectiveAge t = t.updatedAgeSeconds := by
    rcases hLane with h | h <;> simp [effectiveAge, h]
  have hNotDone : (t.lane != .done) = true := by
    rcases hLane with h | h <;> simp [h]
  have hNotStag : (t.kind != .stagnation) = true := by
    cases hk : t.kind <;> simp_all
  have hAge : oldestCandidateAge (candidateAges [t]) = some t.updatedAgeSeconds := by
    simp [candidateAges, hNotDone, hNotStag, oldestCandidateAge, hEff]
  rw [hAge]
  exact exceeded_without_notice_creates cfg t.updatedAgeSeconds sinceDone hEnabled hStalled hSince

/-- 例: 有効・閾値 7200・候補 age 7200 は起票しない。 -/
example : decide ⟨true, 7200⟩ (some 7200) false none = .none := by
  apply within_threshold_no_action
  simp

/-- 例: 有効・閾値 7200・候補 age 7201 は起票する。 -/
example : decide ⟨true, 7200⟩ (some 7201) false none = .create := by
  decide

/-- 例: done の 7199 秒後は起票せず、7200 秒後は起票する。 -/
example : decide ⟨true, 7200⟩ (some 7201) false (some 7199) = .suppress ∧
    decide ⟨true, 7200⟩ (some 7201) false (some 7200) = .create := by
  decide

/-- 例: 無効なら age 7201 でも何もしない。 -/
example : decide ⟨false, 7200⟩ (some 7201) false (some 0) = .none := by
  apply disabled_no_action
  simp

end TaskStagnation
