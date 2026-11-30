namespace TaskStagnation

/-- tick が行う滞留検出の結果。既存の通知タスクがあれば起票せず更新する。 -/
inductive Action where
  | none
  | create
  | update
  deriving DecidableEq, Repr

structure Config where
  enabled : Bool
  thresholdSeconds : Nat
  deriving DecidableEq, Repr

/-- 「閾値を超えた」は厳密な超過。境界 (age = threshold) では起票しない。 -/
def isExceeded (cfg : Config) (age : Nat) : Bool := cfg.thresholdSeconds < age

/-- 候補 (check 由来の todo タスク) の最古 age と、未完了の通知タスクの有無から
    1 tick の行動を決める。無効設定では候補を読まずに何もしない。 -/
def decide (cfg : Config) (oldestAge : Option Nat) (hasOpenNotice : Bool) : Action :=
  if !cfg.enabled then
    .none
  else
    match oldestAge with
    | none => .none
    | some age =>
        if isExceeded cfg age then
          if hasOpenNotice then .update else .create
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
    (h : cfg.enabled = false) :
    decide cfg age noticeOpen = .none := by
  simp [decide, h]

/-- 候補が無ければ何もしない。 -/
theorem no_candidates_no_action (cfg : Config) (noticeOpen : Bool) :
    decide cfg none noticeOpen = .none := by
  cases h : cfg.enabled <;> simp [decide, h]

/-- 閾値以内 (境界を含む) では何もしない。 -/
theorem within_threshold_no_action (cfg : Config) (age : Nat) (noticeOpen : Bool)
    (h : age ≤ cfg.thresholdSeconds) :
    decide cfg (some age) noticeOpen = .none := by
  have hnot : isExceeded cfg age = false := by
    simp [isExceeded, Nat.not_lt.mpr h]
  cases hEnabled : cfg.enabled <;> simp [decide, hEnabled, hnot]

/-- 閾値を超え、未完了の通知が無ければ 1 件起票する。 -/
theorem exceeded_without_notice_creates (cfg : Config) (age : Nat)
    (hEnabled : cfg.enabled = true) (h : cfg.thresholdSeconds < age) :
    decide cfg (some age) false = .create := by
  simp [decide, hEnabled, isExceeded, h]

/-- 閾値を超え、未完了の通知があれば起票せず更新する。 -/
theorem exceeded_with_notice_updates (cfg : Config) (age : Nat)
    (hEnabled : cfg.enabled = true) (h : cfg.thresholdSeconds < age) :
    decide cfg (some age) true = .update := by
  simp [decide, hEnabled, isExceeded, h]

/-- 回復 (候補 age が閾値以下) したら、通知の有無によらず起票しない。 -/
theorem recovery_no_create (cfg : Config) (age : Nat) (noticeOpen : Bool)
    (h : age ≤ cfg.thresholdSeconds) :
    decide cfg (some age) noticeOpen ≠ .create := by
  rw [within_threshold_no_action cfg age noticeOpen h]
  simp

/-- 起票した次の tick でも同じ候補が閾値超過なら、二件目は起票せず更新になる。 -/
theorem repeated_detection_does_not_create_second (cfg : Config) (age : Nat)
    (hEnabled : cfg.enabled = true) (h : cfg.thresholdSeconds < age) :
    decide cfg (some age) false = .create ∧ decide cfg (some age) true = .update := by
  exact ⟨exceeded_without_notice_creates cfg age hEnabled h,
         exceeded_with_notice_updates cfg age hEnabled h⟩

/-- 最古 age は候補の最大 age になる。 -/
theorem oldestCandidateAge_example : oldestCandidateAge [1, 100, 50] = some 100 := by decide

/-- 例: candidateAges から oldestCandidateAge、decide までの全経路。 -/
example :
    decide ⟨true, 7200⟩
      (oldestCandidateAge (candidateAges [
        { inTodo := true, kind := .event, ageSeconds := 7201 },
        { inTodo := true, kind := .fault, ageSeconds := 10 }
      ])) false = .create := by
  decide

/-- 滞留通知は候補ではない。 -/
theorem stagnation_notice_is_not_candidate :
    candidateAges [{ inTodo := true, kind := .stagnation, ageSeconds := 9999 }] = [] := rfl

/-- 滞留通知だけがある状態では、いくら古くても滞留検出は何もしない。 -/
theorem stagnation_only_never_fires (cfg : Config) (noticeOpen : Bool) :
    decide cfg (oldestCandidateAge (candidateAges [{ inTodo := true, kind := .stagnation, ageSeconds := 9999 }])) noticeOpen = .none := by
  have hnone : oldestCandidateAge (candidateAges [{ inTodo := true, kind := .stagnation, ageSeconds := 9999 }]) = none := by
    simp [oldestCandidateAge, candidateAges]
  rw [hnone]
  exact no_candidates_no_action cfg noticeOpen

/-- 例: 有効・閾値 7200・候補 age 7200 は起票しない。 -/
example : decide ⟨true, 7200⟩ (some 7200) false = .none := by
  apply within_threshold_no_action
  simp

/-- 例: 有効・閾値 7200・候補 age 7201 は起票する。 -/
example : decide ⟨true, 7200⟩ (some 7201) false = .create := by
  apply exceeded_without_notice_creates <;> simp

/-- 例: 無効なら age 7201 でも何もしない。 -/
example : decide ⟨false, 7200⟩ (some 7201) false = .none := by
  apply disabled_no_action
  simp

end TaskStagnation
