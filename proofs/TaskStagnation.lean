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
  cases t with
  | mk _ lane _ _ _ _ => cases lane <;> rfl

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

/-! ### 文字数上限下の本文予約と done 読み戻しの整合性

通知本文 (`request`) は `TASK_LIMITS['request'] = 1000` 文字以内に収める必要がある。
末尾 (`stagnated_count=` / `open_tasks=`、および省略時の `stagnated_ids_sha256=`) を先に予約し、
残り予算へ完全に収まる `stagnated_task_id=` 行だけを先頭から出力することで、
行の途中切り詰めと末尾欠落を防ぐ。
全件を列挙しきれない場合は全滞留集合の正規化ハッシュ (`stagnated_ids_sha256=`) を末尾に保持し、
実装では衝突耐性を仮定して集合一致 (`sameIdSet`) として扱う。
旧切り詰め本文や破損本文は `.unreadable` として fail-closed (再起票側) に倒す。 -/

/-- `(taskId, lineCost)` 列の総コスト (文字数)。 -/
def totalCost : List (Nat × Nat) → Nat
  | [] => 0
  | (_, c) :: rest => c + totalCost rest

/-- 上限件数 `maxListed` と残り予算 `budget` の範囲で、先頭から完全に収まる ID 行だけを採用する。
    1 件でも予算に収まらない行に当たったら途中で打ち切り、行の途中切り詰めを起こさない。 -/
def fitListedIds (maxListed : Nat) (budget : Nat) : List (Nat × Nat) → List (Nat × Nat)
  | [] => []
  | (tid, cost) :: rest =>
    if maxListed = 0 then
      []
    else if cost ≤ budget then
      (tid, cost) :: fitListedIds (maxListed - 1) (budget - cost) rest
    else
      []

theorem fitListedIds_totalCost_le (maxListed budget : Nat) (items : List (Nat × Nat)) :
    totalCost (fitListedIds maxListed budget items) ≤ budget := by
  induction items generalizing maxListed budget with
  | nil => simp [fitListedIds, totalCost]
  | cons head tail ih =>
    rcases head with ⟨tid, cost⟩
    by_cases hMax : maxListed = 0
    · simp [fitListedIds, hMax, totalCost]
    · by_cases hCost : cost ≤ budget
      · simp only [fitListedIds, hMax, hCost, ↓reduceIte, totalCost]
        have hSub := ih (maxListed - 1) (budget - cost)
        omega
      · simp [fitListedIds, hMax, hCost, totalCost]

theorem fitListedIds_length_le (maxListed budget : Nat) (items : List (Nat × Nat)) :
    (fitListedIds maxListed budget items).length ≤ maxListed := by
  induction items generalizing maxListed budget with
  | nil => simp [fitListedIds]
  | cons head tail ih =>
    rcases head with ⟨tid, cost⟩
    by_cases hMax : maxListed = 0
    · simp [fitListedIds, hMax]
    · by_cases hCost : cost ≤ budget
      · simp only [fitListedIds, hMax, hCost, ↓reduceIte, List.length_cons]
        have hSub := ih (maxListed - 1) (budget - cost)
        omega
      · simp [fitListedIds, hMax, hCost]

theorem fitListedIds_mem_of_mem (maxListed budget : Nat) (items : List (Nat × Nat))
    (x : Nat) (hx : x ∈ (fitListedIds maxListed budget items).map Prod.fst) :
    x ∈ items.map Prod.fst := by
  induction items generalizing maxListed budget with
  | nil => simp [fitListedIds] at hx
  | cons head tail ih =>
    rcases head with ⟨tid, cost⟩
    by_cases hMax : maxListed = 0
    · simp [fitListedIds, hMax] at hx
    · by_cases hCost : cost ≤ budget
      · simp only [fitListedIds, hMax, hCost, ↓reduceIte, List.map_cons, List.mem_cons] at hx ⊢
        rcases hx with rfl | hTail
        · exact Or.inl rfl
        · exact Or.inr (ih (maxListed - 1) (budget - cost) hTail)
      · simp [fitListedIds, hMax, hCost] at hx

/-- ヘッダと末尾 (`stagnated_count=` / `open_tasks=` 等) を先に予約してから `fitListedIds` で埋めれば、
    全体の長さは必ず `limit` 以下に収まる。 -/
theorem reserved_tail_fits (limit headerLen tailLen maxListed : Nat) (items : List (Nat × Nat))
    (hBase : headerLen + tailLen ≤ limit) :
    headerLen + totalCost (fitListedIds maxListed (limit - (headerLen + tailLen)) items) + tailLen ≤ limit := by
  have hFit := fitListedIds_totalCost_le maxListed (limit - (headerLen + tailLen)) items
  omega

