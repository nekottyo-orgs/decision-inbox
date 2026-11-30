namespace TaskClaim

-- 依頼の着手 (claim) に関する最小の状態遷移。lane は todo / doing / done だけを扱い、
-- claimedBy / claimedAt は doing の間だけ値を持つ。
inductive Lane where
  | todo
  | doing
  | done
  deriving DecidableEq, Repr

structure Task where
  lane : Lane
  claimedBy : Option String
  claimedAt : Option Nat
  revision : Nat
  deriving DecidableEq, Repr

-- todo のときだけ doing へ移る。worker が空なら断る。既に doing の行は、
-- 同じ worker でも別の worker でも claim できない (二重 claim は失敗する)。
def claim (worker : String) (now : Nat) (task : Task) : Option Task :=
  if task.lane = Lane.todo ∧ worker ≠ "" then
    some { task with lane := Lane.doing, claimedBy := some worker, claimedAt := some now, revision := task.revision + 1 }
  else none

-- doing の claim だけを明示的に解放する。解放すると todo に戻り、claim の欄は空になる。
def release (task : Task) : Option Task :=
  if task.lane = Lane.doing then
    some { task with lane := Lane.todo, claimedBy := none, claimedAt := none, revision := task.revision + 1 }
  else none

-- 完了は claim の有無によらず done へ移り、claim を必ず解除する。
-- 従来フロー (claim せず todo から done) も同じ遷移で扱う。done は終端。
def complete (task : Task) : Option Task :=
  if task.lane ≠ Lane.done then
    some { task with lane := Lane.done, claimedBy := none, claimedAt := none, revision := task.revision + 1 }
  else none

theorem claimOnlyFromTodo (worker : String) (now : Nat) (task : Task)
    (notTodo : task.lane ≠ Lane.todo) :
    claim worker now task = none := by
  simp [claim, notTodo]

theorem emptyWorkerCannotClaim (now : Nat) (task : Task) :
    claim "" now task = none := by
  simp [claim]

theorem claimMovesTodo (worker : String) (now : Nat) (task : Task)
    (todo : task.lane = Lane.todo) (named : worker ≠ "") :
    claim worker now task =
      some { task with lane := Lane.doing, claimedBy := some worker, claimedAt := some now, revision := task.revision + 1 } := by
  simp [claim, todo, named]

theorem claimResultIsDoing (worker : String) (now : Nat) (task claimed : Task)
    (h : claim worker now task = some claimed) :
    claimed.lane = Lane.doing := by
  unfold claim at h
  split at h
  · injection h with same
    rw [← same]
  · simp at h

theorem claimResultRecordsClaim (worker : String) (now : Nat) (task claimed : Task)
    (h : claim worker now task = some claimed) :
    claimed.claimedBy = some worker ∧ claimed.claimedAt = some now := by
  unfold claim at h
  split at h
  · injection h with same
    rw [← same]
    exact ⟨rfl, rfl⟩
  · simp at h

theorem doubleClaimFails (worker : String) (now : Nat) (task claimed : Task)
    (h : claim worker now task = some claimed) :
    claim worker now claimed = none ∧ claim ("other") now claimed = none := by
  have doing := claimResultIsDoing worker now task claimed h
  simp [claim, doing]

theorem releaseOnlyDoing (task : Task) (notDoing : task.lane ≠ Lane.doing) :
    release task = none := by
  simp [release, notDoing]

theorem releaseClearsClaim (task : Task) (doing : task.lane = Lane.doing) :
    release task =
      some { task with lane := Lane.todo, claimedBy := none, claimedAt := none, revision := task.revision + 1 } := by
  simp [release, doing]

theorem releaseResultIsTodo (task released : Task) (h : release task = some released) :
    released.lane = Lane.todo ∧ released.claimedBy = none ∧ released.claimedAt = none := by
  unfold release at h
  split at h
  · injection h with same
    rw [← same]
    exact ⟨rfl, rfl, rfl⟩
  · simp at h

theorem completeClearsClaim (task : Task) (notDone : task.lane ≠ Lane.done) :
    complete task =
      some { task with lane := Lane.done, claimedBy := none, claimedAt := none, revision := task.revision + 1 } := by
  simp [complete, notDone]

theorem completedIsTerminal (worker : String) (now : Nat) (task : Task)
    (done : task.lane = Lane.done) :
    claim worker now task = none ∧ release task = none ∧ complete task = none := by
  simp [claim, release, complete, done]

#guard (do
  let fresh : Task := ⟨.todo, none, none, 0⟩
  guard (claim "" 10 fresh == none)
  let claimed ← claim "worker-a" 10 fresh
  guard (claimed.lane == .doing)
  guard (claimed.claimedBy == some "worker-a")
  guard (claimed.claimedAt == some 10)
  guard (claim "worker-b" 11 claimed == none)
  guard (claim "worker-a" 11 claimed == none)
  let released ← release claimed
  guard (released.lane == .todo)
  guard (released.claimedBy == none)
  guard (released.claimedAt == none)
  let reclaimed ← claim "worker-b" 12 released
  let finished ← complete reclaimed
  guard (finished.lane == .done)
  guard (finished.claimedBy == none)
  guard (finished.claimedAt == none)
  guard (release finished == none)
  guard (complete finished == none)
  some finished) == some { lane := .done, claimedBy := none, claimedAt := none, revision := 4 }

-- claim を使わない従来フロー (todo -> done) も同じ完了遷移で claim の欄を空にする。
#guard (do
  let fresh : Task := ⟨.todo, none, none, 0⟩
  complete fresh) == some { lane := .done, claimedBy := none, claimedAt := none, revision := 1 }

end TaskClaim
