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

/-- 候補 (check 由来の todo タスク) の最古 age、未完了の通知タスクの有無、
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

structure TaskRecord where
  inTodo : Bool
  kind : Kind
  ageSeconds : Nat
  deriving DecidableEq, Repr

/-- 滞留検出の候補は check 由来の todo タスク (event / fault)。
    滞留通知そのもの (stagnation) は候補にしない。 -/
def candidateAges (tasks : List TaskRecord) : List Nat :=
  (tasks.filter (fun t => t.inTodo && t.kind != .stagnation)).map (fun t => t.ageSeconds)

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
        { inTodo := true, kind := .event, ageSeconds := 7201 },
        { inTodo := true, kind := .fault, ageSeconds := 10 }
      ])) false none = .create := by
  decide

/-- 滞留通知は候補ではない。 -/
theorem stagnation_notice_is_not_candidate :
    candidateAges [{ inTodo := true, kind := .stagnation, ageSeconds := 9999 }] = [] := rfl

/-- 滞留通知だけがある状態では、いくら古くても滞留検出は何もしない。 -/
theorem stagnation_only_never_fires (cfg : Config) (noticeOpen : Bool) (sinceDone : Option Nat) :
    decide cfg
      (oldestCandidateAge (candidateAges [{ inTodo := true, kind := .stagnation, ageSeconds := 9999 }]))
      noticeOpen sinceDone = .none := by
  have hnone : oldestCandidateAge (candidateAges [{ inTodo := true, kind := .stagnation, ageSeconds := 9999 }]) = none := by
    simp [oldestCandidateAge, candidateAges]
  rw [hnone]
  exact no_candidates_no_action cfg noticeOpen sinceDone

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
