namespace TaskAssignment

structure Assignment where
  lane : String
  pane : String
  machine : String
  deriving DecidableEq

structure Scope where
  run : String
  request : String
  kind : String
  deriving DecidableEq

structure CompletionSnapshot where
  remaining : String
  decisionId : Option String
  revision : Nat
  deriving DecidableEq

structure Task where
  assignment : Assignment
  scope : Scope
  remaining : String
  decisionId : Option String
  decisionSettled : Bool
  /-- 紐付いた判断が引き渡し済みの一括クローズ判断 (choice が bulk_close で、状態が
      processing / blocked / completed) であること。その判断自身を根拠にする done だけ、
      decisionSettled でなくても書ける (ADR-295 追補 2026-12-11 の一括クローズ経路。
      Store へは reconcile_lane の bulk_decision_id として渡る)。
      判断の choice と状態は Store が同じ transaction で確認する前提で、ここでは事実として持つ。 -/
  decisionBulkClose : Bool := false
  revision : Nat
  claimedBy : Option String := none
  claimedAt : Option Nat := none
  deriving DecidableEq

/-- 意図された不変条件: claim 情報 (claimedBy / claimedAt) は lane = "doing" の間だけ保持する。 -/
def WellFormed (task : Task) : Prop :=
  task.assignment.lane ≠ "doing" → task.claimedBy = none ∧ task.claimedAt = none

def completionSnapshot (task : Task) : CompletionSnapshot :=
  ⟨task.remaining, task.decisionId, task.revision⟩

def reconcile (current : Task) (expected replacement : Assignment) (scope : Option Scope := none)
    (snapshot : Option CompletionSnapshot := none) (bulkDecision : Option String := none) : Option Task :=
  let nextClaimedBy := if replacement.lane = "doing" then current.claimedBy else none
  let nextClaimedAt := if replacement.lane = "doing" then current.claimedAt else none
  if current.assignment = expected ∧ (scope = none ∨ scope = some current.scope) ∧
      (snapshot = none ∨ (snapshot = some (completionSnapshot current) ∧
        (replacement.lane ≠ "done" ∨ current.decisionId = none ∨ current.decisionSettled = true ∨
          (bulkDecision ≠ none ∧ bulkDecision = current.decisionId ∧ current.decisionBulkClose = true)))) then
    if current.assignment = replacement ∧ current.claimedBy = nextClaimedBy ∧ current.claimedAt = nextClaimedAt then
      some current
    else
      some { current with
        assignment := replacement
        claimedBy := nextClaimedBy
        claimedAt := nextClaimedAt
        revision := current.revision + 1 }
  else none

theorem mismatchCannotWrite (current : Task) (expected replacement : Assignment)
    (mismatch : current.assignment ≠ expected) :
    reconcile current expected replacement = none := by
  simp [reconcile, mismatch]

theorem changedScopeCannotWrite (current : Task) (expected replacement : Assignment) (oldScope : Scope)
    (mismatch : oldScope ≠ current.scope) :
    reconcile current expected replacement (some oldScope) = none := by
  simp [reconcile, mismatch]

theorem changedSnapshotCannotWrite (current : Task) (expected replacement : Assignment) (oldSnapshot : CompletionSnapshot)
    (mismatch : oldSnapshot ≠ completionSnapshot current) :
    reconcile current expected replacement (some current.scope) (some oldSnapshot) = none := by
  simp [reconcile, mismatch]

theorem unsettledDecisionCannotWriteDone (current : Task) (expected replacement : Assignment)
    (done : replacement.lane = "done") (linked : current.decisionId ≠ none) (waiting : current.decisionSettled = false) :
    reconcile current expected replacement (some current.scope) (some (completionSnapshot current)) = none := by
  simp [reconcile, done, linked, waiting]

/-- bulk の根拠があっても、根拠の判断と違う判断に紐付く task や、一括クローズ判断でない
    判断に紐付く task は、未処理のまま done に書けない (免除は根拠の判断自身に限る)。 -/
theorem nonBulkUnsettledCannotWriteDone (current : Task) (expected replacement : Assignment)
    (bulkDecision : Option String)
    (_done : replacement.lane = "done") (linked : current.decisionId ≠ none) (waiting : current.decisionSettled = false)
    (noMandate : bulkDecision ≠ current.decisionId ∨ current.decisionBulkClose = false) :
    reconcile current expected replacement (some current.scope) (some (completionSnapshot current)) bulkDecision = none := by
  rcases noMandate with h | h <;> simp [reconcile, _done, linked, waiting, h]

/-- 引き渡し済みの一括クローズ判断自身に紐付く task は、その判断を根拠に done へ書ける。
    判断が完了を待つ間 blocked で残るため、decisionSettled を要求すると根拠の作業が進まない。 -/
