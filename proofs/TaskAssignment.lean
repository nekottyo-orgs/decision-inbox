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
    (snapshot : Option CompletionSnapshot := none) : Option Task :=
  let nextClaimedBy := if replacement.lane = "doing" then current.claimedBy else none
  let nextClaimedAt := if replacement.lane = "doing" then current.claimedAt else none
  if current.assignment = expected ∧ (scope = none ∨ scope = some current.scope) ∧
      (snapshot = none ∨ (snapshot = some (completionSnapshot current) ∧
        (replacement.lane ≠ "done" ∨ current.decisionId = none ∨ current.decisionSettled = true))) then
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
