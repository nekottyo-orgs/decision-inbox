/-
TUI で Enter を押したときに保存する候補。
`choice` は人が選んだ候補、`held` は表示中の案件が消えて別の案件へ切り替わった直後であることを表す。
-/

structure Desk where
  choice : Option Nat
  held : Bool

/-- Enter で保存する候補。`none` は保存しない。 -/
def confirm (d : Desk) : Option Nat :=
  if d.held then none else d.choice

/-- 案件を開いた直後。候補は選ばれていない。 -/
def opened : Desk := { choice := none, held := false }

/-- 選ぶまでは、Enter で保存しない。 -/
theorem opened_never_saves : confirm opened = none := rfl

/-- 切り替わった直後は、下書きに選択が残っていても保存しない。 -/
theorem held_never_saves (choice : Option Nat) :
    confirm { choice := choice, held := true } = none := rfl

/-- 保存する候補は、必ず人が選んだもの。 -/
theorem saved_was_chosen (d : Desk) (option : Nat) (h : confirm d = some option) :
    d.choice = some option := by
  cases d with
  | mk choice held =>
    cases held with
    | false => exact h
    | true => cases h

#guard confirm { choice := some 1, held := false } = some 1