theorem bulkMandateCanWriteDone (current : Task) (replacement : Assignment) (decisionId : String)
    (_done : replacement.lane = "done") (linked : current.decisionId = some decisionId)
    (bulk : current.decisionBulkClose = true) :
    (reconcile current current.assignment replacement (some current.scope)
      (some (completionSnapshot current)) (some decisionId)).isSome = true := by
  have hcond : current.assignment = current.assignment ∧
      ((some current.scope) = none ∨ (some current.scope) = some current.scope) ∧
      ((some (completionSnapshot current)) = none ∨
        ((some (completionSnapshot current)) = some (completionSnapshot current) ∧
          (replacement.lane ≠ "done" ∨ current.decisionId = none ∨ current.decisionSettled = true ∨
            ((some decisionId) ≠ none ∧ (some decisionId) = current.decisionId ∧
              current.decisionBulkClose = true)))) :=
    ⟨rfl, Or.inr rfl, Or.inr ⟨rfl, Or.inr (Or.inr (Or.inr ⟨by simp, by rw [linked], bulk⟩))⟩⟩
  unfold reconcile
  rw [ite_eq_left hcond]
  split <;> split <;> rfl

theorem successfulReconcileReplacesOnlyAssignment (current : Task) (expected replacement : Assignment)
    (matched : current.assignment = expected) (changed : current.assignment ≠ replacement) :
    reconcile current expected replacement (some current.scope) =
      some { current with
        assignment := replacement
        claimedBy := if replacement.lane = "doing" then current.claimedBy else none
        claimedAt := if replacement.lane = "doing" then current.claimedAt else none
        revision := current.revision + 1 } := by
  have ne : expected ≠ replacement := matched ▸ changed
  simp [reconcile, matched, ne]

theorem nonDoingReconcileClearsClaim (current next : Task) (expected replacement : Assignment)
    (scope : Option Scope) (snapshot : Option CompletionSnapshot)
    (nonDoing : replacement.lane ≠ "doing")
    (ok : reconcile current expected replacement scope snapshot = some next) :
    next.claimedBy = none ∧ next.claimedAt = none := by
  unfold reconcile at ok
  simp only [nonDoing, ↓reduceIte] at ok
  split at ok
  · split at ok
    · injection ok with h
      subst h
      rename_i hsame
      exact ⟨hsame.2.1, hsame.2.2⟩
    · injection ok with h
      subst h
      exact ⟨rfl, rfl⟩
  · simp at ok

theorem doingReconcilePreservesClaim (current next : Task) (expected replacement : Assignment)
    (scope : Option Scope) (snapshot : Option CompletionSnapshot)
    (isDoing : replacement.lane = "doing")
    (ok : reconcile current expected replacement scope snapshot = some next) :
    next.claimedBy = current.claimedBy ∧ next.claimedAt = current.claimedAt := by
  unfold reconcile at ok
  simp only [isDoing, ↓reduceIte] at ok
  split at ok
  · split at ok
    · injection ok with h
      subst h
      exact ⟨rfl, rfl⟩
    · injection ok with h
      subst h
      exact ⟨rfl, rfl⟩
  · simp at ok

theorem reconcilePreservesWellFormed (current next : Task) (expected replacement : Assignment)
    (scope : Option Scope) (snapshot : Option CompletionSnapshot)
    (ok : reconcile current expected replacement scope snapshot = some next) :
    WellFormed next := by
  intro nonDoing
  by_cases hrep : replacement.lane = "doing"
  · unfold reconcile at ok
    simp only [hrep, ↓reduceIte] at ok
    split at ok
    · split at ok
      · injection ok with h
        subst h
        rename_i hsame
        exact absurd (congrArg Assignment.lane hsame.1 ▸ hrep) nonDoing
      · injection ok with h
        subst h
        exact absurd hrep nonDoing
    · simp at ok
  · exact nonDoingReconcileClearsClaim current next expected replacement scope snapshot hrep ok

theorem identicalAssignmentLeavesRowUnchanged (current : Task) (wf : WellFormed current) :
    reconcile current current.assignment current.assignment (some current.scope) = some current := by
  by_cases hdoing : current.assignment.lane = "doing"
  · simp [reconcile, hdoing]
  · obtain ⟨hby, hat⟩ := wf hdoing
    simp [reconcile, hdoing, hby, hat]

#guard (do
  let claimed : Task := {
    assignment := ⟨"doing", "w1:p2", "ok"⟩
    scope := ⟨"run-1", "", "research"⟩
    remaining := ""
    decisionId := none
    decisionSettled := false
    revision := 1
    claimedBy := some "worker-a"
    claimedAt := some 100
  }
  -- doing -> doing の同値再試行では claim と revision を維持する
  let retryDoing ← reconcile claimed claimed.assignment claimed.assignment (some claimed.scope)
  guard (retryDoing == claimed)
  -- doing -> todo への巻き戻しでは claim を空にする
  let backToTodo ← reconcile claimed claimed.assignment ⟨"todo", "w1:p2", "stopped"⟩ (some claimed.scope)
  guard (backToTodo.assignment.lane == "todo")
  guard (backToTodo.claimedBy == none)
  guard (backToTodo.claimedAt == none)
  guard (backToTodo.revision == 2)
  -- todo -> todo の同値再試行でも claim は空のまま revision を進めない
  let retryTodo ← reconcile backToTodo backToTodo.assignment backToTodo.assignment (some backToTodo.scope)
  guard (retryTodo == backToTodo)
  some true) == some true

end TaskAssignment
