/-!
送信記録 (`send_log`) と完了確認 (`completion_checks`) の書き込み。
どちらもキーごとに 1 件を持ち、違いはキーが一致して内容が違うときの扱いだけ。
送信記録は競合として拒否し (追記専用)、完了確認はそのキーの行を置き換える。
-/
namespace RecordLedger

variable {K V : Type} [DecidableEq K]

inductive Outcome where
  | added
  | unchanged
  | conflict
  deriving DecidableEq

def get (k : K) : List (K × V) → Option V
  | [] => none
  | (k', v) :: rest => if k' = k then some v else get k rest

/-- 送信記録の書き込み。 -/
def record [DecidableEq V] (k : K) (v : V) (l : List (K × V)) : List (K × V) × Outcome :=
  match get k l with
  | none => (l ++ [(k, v)], .added)
  | some w => (l, if w = v then .unchanged else .conflict)

/-- 完了確認の書き込み。 -/
def replace (k : K) (v : V) (l : List (K × V)) : List (K × V) :=
  match get k l with
  | none => l ++ [(k, v)]
  | some _ => l.map fun e => if e.1 = k then (k, v) else e

theorem get_append (k k' : K) (v : V) (l : List (K × V)) :
    get k' (l ++ [(k, v)]) = match get k' l with
      | some w => some w
      | none => if k = k' then some v else none := by
  induction l with
  | nil => rfl
  | cons e rest ih =>
    obtain ⟨a, b⟩ := e
    by_cases h : a = k' <;> simp [get, h, ih]

theorem get_none_not_mem (k : K) (l : List (K × V)) (h : get k l = none) :
    k ∉ l.map Prod.fst := by
  induction l with
  | nil => simp
  | cons e rest ih =>
    obtain ⟨a, b⟩ := e
    by_cases ha : a = k
    · simp [get, ha] at h
    · simp [get, ha] at h
      simpa [Ne.symm ha] using ih h

/-- 追記専用: 送信記録は既存の行を書き換えず消さない。 -/
theorem recordAppendOnly [DecidableEq V] (k : K) (v : V) (l : List (K × V)) : l <+: (record k v l).1 := by
  unfold record
  split <;> simp

/-- 同じ内容の再送は何も足さない。 -/
theorem recordIdempotent [DecidableEq V] (k : K) (v : V) (l : List (K × V)) :
    (record k v (record k v l).1).1 = (record k v l).1 := by
  cases h : get k l <;> simp [record, h, get_append]

/-- 同じキーで内容が違う入力は拒否し、何も変えない。 -/
theorem recordConflictKeeps [DecidableEq V] (k : K) (v w : V) (l : List (K × V))
    (h : get k l = some w) (ne : w ≠ v) : record k v l = (l, .conflict) := by
  simp [record, h, ne]

theorem recordKeepsKeysUnique [DecidableEq V] (k : K) (v : V) (l : List (K × V))
    (unique : (l.map Prod.fst).Nodup) : ((record k v l).1.map Prod.fst).Nodup := by
  unfold record
  split
  · rename_i h
    have := get_none_not_mem k l h
    rw [List.map_append, List.nodup_append]
    refine ⟨unique, by simp, ?_⟩
    intro a ha b hb
    simp at hb
    subst hb
    intro eq
    exact this (eq ▸ ha)
  · exact unique

theorem get_map_other (k k' : K) (v : V) (l : List (K × V)) (ne : k' ≠ k) :
    get k' (l.map fun e => if e.1 = k then (k, v) else e) = get k' l := by
  induction l with
  | nil => rfl
  | cons e rest ih =>
    obtain ⟨a, b⟩ := e
    by_cases ha : a = k
    · subst ha
      simp [get, Ne.symm ne, ih]
    · simp [get, ha, ih]

theorem get_map_same (k : K) (v w : V) (l : List (K × V)) (h : get k l = some w) :
    get k (l.map fun e => if e.1 = k then (k, v) else e) = some v := by
  induction l with
  | nil => simp [get] at h
  | cons e rest ih =>
    obtain ⟨a, b⟩ := e
    by_cases ha : a = k
    · simp [get, ha]
    · simp [get, ha] at h
      simp [get, ha, ih h]

theorem replaceStores (k : K) (v : V) (l : List (K × V)) : get k (replace k v l) = some v := by
  unfold replace
  split
  · rename_i h
    simp [get_append, h]
  · rename_i w h
    exact get_map_same k v w l h

/-- 完了確認の置き換えは他のキー (別の msg や対象) の記録を変えない。 -/
theorem replaceKeepsOthers (k k' : K) (v : V) (l : List (K × V)) (ne : k' ≠ k) :
    get k' (replace k v l) = get k' l := by
  unfold replace
  split
  · rw [get_append]
    cases get k' l <;> simp [Ne.symm ne]
  · exact get_map_other k k' v l ne

theorem replaceKeepsKeysUnique (k : K) (v : V) (l : List (K × V))
    (unique : (l.map Prod.fst).Nodup) : ((replace k v l).map Prod.fst).Nodup := by
  unfold replace
  split
  · rename_i h
    have := get_none_not_mem k l h
    rw [List.map_append, List.nodup_append]
    refine ⟨unique, by simp, ?_⟩
    intro a ha b hb
    simp at hb
    subst hb
    intro eq
    exact this (eq ▸ ha)
  · have keys : (l.map fun e => if e.1 = k then (k, v) else e).map Prod.fst = l.map Prod.fst := by
      rw [List.map_map]
      apply List.map_congr_left
      intro e _
      by_cases h : e.1 = k <;> simp [h]
    rw [keys]
    exact unique

#guard (record 1 "a" ([] : List (Nat × String))).2 = .added
#guard (record 1 "a" [(1, "a")]).2 = .unchanged
#guard (record 1 "b" [(1, "a")]).2 = .conflict
#guard replace 1 "b" [(1, "a"), (2, "c")] = [(1, "b"), (2, "c")]

end RecordLedger
