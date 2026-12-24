/-
控えを新しい順に `keep` 個だけ残す処理。
`others` は、今回の控えを除いた既存の控えを新しい順に並べたもの。
-/

namespace BackupRotation

/-- 控えの作成に成功したときに残す物。`created` は今回の控え。 -/
def kept (keep : Nat) (created : Nat) (others : List Nat) : List Nat :=
  created :: others.take (keep - 1)

/-- 消す物。 -/
def removed (keep : Nat) (others : List Nat) : List Nat :=
  others.drop (keep - 1)

/-- `created = none` は控えの失敗。失敗した回は何も消さない。 -/
def after (keep : Nat) (created : Option Nat) (others : List Nat) : List Nat :=
  match created with
  | none => others
  | some new => kept keep new others

theorem failure_removes_nothing (keep : Nat) (others : List Nat) :
    after keep none others = others := rfl

theorem created_is_kept (keep created : Nat) (others : List Nat) :
    created ∈ kept keep created others := by
  simp [kept]

theorem at_most_keep (keep created : Nat) (others : List Nat) (h : 1 ≤ keep) :
    (kept keep created others).length ≤ keep := by
  simp only [kept, List.length_cons, List.length_take]
  omega

/-- 既存の控えは、残すか消すかのどちらか。並び順の新しい側が残る。 -/
theorem kept_then_removed (keep : Nat) (others : List Nat) :
    others.take (keep - 1) ++ removed keep others = others := by
  simp [removed]

#guard after 3 (some 9) [8, 7, 6, 5] = [9, 8, 7]
#guard removed 3 [8, 7, 6, 5] = [6, 5]

end BackupRotation