/-- 2 つの ID 列が集合として一致するか (実装の正規化 SHA-256 一致の抽象化)。 -/
def sameIdSet (a b : List Nat) : Bool :=
  a.all (fun x => b.contains x) && b.all (fun x => a.contains x)

/-- 直近 done 通知の `request` を読み戻した抽象結果。
    - `unreadable`: 空・破損・旧切り詰め等で安全に読めない (fail-closed で再起票)
    - `complete listed`: 全件が完全な `stagnated_task_id=` 行 (または旧 `oldest_task_id=`) で得られた
    - `overflow listed fullSet`: 列挙上限または文字数上限により省略が発生し、末尾に全集合ダイジェストを持つ -/
inductive StoredNotice where
  | unreadable
  | complete (listed : List Nat)
  | overflow (listed : List Nat) (fullSet : List Nat)
  deriving DecidableEq, Repr

/-- 滞留アイテム列を上限付き通知表現へ符号化する。 -/
def encodeNotice (maxListed : Nat) (budget : Nat) (items : List (Nat × Nat)) : StoredNotice :=
  if (items.map Prod.fst).length ≤ maxListed && totalCost items ≤ budget then
    .complete (items.map Prod.fst)
  else
    .overflow ((fitListedIds maxListed budget items).map Prod.fst) (items.map Prod.fst)

/-- 直近 done 通知の読み戻し結果から、現在の滞留集合 `curr` に未通知 ID があるか (または安全に抑止できないか) を判定する。 -/
def hasNewFromStored (curr : List Nat) : StoredNotice → Bool
  | .unreadable => true
  | .complete listed =>
    if !listed.isEmpty && curr.all (fun tid => listed.contains tid) then false else true
  | .overflow listed fullSet =>
    if sameIdSet curr fullSet then
      false
    else if !listed.isEmpty && curr.all (fun tid => listed.contains tid) then
      false
    else
      true

private theorem all_contains_self (xs : List Nat) :
    xs.all (fun x => xs.contains x) = true := by
  simp

private theorem sameIdSet_refl (xs : List Nat) :
    sameIdSet xs xs = true := by
  simp [sameIdSet]

/-- 同じ滞留集合に対しては、件数や文字数上限による省略の有無によらず未通知 ID なしと判定する。
    これにより 17 件以上の実 UUID や 21 件以上の滞留でも再通知ループを起こさない。 -/
theorem encodeNotice_same_set_no_new (maxListed budget : Nat) (items : List (Nat × Nat))
    (hNonEmpty : items ≠ []) :
    hasNewFromStored (items.map Prod.fst) (encodeNotice maxListed budget items) = false := by
  unfold encodeNotice
  split
  · have hNotEmpty : (items.map Prod.fst).isEmpty = false := by
      cases items with
      | nil => contradiction
      | cons _ _ => rfl
    simp only [hasNewFromStored, hNotEmpty, Bool.not_false, Bool.true_and, all_contains_self, ↓reduceIte]
  · simp only [hasNewFromStored, sameIdSet_refl, ↓reduceIte]

/-- 同じ滞留集合が続く限り、件数や上限超過によらず `renotifySeconds` 未満は抑止される。 -/
theorem encodeNotice_same_set_suppresses_within_interval (cfg : Config) (elapsed : Nat)
    (maxListed budget : Nat) (items : List (Nat × Nat))
    (hEnabled : cfg.enabled = true)
    (hSince : elapsed < cfg.renotifySeconds)
    (hNonEmpty : items ≠ []) :
    decide cfg true false (some elapsed)
      (hasNewFromStored (items.map Prod.fst) (encodeNotice maxListed budget items)) = .suppress := by
  rw [encodeNotice_same_set_no_new maxListed budget items hNonEmpty]
  exact subset_within_interval_suppresses cfg elapsed hEnabled hSince

private theorem all_contains_false_of_not_mem (curr target : List Nat)
    (x : Nat) (hxCurr : x ∈ curr) (hxNot : x ∉ target) :
    curr.all (fun tid => target.contains tid) = false := by
  cases h : curr.all (fun tid => target.contains tid) with
  | false => rfl
  | true =>
    have hMem : target.contains x = true := (List.all_eq_true.mp h) x hxCurr
    exact False.elim (hxNot (List.contains_iff_mem.mp hMem))

/-- 現在の滞留集合に前回通知に含まれない新規 ID が 1 件でもあれば、
    省略・上限超過があっても必ず `hasNewFromStored = true` となり誤抑止しない (健全性 / fail-closed)。 -/
theorem encodeNotice_new_id_not_suppressed (maxListed budget : Nat)
    (curr : List Nat) (prevItems : List (Nat × Nat))
    (x : Nat) (hxCurr : x ∈ curr) (hxNotPrev : x ∉ prevItems.map Prod.fst) :
    hasNewFromStored curr (encodeNotice maxListed budget prevItems) = true := by
  have hAllPrevFalse := all_contains_false_of_not_mem curr (prevItems.map Prod.fst) x hxCurr hxNotPrev
  unfold encodeNotice
  split
  · simp only [hasNewFromStored, hAllPrevFalse, Bool.and_false, Bool.false_eq_true, ↓reduceIte]
  · have hSameFalse : sameIdSet curr (prevItems.map Prod.fst) = false := by
      simp only [sameIdSet, hAllPrevFalse, Bool.false_and]
    have hNotInListed : x ∉ (fitListedIds maxListed budget prevItems).map Prod.fst :=
      fun hIn => hxNotPrev (fitListedIds_mem_of_mem maxListed budget prevItems x hIn)
    have hAllListedFalse :=
      all_contains_false_of_not_mem curr ((fitListedIds maxListed budget prevItems).map Prod.fst) x hxCurr hNotInListed
    simp only [hasNewFromStored, hSameFalse, hAllListedFalse, Bool.and_false, Bool.false_eq_true, ↓reduceIte]

/-- 新規滞留 ID が 1 件でも増えれば、省略された done 通知直後であっても `renotifySeconds` 内に再起票する。 -/
theorem encodeNotice_new_id_creates_within_interval (cfg : Config) (elapsed : Nat)
    (maxListed budget : Nat) (curr : List Nat) (prevItems : List (Nat × Nat))
    (hEnabled : cfg.enabled = true)
    (x : Nat) (hxCurr : x ∈ curr) (hxNotPrev : x ∉ prevItems.map Prod.fst) :
    decide cfg true false (some elapsed)
      (hasNewFromStored curr (encodeNotice maxListed budget prevItems)) = .create := by
  rw [encodeNotice_new_id_not_suppressed maxListed budget curr prevItems x hxCurr hxNotPrev]
  exact new_id_creates_within_interval cfg elapsed hEnabled

/-- 旧切り詰め本文や破損本文 (`.unreadable`) は決して誤抑止せず再起票する。 -/
theorem unreadable_done_notice_creates (cfg : Config) (elapsed : Nat) (curr : List Nat)
    (hEnabled : cfg.enabled = true) :
    decide cfg true false (some elapsed) (hasNewFromStored curr .unreadable) = .create := by
  simp [hasNewFromStored, decide, hEnabled]

/-- 現在の滞留集合が明示列挙済み ID の部分集合であれば、`overflow` 通知後も抑止する。 -/
theorem subset_of_listed_no_new (curr listed fullSet : List Nat)
    (hListedNonEmpty : listed ≠ [])
    (hSub : ∀ x, x ∈ curr → x ∈ listed) :
    hasNewFromStored curr (.overflow listed fullSet) = false := by
  have hNotEmpty : listed.isEmpty = false := by
    cases listed with
    | nil => contradiction
    | cons _ _ => rfl
  have hAll : curr.all (fun tid => listed.contains tid) = true := by
    rw [List.all_eq_true]
    intro x hx
    exact List.contains_iff_mem.mpr (hSub x hx)
  cases hSame : sameIdSet curr fullSet
  · simp only [hasNewFromStored, hSame, hNotEmpty, hAll, Bool.not_false, Bool.true_and, Bool.false_eq_true, ↓reduceIte]
  · simp only [hasNewFromStored, hSame, ↓reduceIte]

/-- 例: 17 件の 32 文字 UUID (各行 51 文字、予算 743 文字 → 14 件列挙 + ハッシュ) でも
    同一集合は抑止され、18 件目の新規追加は即再起票される。 -/
example :
    let items := (List.range 17).map (fun i => (i, 51))
    let stored := encodeNotice 20 743 items
    (fitListedIds 20 743 items).length = 14 ∧
    totalCost (fitListedIds 20 743 items) = 714 ∧
    hasNewFromStored (List.range 17) stored = false ∧
    hasNewFromStored (List.range 18) stored = true ∧
    hasNewFromStored (List.range 10) stored = false ∧
    hasNewFromStored [99] .unreadable = true := by
  decide

end TaskStagnation
