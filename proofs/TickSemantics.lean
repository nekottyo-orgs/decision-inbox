/-!
# tick 意味論 (C5〜C9) の Lean 仕様

`docs/core-boundary.md` の C5 (イベント起票)、C6 (重複抑止)、C7 (fault の蓄積と故障起票)、
C8 (task key / task id の生成)、C9 (tick が起こす lane 遷移) を、既存の
`CheckRunner.lean` / `TaskStagnation.lean` が扱わない範囲を補う形でモデル化する。

モデルは `app.py` の `parse_check_jsonl` / `commit_check_run` / `detect_task_stagnation` の
判断だけを写し、SQL・flock・時計・subprocess は前提として扱う。task id は Nat で表し、
新規 id が既存 id と衝突しないことを仮定する (実装は `uuid.uuid4().hex`)。

前提:
- tick は flock (`run_check_tick` の固定 lockfile) で直列化される。
- 1 check 実行の確定は SQLite の `BEGIN IMMEDIATE` で原子的に行われる。
- task id の一意性は UUID の確率に依存するため、モデルでは新規 id の一意性を仮定する。
- 時刻は単調な自然数で表し、タイムゾーン付き ISO 8601 の比較はモデル外とする。

既存モデルとの関係:
- `CheckRunner.lean` は due 判定、outcome 優先順位、fault counter、20 件上限、
  `hasIncomplete` / `processEvents` を扱う。本ファイルは `processEvents` の入力前提
  (検証済みで dedup_key が重複しない event 列) を C3 側で保証し、tick 全体の合成と
  C8 / C9 を補う。既存モデルを置き換えない。
- `TaskStagnation.lean` は滞留検出の `decide` を扱う。本ファイルは滞留通知の task key と
  lane だけを扱う。
- `CheckRunner.als` は有界モデルで重複抑止・故障カウンタ・名前空間分離を検査する。
  本ファイルは Alloy を置き換えず、tick レベルの合成を Lean で補う。

命題のみ (証明は別途) の項目は `EventEventuallyFiledAcrossTicks`。`def ... : Prop` として置き、
証明の穴は使わない。tick 列の合成 (`TickSequenceUnique`) は
`tickSequenceUnique_holds` で証明する。
-/

namespace TickSemantics

/-! ## C8: event key の形式と dedup_key の導出

`app.py` の `parse_check_jsonl` は、stdout の各行を検証して `(dedup_key, title, body)` を作る。
`CHECK_KEY_RE` の文字クラス (ASCII 英数字、ドット、アンダースコア、スラッシュ、ハイフン) と長さ制約を、ここでは `keyValid` として写す。
key 省略時は `dedup_key = ''`、key ありはその key をそのまま使う。

-/

def isAsciiLetter (c : Char) : Bool :=
  let n := c.toNat
  (65 ≤ n && n ≤ 90) || (97 ≤ n && n ≤ 122)

def isAsciiDigit (c : Char) : Bool :=
  let n := c.toNat
  48 ≤ n && n ≤ 57

/-- `CHECK_KEY_RE` の文字クラス。ASCII 英数字と `.` `_` `/` `-` だけを許す。 -/
def isKeyChar (c : Char) : Bool :=
  isAsciiLetter c || isAsciiDigit c || c = '.' || c = '_' || c = '/' || c = '-'

def keyCharsOk (s : String) : Bool :=
  s.toList.all isKeyChar

/-- event の `key` の妥当性。`CHECK_KEY_RE` の文字クラスと長さ 1〜200 を満たす。 -/
def keyValid (s : String) : Bool :=
  keyCharsOk s && (1 ≤ s.length && s.length ≤ 200)

theorem keyValid_ne_empty (k : String) (h : keyValid k = true) : k ≠ "" := by
  intro hk
  subst hk
  simp [keyValid, keyCharsOk] at h

/-- check の stdout に JSONL で出る 1 行。`key` は任意で、`title` / `body` は必須。 -/
structure Event where
  key : Option String
  title : String
  body : String
  deriving DecidableEq, Repr

/-- key があればその key、省略時は空文字。`commit_check_run` の `dedup_key` に対応する。 -/
def Event.dedupKey (e : Event) : String :=
  e.key.getD ""

/-- event 単体の key 妥当性。key 省略は妥当、key ありは `keyValid` を要求する。 -/
def Event.keyOk (e : Event) : Bool :=
  match e.key with
  | none => true
  | some k => keyValid k

theorem valid_event_dedupKey_empty_iff (e : Event) (hk : Event.keyOk e = true) :
    Event.dedupKey e = "" ↔ e.key = none := by
  cases h : e.key with
  | none => simp [Event.dedupKey, h]
  | some k =>
      have hkv : keyValid k = true := by simpa [Event.keyOk, h] using hk
      have hne := keyValid_ne_empty k hkv
      simp [Event.dedupKey, h, hne]

/-- run の出力から導出した dedup_key 列。 -/
def dedupKeys (evs : List Event) : List String :=
  evs.map Event.dedupKey

/-- 文字列列に重複が無いことの計算版。`List.Nodup` と同値であることを下で示す。 -/
def noDupList : List String → Bool
  | [] => true
  | x :: xs => !(xs.contains x) && noDupList xs

theorem noDupList_iff_nodup (xs : List String) : noDupList xs = true ↔ xs.Nodup := by
  induction xs with
  | nil => simp [noDupList]
  | cons x rest ih =>
      simp only [noDupList]
      rw [Bool.and_eq_true, Bool.not_eq_true', ih, List.nodup_cons]
      constructor
      · rintro ⟨hc, hnd⟩
        refine ⟨?_, hnd⟩
        intro hx
        have hct : rest.contains x = true := (List.contains_iff_mem).mpr hx
        rw [hct] at hc
        exact (by cases hc)
      · rintro ⟨hx, hnd⟩
        refine ⟨?_, hnd⟩
        rw [Bool.eq_false_iff]
        intro hc
        exact hx ((List.contains_iff_mem).mp hc)

/-- 1 run の出力全体の妥当性。全 event の key が妥当で、dedup_key 列に重複が無い。
    `parse_check_jsonl` が `(True, events)` を返す条件に対応する。 -/
def runValid (evs : List Event) : Bool :=
  evs.all Event.keyOk && noDupList (dedupKeys evs)

theorem runValid_iff (evs : List Event) :
    runValid evs = true ↔
      (∀ e ∈ evs, Event.keyOk e = true) ∧ (dedupKeys evs).Nodup := by
  simp [runValid, List.all_eq_true, noDupList_iff_nodup]

theorem valid_run_dedup_keys_nodup (evs : List Event) (h : runValid evs = true) :
    (dedupKeys evs).Nodup :=
  (runValid_iff evs).mp h |>.2

/-- `CheckRunner.processEvents` が前提にする「検証済みで dedup_key が重複しない」入力を、
    `runValid` が保証する。 -/
theorem processEvents_premise (evs : List Event) (h : runValid evs = true) :
    (∀ e ∈ evs, Event.keyOk e = true) ∧ (dedupKeys evs).Nodup :=
  (runValid_iff evs).mp h

/-- key を省略した event の件数。dedup_key が空文字の event を数える。 -/
def keyOmittedCount (evs : List Event) : Nat :=
  (dedupKeys evs).count ""

theorem at_most_one_key_omitted (evs : List Event) (h : runValid evs = true) :
    keyOmittedCount evs ≤ 1 := by
  have hnodup := valid_run_dedup_keys_nodup evs h
  rw [keyOmittedCount, hnodup.count]
  split <;> omega


/-! ## C5/C6/C9: task、open 判定、lane

`tasks.lane != 'done'` を open とし、`(check_name, kind, dedup_key)` ごとの open 件数を
`openCount` で数える。`OpenUnique` が tick レベルの一意性の statement になる。
新規 task の生成規則は `mkEventTask` / `mkFaultTask` / `mkStagnationTask` に集約し、
いずれも lane を `todo` で始める。

-/

/-- `check_tasks.kind`。event / fault / stagnation を区別する。 -/
inductive TaskKind where
  | event
  | fault
  | stagnation
  deriving DecidableEq, Repr

/-- `tasks.lane` のうち tick が関わる値。tick は todo だけを作る。 -/
inductive Lane where
  | todo
  | doing
  | done
  | other
  deriving DecidableEq, Repr

/-- check 由来 task。`tasks` と `check_tasks` の結合行を、tick の判断に必要な列だけに縮約したもの。
    `id` は実装の `tasks.id`、`request` / `updatedAt` は滞留通知の更新を表す。 -/
structure TaskRecord where
  id : Nat
  checkName : String
  kind : TaskKind
  dedupKey : String
  lane : Lane
  request : String
  updatedAt : Nat
  deriving DecidableEq, Repr

/-- 既存 task の lane が tick の前後で変わらないこと。同じ id の task が後にも存在し、lane が一致する。 -/
def LanePreserved (before after : List TaskRecord) : Prop :=
  ∀ t ∈ before, ∃ t' ∈ after, t'.id = t.id ∧ t'.lane = t.lane

theorem LanePreserved.refl (tasks : List TaskRecord) : LanePreserved tasks tasks := by
  intro t ht
  exact ⟨t, ht, rfl, rfl⟩

theorem LanePreserved.prepend (t : TaskRecord) (tasks : List TaskRecord) :
    LanePreserved tasks (t :: tasks) := by
  intro x hx
  exact ⟨x, List.mem_cons_of_mem t hx, rfl, rfl⟩

theorem LanePreserved.trans {a b c : List TaskRecord}
    (h1 : LanePreserved a b) (h2 : LanePreserved b c) : LanePreserved a c := by
  intro t ht
  obtain ⟨t', ht', hid, hlane⟩ := h1 t ht
  obtain ⟨t'', ht'', hid', hlane'⟩ := h2 t' ht'
  exact ⟨t'', ht'', hid'.trans hid, hlane'.trans hlane⟩

/-- `tasks.lane != 'done'`。重複抑止が見る open の定義。 -/
def TaskRecord.isOpen (t : TaskRecord) : Bool :=
  t.lane != .done

def TaskRecord.matches (t : TaskRecord) (chk : String) (kind : TaskKind) (key : String) : Bool :=
  t.checkName == chk && t.kind == kind && t.dedupKey == key

theorem matches_eq_true_iff (t : TaskRecord) (chk : String) (kind : TaskKind) (key : String) :
    t.matches chk kind key = true ↔
      t.checkName = chk ∧ t.kind = kind ∧ t.dedupKey = key := by
  unfold TaskRecord.matches
  rw [Bool.and_eq_true, Bool.and_eq_true]
  constructor
  · rintro ⟨⟨h1, h2⟩, h3⟩
    exact ⟨beq_iff_eq.mp h1, beq_iff_eq.mp h2, beq_iff_eq.mp h3⟩
  · rintro ⟨h1, h2, h3⟩
    exact ⟨⟨beq_iff_eq.mpr h1, beq_iff_eq.mpr h2⟩, beq_iff_eq.mpr h3⟩

/-- `(check, kind, dedup_key)` に一致する open task の件数。 -/
def openCount (tasks : List TaskRecord) (chk : String) (kind : TaskKind) (key : String) : Nat :=
  match tasks with
  | [] => 0
  | t :: rest =>
      openCount rest chk kind key +
        (if t.matches chk kind key && t.isOpen then 1 else 0)

/-- `CheckRunner.hasIncomplete` に対応する open task の有無。 -/
def hasOpen (tasks : List TaskRecord) (chk : String) (kind : TaskKind) (key : String) : Bool :=
  decide (0 < openCount tasks chk kind key)

/-- 同じ `(check, kind, dedup_key)` の open task が高々 1 件という不変条件。 -/
def OpenUnique (tasks : List TaskRecord) : Prop :=
  ∀ (chk : String) (kind : TaskKind) (key : String), openCount tasks chk kind key ≤ 1

theorem hasOpen_eq_false_iff (tasks : List TaskRecord) (chk : String) (kind : TaskKind) (key : String) :
    hasOpen tasks chk kind key = false ↔ openCount tasks chk kind key = 0 := by
  unfold hasOpen
  simp

theorem prepend_preserves_unique (t : TaskRecord) (tasks : List TaskRecord)
    (hopen : hasOpen tasks t.checkName t.kind t.dedupKey = false)
    (h : OpenUnique tasks) : OpenUnique (t :: tasks) := by
  intro chk kind key
  simp only [openCount]
  by_cases hm : (t.matches chk kind key && t.isOpen) = true
  · have hcount0 : openCount tasks chk kind key = 0 := by
      have hm' := hm
      rw [Bool.and_eq_true] at hm'
      have hmatch : t.matches chk kind key = true := hm'.1
      obtain ⟨h1, h2, h3⟩ := (matches_eq_true_iff t chk kind key).mp hmatch
      rw [← h1, ← h2, ← h3]
      exact (hasOpen_eq_false_iff tasks t.checkName t.kind t.dedupKey).mp hopen
    simp only [hm, ↓reduceIte, hcount0]
    omega
  · have hmfalse : (t.matches chk kind key && t.isOpen) = false := by
      cases hb : (t.matches chk kind key && t.isOpen) <;> simp_all
    simp only [hmfalse]
    exact h chk kind key

def addOpenTask (t : TaskRecord) (tasks : List TaskRecord) : List TaskRecord :=
  if hasOpen tasks t.checkName t.kind t.dedupKey then tasks else t :: tasks

theorem addOpenTask_preserves_unique (t : TaskRecord) (tasks : List TaskRecord) (h : OpenUnique tasks) :
    OpenUnique (addOpenTask t tasks) := by
  unfold addOpenTask
  by_cases hopen : hasOpen tasks t.checkName t.kind t.dedupKey = true
  · simp [hopen]
    exact h
  · have hfalse : hasOpen tasks t.checkName t.kind t.dedupKey = false := by
      cases hb : hasOpen tasks t.checkName t.kind t.dedupKey <;> simp_all
    simp only [hfalse, Bool.false_eq_true, ↓reduceIte]
    exact prepend_preserves_unique t tasks hfalse h

/-! ## C5/C6: event の起票と重複抑止

`commit_check_run` のイベントループに対応する。既存 open があれば suppressed、
新規起票が上限 `CHECK_EVENT_CAP = 20` 未満なら todo で起票、上限到達後は deferred に数える。
モデルでは起票した task を `tasks` の先頭に追加するため、同じ run 内に同じ key が
現れても 2 件目は suppressed になる (実装の INSERT 後の SELECT と同じ)。

-/

/-- event task の生成規則。`dedup_key` は event の key、lane は todo。 -/
def mkEventTask (id : Nat) (chk : String) (key : String) (finishedAt : Nat) : TaskRecord :=
  ⟨id, chk, .event, key, .todo, "", finishedAt⟩

/-- fault task の生成規則。`dedup_key` は常に空文字、lane は todo。 -/
def mkFaultTask (id : Nat) (chk : String) (finishedAt : Nat) : TaskRecord :=
  ⟨id, chk, .fault, "", .todo, "", finishedAt⟩

/-- stagnation task の生成規則。`dedup_key` は常に空文字、lane は todo。 -/
def mkStagnationTask (id : Nat) (chk : String) (now : Nat) : TaskRecord :=
  ⟨id, chk, .stagnation, "", .todo, "", now⟩

theorem mkEventTask_dedupKey (id : Nat) (chk key : String) (finishedAt : Nat) :
    (mkEventTask id chk key finishedAt).dedupKey = key := rfl

theorem mkFaultTask_dedupKey (id : Nat) (chk : String) (finishedAt : Nat) :
    (mkFaultTask id chk finishedAt).dedupKey = "" := rfl

theorem mkStagnationTask_dedupKey (id : Nat) (chk : String) (now : Nat) :
    (mkStagnationTask id chk now).dedupKey = "" := rfl

theorem mkEventTask_lane (id : Nat) (chk key : String) (finishedAt : Nat) :
    (mkEventTask id chk key finishedAt).lane = .todo := rfl

theorem mkFaultTask_lane (id : Nat) (chk : String) (finishedAt : Nat) :
    (mkFaultTask id chk finishedAt).lane = .todo := rfl

theorem mkStagnationTask_lane (id : Nat) (chk : String) (now : Nat) :
    (mkStagnationTask id chk now).lane = .todo := rfl

/-- 1 run の event 起票結果。作成した task、抑止した key、延期した件数を持つ。 -/
structure Batch where
  tasks : List TaskRecord
  created : List TaskRecord
  suppressed : Nat
  deferred : Nat
  deriving Repr

/-- event key 列を順に処理する。既存 open は suppressed、上限未満は起票、上限後は deferred。 -/
def fileEventsLoop (chk : String) (cap : Nat) (nextId : Nat) (finishedAt : Nat)
    (keys : List String) (b : Batch) : Batch :=
  match keys with
  | [] => b
  | k :: rest =>
      if hasOpen b.tasks chk .event k then
        fileEventsLoop chk cap nextId finishedAt rest
          { b with suppressed := b.suppressed + 1 }
      else if b.created.length < cap then
        let t : TaskRecord := mkEventTask (nextId + b.created.length) chk k finishedAt
        fileEventsLoop chk cap nextId finishedAt rest
          { b with tasks := t :: b.tasks, created := b.created ++ [t] }
      else
        fileEventsLoop chk cap nextId finishedAt rest
          { b with deferred := b.deferred + 1 }

/-- 1 run の event 列を起票する。初期状態は既存 task と空の結果。 -/
def fileEvents (chk : String) (cap : Nat) (nextId : Nat) (finishedAt : Nat)
    (tasks : List TaskRecord) (keys : List String) : Batch :=
  fileEventsLoop chk cap nextId finishedAt keys ⟨tasks, [], 0, 0⟩

theorem fileEventsLoop_created_le_cap (chk : String) (cap : Nat) (nextId finishedAt : Nat)
    (keys : List String) (b : Batch) (hle : b.created.length ≤ cap) :
    (fileEventsLoop chk cap nextId finishedAt keys b).created.length ≤ cap := by
  induction keys generalizing b with
  | nil => exact hle
  | cons k rest ih =>
      unfold fileEventsLoop
      by_cases hs : hasOpen b.tasks chk .event k = true
      · simp only [hs, ↓reduceIte]
        exact ih _ hle
      · simp only [hs, Bool.false_eq_true, ↓reduceIte]
        by_cases hlt : b.created.length < cap
        · simp only [hlt, ↓reduceIte]
          apply ih
          simp only [List.length_append, List.length_singleton]
          exact hlt
        · simp only [hlt, ↓reduceIte]
          exact ih _ hle

theorem fileEvents_created_le_cap (chk : String) (cap : Nat) (nextId finishedAt : Nat)
    (tasks : List TaskRecord) (keys : List String) :
    (fileEvents chk cap nextId finishedAt tasks keys).created.length ≤ cap :=
  fileEventsLoop_created_le_cap chk cap nextId finishedAt keys ⟨tasks, [], 0, 0⟩ (Nat.zero_le cap)

theorem fileEventsLoop_created_lane_todo (chk : String) (cap : Nat) (nextId finishedAt : Nat)
    (keys : List String) (b : Batch) (h : ∀ t ∈ b.created, t.lane = .todo) :
    ∀ t ∈ (fileEventsLoop chk cap nextId finishedAt keys b).created, t.lane = .todo := by
  induction keys generalizing b with
  | nil => exact h
  | cons k rest ih =>
      unfold fileEventsLoop
      by_cases hs : hasOpen b.tasks chk .event k = true
      · simp only [hs, ↓reduceIte]
        exact ih _ h
      · simp only [hs, Bool.false_eq_true, ↓reduceIte]
        by_cases hlt : b.created.length < cap
        · simp only [hlt, ↓reduceIte]
          apply ih
          intro t ht
          rw [List.mem_append] at ht
          rcases ht with ht | ht
          · exact h t ht
          · simp only [List.mem_singleton] at ht
            subst ht
            rfl
        · simp only [hlt, ↓reduceIte]
          exact ih _ h

theorem fileEventsLoop_preserves_unique (chk : String) (cap : Nat) (nextId finishedAt : Nat)
    (keys : List String) (b : Batch) (h : OpenUnique b.tasks) :
    OpenUnique (fileEventsLoop chk cap nextId finishedAt keys b).tasks := by
  induction keys generalizing b with
  | nil => exact h
  | cons k rest ih =>
      unfold fileEventsLoop
      by_cases hs : hasOpen b.tasks chk .event k = true
      · simp only [hs, ↓reduceIte]
        exact ih _ h
      · have hfalse : hasOpen b.tasks chk .event k = false := by
          cases hb : hasOpen b.tasks chk .event k <;> simp_all
        simp only [hfalse, Bool.false_eq_true, ↓reduceIte]
        by_cases hlt : b.created.length < cap
        · simp only [hlt, ↓reduceIte]
          apply ih
          apply prepend_preserves_unique
          · exact hfalse
          · exact h
        · simp only [hlt, ↓reduceIte]
          exact ih _ h

theorem fileEvents_preserves_unique (chk : String) (cap : Nat) (nextId finishedAt : Nat)
    (tasks : List TaskRecord) (keys : List String) (h : OpenUnique tasks) :
    OpenUnique (fileEvents chk cap nextId finishedAt tasks keys).tasks :=
  fileEventsLoop_preserves_unique chk cap nextId finishedAt keys ⟨tasks, [], 0, 0⟩ h

theorem fileEventsLoop_lanePreserved (chk : String) (cap : Nat) (nextId finishedAt : Nat)
    (keys : List String) :
    ∀ b : Batch, LanePreserved b.tasks (fileEventsLoop chk cap nextId finishedAt keys b).tasks := by
  induction keys with
  | nil =>
      intro b
      simp only [fileEventsLoop]
      exact LanePreserved.refl b.tasks
  | cons k rest ih =>
      intro b
      unfold fileEventsLoop
      by_cases hs : hasOpen b.tasks chk .event k = true
      · simp only [hs, ↓reduceIte]
        simpa using ih { b with suppressed := b.suppressed + 1 }
      · have hfalse : hasOpen b.tasks chk .event k = false := by
          cases hb : hasOpen b.tasks chk .event k <;> simp_all
        simp only [hfalse, Bool.false_eq_true, ↓reduceIte]
        by_cases hlt : b.created.length < cap
        · simp only [hlt, ↓reduceIte]
          let tNew : TaskRecord := mkEventTask (nextId + b.created.length) chk k finishedAt
          let bNew : Batch := { b with tasks := tNew :: b.tasks, created := b.created ++ [tNew] }
          change LanePreserved b.tasks
            (fileEventsLoop chk cap nextId finishedAt rest bNew).tasks
          have hstep : LanePreserved b.tasks bNew.tasks := by
            dsimp only [bNew]
            exact LanePreserved.prepend tNew b.tasks
          exact hstep.trans (ih bNew)
        · simp only [hlt, ↓reduceIte]
          simpa using ih { b with deferred := b.deferred + 1 }

/-! ## C3 → C5: run の妥当性と起票の接続

`CheckRunner.processEvents` は「検証済みで重複キーの無いイベント列」を前提にする。
この節の `runValid` がその前提を保証する。不正な run は `processRun` で
`failed_output` になり、event を 1 件も起票せず、C7 の fault 蓄積に渡る。

-/

/-- 1 回の check 実行の outcome。`CheckRunner.Outcome` と同じ分類。 -/
inductive Outcome where
  | okSilent
  | fired
  | suppressed
  | mixed
  | failedExit
  | failedTimeout
  | failedOutput
  | aborted
  deriving DecidableEq, Repr

def Outcome.isSuccess : Outcome → Bool
  | .okSilent | .fired | .suppressed | .mixed => true
  | _ => false

def Outcome.isFailure : Outcome → Bool
  | .failedExit | .failedTimeout | .failedOutput => true
  | _ => false

def outcomeOfCounts (fired suppressed : Nat) : Outcome :=
  if fired > 0 && suppressed > 0 then .mixed
  else if fired > 0 then .fired
  else if suppressed > 0 then .suppressed
  else .okSilent

/-- C3 の検証結果と C5 の起票を接続する。不正な run は起票せず `failed_output` を返す。 -/
def processRun (chk : String) (cap : Nat) (nextId : Nat) (finishedAt : Nat)
    (tasks : List TaskRecord) (evs : List Event) : Outcome × Batch :=
  if runValid evs then
    let b := fileEvents chk cap nextId finishedAt tasks (dedupKeys evs)
    (outcomeOfCounts b.created.length b.suppressed, b)
  else
    (.failedOutput, ⟨tasks, [], 0, 0⟩)

theorem processRun_invalid (chk : String) (cap : Nat) (nextId : Nat) (finishedAt : Nat)
    (tasks : List TaskRecord) (evs : List Event) (h : runValid evs = false) :
    processRun chk cap nextId finishedAt tasks evs =
      (.failedOutput, ⟨tasks, [], 0, 0⟩) := by
  simp [processRun, h]

theorem processRun_invalid_files_nothing (chk : String) (cap : Nat) (nextId : Nat)
    (finishedAt : Nat) (tasks : List TaskRecord) (evs : List Event)
    (h : runValid evs = false) :
    (processRun chk cap nextId finishedAt tasks evs).2.created = [] := by
  rw [processRun_invalid chk cap nextId finishedAt tasks evs h]

theorem processRun_invalid_is_failure (chk : String) (cap : Nat) (nextId : Nat)
    (finishedAt : Nat) (tasks : List TaskRecord) (evs : List Event)
    (h : runValid evs = false) :
    (processRun chk cap nextId finishedAt tasks evs).1.isFailure = true := by
  rw [processRun_invalid chk cap nextId finishedAt tasks evs h]
  rfl

/-- C3 の契約が C5 の前提を保証する: 不正な run は 1 件も起票せず、
    失敗系 outcome (failed_output) として C7 の fault 蓄積に渡る。 -/
theorem invalid_run_skips_filing_and_accumulates_fault
    (chk : String) (cap : Nat) (nextId : Nat) (finishedAt : Nat)
    (tasks : List TaskRecord) (evs : List Event) (h : runValid evs = false) :
    (processRun chk cap nextId finishedAt tasks evs).2.created = [] ∧
    (processRun chk cap nextId finishedAt tasks evs).1.isFailure = true :=
  ⟨processRun_invalid_files_nothing chk cap nextId finishedAt tasks evs h,
   processRun_invalid_is_failure chk cap nextId finishedAt tasks evs h⟩

theorem processRun_preserves_unique (chk : String) (cap : Nat) (nextId : Nat)
    (finishedAt : Nat) (tasks : List TaskRecord) (evs : List Event)
    (h : OpenUnique tasks) :
    OpenUnique (processRun chk cap nextId finishedAt tasks evs).2.tasks := by
  unfold processRun
  by_cases hv : runValid evs = true
  · simp only [hv, ↓reduceIte]
    exact fileEvents_preserves_unique chk cap nextId finishedAt tasks (dedupKeys evs) h
  · have hf : runValid evs = false := by
      cases hb : runValid evs <;> simp_all
    simp only [hf, Bool.false_eq_true, ↓reduceIte]
    exact h

theorem processRun_valid_created_le_cap (chk : String) (cap : Nat) (nextId : Nat)
    (finishedAt : Nat) (tasks : List TaskRecord) (evs : List Event)
    (h : runValid evs = true) :
    (processRun chk cap nextId finishedAt tasks evs).2.created.length ≤ cap := by
  unfold processRun
  simp only [h, ↓reduceIte]
  exact fileEvents_created_le_cap chk cap nextId finishedAt tasks (dedupKeys evs)

/-! ## C7: fault の蓄積と故障起票

`commit_check_run` の失敗系処理に対応する。open の fault task (`kind=fault`, `dedup_key=""`)
がある間は `fault_count` を 0 のまま維持して二重起票しない。無いときは +1 し、
`fault_threshold` 以上で todo の fault task を 1 件起票して 0 に戻す。
task key は常に空文字で、event とは kind で名前空間を分ける。

-/

/-- 失敗系 outcome 1 回分の fault 蓄積結果。 -/
structure FaultStep where
  faultCount : Nat
  tasks : List TaskRecord
  created : Option TaskRecord
  deriving Repr

/-- 失敗系 outcome 1 回分の fault 蓄積。open fault があればカウンタを進めず、
    無ければ +1 し、閾値以上で todo の fault task を起票して 0 に戻す。 -/
def applyFailure (chkName : String) (faultCount threshold nextId finishedAt : Nat)
    (tasks : List TaskRecord) : FaultStep :=
  if hasOpen tasks chkName .fault "" then
    ⟨0, tasks, none⟩
  else
    let next := faultCount + 1
    if threshold ≤ next then
      let t : TaskRecord := mkFaultTask nextId chkName finishedAt
      ⟨0, t :: tasks, some t⟩
    else
      ⟨next, tasks, none⟩

/-- `Option` で返された新規 task が todo で始まること。 -/
def CreatedTodo (o : Option TaskRecord) : Prop :=
  ∀ t, o = some t → t.lane = .todo

theorem applyFailure_created_todo (chkName : String) (faultCount threshold nextId finishedAt : Nat)
    (tasks : List TaskRecord) :
    CreatedTodo (applyFailure chkName faultCount threshold nextId finishedAt tasks).created := by
  intro t ht
  unfold applyFailure at ht
  by_cases h1 : hasOpen tasks chkName .fault "" = true
  · simp [h1] at ht
  · have hf : hasOpen tasks chkName .fault "" = false := by
      cases hb : hasOpen tasks chkName .fault "" <;> simp_all
    simp only [hf, Bool.false_eq_true, ↓reduceIte] at ht
    by_cases h2 : threshold ≤ faultCount + 1
    · simp only [h2, ↓reduceIte] at ht
      simp at ht
      subst ht
      rfl
    · simp [h2] at ht

theorem applyFailure_preserves_unique (chkName : String) (faultCount threshold nextId finishedAt : Nat)
    (tasks : List TaskRecord) (h : OpenUnique tasks) :
    OpenUnique (applyFailure chkName faultCount threshold nextId finishedAt tasks).tasks := by
  unfold applyFailure
  by_cases h1 : hasOpen tasks chkName .fault "" = true
  · simp only [h1, ↓reduceIte]
    exact h
  · have hf : hasOpen tasks chkName .fault "" = false := by
      cases hb : hasOpen tasks chkName .fault "" <;> simp_all
    simp only [hf, Bool.false_eq_true, ↓reduceIte]
    by_cases h2 : threshold ≤ faultCount + 1
    · simp only [h2, ↓reduceIte]
      exact prepend_preserves_unique _ tasks hf h
    · simp only [h2, ↓reduceIte]
      exact h

theorem applyFailure_lanePreserved (chkName : String) (faultCount threshold nextId finishedAt : Nat)
    (tasks : List TaskRecord) :
    LanePreserved tasks (applyFailure chkName faultCount threshold nextId finishedAt tasks).tasks := by
  unfold applyFailure
  by_cases h1 : hasOpen tasks chkName .fault "" = true
  · simp only [h1, ↓reduceIte]
    exact LanePreserved.refl tasks
  · have hf : hasOpen tasks chkName .fault "" = false := by
      cases hb : hasOpen tasks chkName .fault "" <;> simp_all
    simp only [hf, Bool.false_eq_true, ↓reduceIte]
    by_cases h2 : threshold ≤ faultCount + 1
    · simp only [h2, ↓reduceIte]
      exact LanePreserved.prepend _ tasks
    · simp only [h2, ↓reduceIte]
      exact LanePreserved.refl tasks

/-! ## C10 の lane: 滞留通知の起票と更新

`detect_task_stagnation` のうち、tick が起こす lane 遷移と task key だけを扱う。
滞留判定そのもの (閾値、再通知間隔、候補の選択) は `TaskStagnation.lean` が扱う。
通知は todo で起票し、既存通知の `request` / `updated_at` 更新は lane を変えない。

-/

/-- 滞留通知 1 回分の起票結果。 -/
structure StagnationStep where
  tasks : List TaskRecord
  created : Option TaskRecord
  deriving Repr

/-- 滞留通知の起票。未完了通知があれば何もせず、無ければ todo の stagnation task を起票する。 -/
def applyStagnation (checkName : String) (nextId now : Nat)
    (tasks : List TaskRecord) : StagnationStep :=
  if hasOpen tasks checkName .stagnation "" then
    ⟨tasks, none⟩
  else
    let t : TaskRecord := mkStagnationTask nextId checkName now
    ⟨t :: tasks, some t⟩

theorem applyStagnation_created_todo (checkName : String) (nextId now : Nat)
    (tasks : List TaskRecord) :
    CreatedTodo (applyStagnation checkName nextId now tasks).created := by
  intro t ht
  unfold applyStagnation at ht
  split at ht
  · simp at ht
  · simp at ht
    subst ht
    rfl

theorem applyStagnation_preserves_unique (checkName : String) (nextId now : Nat)
    (tasks : List TaskRecord) (h : OpenUnique tasks) :
    OpenUnique (applyStagnation checkName nextId now tasks).tasks := by
  unfold applyStagnation
  by_cases h1 : hasOpen tasks checkName .stagnation "" = true
  · simp only [h1, ↓reduceIte]
    exact h
  · have hf : hasOpen tasks checkName .stagnation "" = false := by
      cases hb : hasOpen tasks checkName .stagnation "" <;> simp_all
    simp only [hf, Bool.false_eq_true, ↓reduceIte]
    exact prepend_preserves_unique _ tasks hf h

theorem applyStagnation_lanePreserved (checkName : String) (nextId now : Nat)
    (tasks : List TaskRecord) :
    LanePreserved tasks (applyStagnation checkName nextId now tasks).tasks := by
  unfold applyStagnation
  by_cases h1 : hasOpen tasks checkName .stagnation "" = true
  · simp only [h1, ↓reduceIte]
    exact LanePreserved.refl tasks
  · have hf : hasOpen tasks checkName .stagnation "" = false := by
      cases hb : hasOpen tasks checkName .stagnation "" <;> simp_all
    simp only [hf, Bool.false_eq_true, ↓reduceIte]
    exact LanePreserved.prepend _ tasks

/-- 既存通知の request / updated_at 更新。lane は変えない。 -/
def updateStagnationRequest (t : TaskRecord) (request : String) (now : Nat) : TaskRecord :=
  if t.request = request then t else { t with request := request, updatedAt := max t.updatedAt now }

theorem updateStagnationRequest_id (t : TaskRecord) (request : String) (now : Nat) :
    (updateStagnationRequest t request now).id = t.id := by
  unfold updateStagnationRequest
  split <;> rfl

theorem updateStagnationRequest_lane (t : TaskRecord) (request : String) (now : Nat) :
    (updateStagnationRequest t request now).lane = t.lane := by
  unfold updateStagnationRequest
  split <;> rfl

theorem updateStagnationRequest_matches (t : TaskRecord) (request : String) (now : Nat)
    (chk : String) (kind : TaskKind) (key : String) :
    (updateStagnationRequest t request now).matches chk kind key = t.matches chk kind key := by
  unfold updateStagnationRequest TaskRecord.matches
  split <;> rfl

theorem updateStagnationRequest_isOpen (t : TaskRecord) (request : String) (now : Nat) :
    (updateStagnationRequest t request now).isOpen = t.isOpen := by
  unfold TaskRecord.isOpen
  rw [updateStagnationRequest_lane]

theorem updateStagnationRequest_updatedAt_monotone (t : TaskRecord) (request : String) (now : Nat) :
    t.updatedAt ≤ (updateStagnationRequest t request now).updatedAt := by
  unfold updateStagnationRequest
  split
  · exact Nat.le_refl t.updatedAt
  · exact Nat.le_max_left t.updatedAt now

/-- 指定 id の task だけ `request` / `updated_at` を更新する。tick は lane を書かない。 -/
def updateTaskById : List TaskRecord → Nat → String → Nat → List TaskRecord
  | [], _, _, _ => []
  | t :: rest, id, request, now =>
      (if t.id = id then updateStagnationRequest t request now else t) ::
        updateTaskById rest id request now

theorem updateTaskById_openCount (tasks : List TaskRecord) (id : Nat) (request : String)
    (now : Nat) (chk : String) (kind : TaskKind) (key : String) :
    openCount (updateTaskById tasks id request now) chk kind key =
      openCount tasks chk kind key := by
  induction tasks with
  | nil => rfl
  | cons t rest ih =>
      simp only [updateTaskById, openCount]
      by_cases hid : t.id = id
      · simp only [hid, ↓reduceIte]
        rw [updateStagnationRequest_matches, updateStagnationRequest_isOpen, ih]
      · simp only [hid, ↓reduceIte, ih]

theorem updateTaskById_preserves_unique (tasks : List TaskRecord) (id : Nat)
    (request : String) (now : Nat) (h : OpenUnique tasks) :
    OpenUnique (updateTaskById tasks id request now) := by
  intro chk kind key
  rw [updateTaskById_openCount]
  exact h chk kind key

theorem updateTaskById_lanePreserved (tasks : List TaskRecord) (id : Nat)
    (request : String) (now : Nat) :
    LanePreserved tasks (updateTaskById tasks id request now) := by
  induction tasks with
  | nil => intro t ht; simp at ht
  | cons x rest ih =>
      intro t ht
      rw [updateTaskById]
      rw [List.mem_cons] at ht
      rcases ht with hx | ht
      · subst hx
        by_cases hid : t.id = id
        · simp only [hid, ↓reduceIte]
          exact ⟨updateStagnationRequest t request now, List.mem_cons_self,
            (updateStagnationRequest_id t request now).trans hid,
            updateStagnationRequest_lane t request now⟩
        · simp only [hid, ↓reduceIte]
          exact ⟨t, List.mem_cons_self, rfl, rfl⟩
      · obtain ⟨t', ht', hid', hlane'⟩ := ih t ht
        exact ⟨t', List.mem_cons_of_mem _ ht', hid', hlane'⟩

/-! ## tick レベルの合成と安全性

1 tick は複数の check を逐次処理する。`TickOp` は check の確定 (event 起票)、
故障起票、成功、滞留検出、滞留通知の更新に対応する。`TickSafety` は次の 3 つをまとめた不変条件:

1. 同じ `(check, kind, dedup_key)` の open task は高々 1 件 (`OpenUnique`)。
2. tick が新規に作る task はすべて `lane = todo`。
3. tick は既存 task の lane を変えない (`LanePreserved`)。

`runTick_preserves_safety` が、任意の `TickOp` 列についてこの不変条件を保存する。
前提として、tick が flock で直列化され、各 commit が `BEGIN IMMEDIATE` で原子的に
確定することを仮定する。モデル内では task id の新規性を仮定し、id の衝突は扱わない。

-/

/-- 1 tick の作業状態。tasks、次に使う task id、tick 中に作った task の列。 -/
structure TickState where
  tasks : List TaskRecord
  nextId : Nat
  created : List TaskRecord
  deriving Repr

/-- 新規 task を tick の作成列に追加する。 -/
def appendCreated (acc : List TaskRecord) (o : Option TaskRecord) : List TaskRecord :=
  match o with
  | some t => acc ++ [t]
  | none => acc

theorem appendCreated_lane_todo (acc : List TaskRecord) (o : Option TaskRecord)
    (hacc : ∀ t ∈ acc, t.lane = .todo) (ho : CreatedTodo o) :
    ∀ t ∈ appendCreated acc o, t.lane = .todo := by
  intro t ht
  cases o with
  | none => simpa [appendCreated] using hacc t ht
  | some x =>
      simp only [appendCreated] at ht
      rw [List.mem_append] at ht
      rcases ht with ht | ht
      · exact hacc t ht
      · simp only [List.mem_singleton] at ht
        rw [ht]
        exact ho x rfl

/-- tick が逐次実行する処理。event 起票、故障起票、成功、滞留検出、滞留通知の更新に対応する。 -/
inductive TickOp where
  | events (chk : String) (cap : Nat) (finishedAt : Nat) (keys : List String)
  | failure (chkName : String) (faultCount threshold finishedAt : Nat)
  | success
  | stagnation (checkName : String) (now : Nat)
  | stagnationUpdate (id : Nat) (request : String) (now : Nat)

/-- 1 つの `TickOp` を適用する。 -/
def runTickOp (op : TickOp) (st : TickState) : TickState :=
  match op with
  | .events chk cap finishedAt keys =>
      let b := fileEvents chk cap st.nextId finishedAt st.tasks keys
      { tasks := b.tasks
        nextId := st.nextId + b.created.length
        created := st.created ++ b.created }
  | .failure chkName faultCount threshold finishedAt =>
      let r := applyFailure chkName faultCount threshold st.nextId finishedAt st.tasks
      { tasks := r.tasks
        nextId := st.nextId + (if r.created.isSome then 1 else 0)
        created := appendCreated st.created r.created }
  | .success => st
  | .stagnation checkName now =>
      let r := applyStagnation checkName st.nextId now st.tasks
      { tasks := r.tasks
        nextId := st.nextId + (if r.created.isSome then 1 else 0)
        created := appendCreated st.created r.created }
  | .stagnationUpdate id request now =>
      { st with tasks := updateTaskById st.tasks id request now }

/-- `TickOp` 列を順に適用する。複数 check の逐次処理に対応する。 -/
def runTick : List TickOp → TickState → TickState
  | [], st => st
  | op :: rest, st => runTick rest (runTickOp op st)

/-- tick レベルの安全性: open の一意性、新規 task の todo 開始、既存 task の lane 保持。 -/
structure TickSafety (before : List TaskRecord) (st : TickState) : Prop where
  uniqueOpen : OpenUnique st.tasks
  createdTodo : ∀ t ∈ st.created, t.lane = .todo
  existingLane : LanePreserved before st.tasks

theorem fileEvents_created_lane_todo (chk : String) (cap : Nat) (nextId finishedAt : Nat)
    (tasks : List TaskRecord) (keys : List String) :
    ∀ t ∈ (fileEvents chk cap nextId finishedAt tasks keys).created, t.lane = .todo :=
  fileEventsLoop_created_lane_todo chk cap nextId finishedAt keys ⟨tasks, [], 0, 0⟩ (by simp)

theorem fileEvents_lanePreserved (chk : String) (cap : Nat) (nextId finishedAt : Nat)
    (tasks : List TaskRecord) (keys : List String) :
    LanePreserved tasks (fileEvents chk cap nextId finishedAt tasks keys).tasks :=
  fileEventsLoop_lanePreserved chk cap nextId finishedAt keys ⟨tasks, [], 0, 0⟩

theorem runTickOp_preserves_safety (op : TickOp) (before : List TaskRecord) (st : TickState)
    (h : TickSafety before st) : TickSafety before (runTickOp op st) := by
  cases op with
  | events chk cap finishedAt keys =>
      refine ⟨?_, ?_, ?_⟩
      · exact fileEvents_preserves_unique chk cap st.nextId finishedAt st.tasks keys h.uniqueOpen
      · intro t ht
        simp only [runTickOp] at ht
        rw [List.mem_append] at ht
        rcases ht with ht | ht
        · exact h.createdTodo t ht
        · exact fileEvents_created_lane_todo chk cap st.nextId finishedAt st.tasks keys t ht
      · exact h.existingLane.trans (fileEvents_lanePreserved chk cap st.nextId finishedAt st.tasks keys)
  | failure chkName faultCount threshold finishedAt =>
      refine ⟨?_, ?_, ?_⟩
      · exact applyFailure_preserves_unique chkName faultCount threshold st.nextId finishedAt st.tasks h.uniqueOpen
      · simp only [runTickOp]
        exact appendCreated_lane_todo st.created
          (applyFailure chkName faultCount threshold st.nextId finishedAt st.tasks).created
          h.createdTodo
          (applyFailure_created_todo chkName faultCount threshold st.nextId finishedAt st.tasks)
      · exact h.existingLane.trans
          (applyFailure_lanePreserved chkName faultCount threshold st.nextId finishedAt st.tasks)
  | success => exact h
  | stagnation checkName now =>
      refine ⟨?_, ?_, ?_⟩
      · exact applyStagnation_preserves_unique checkName st.nextId now st.tasks h.uniqueOpen
      · simp only [runTickOp]
        exact appendCreated_lane_todo st.created
          (applyStagnation checkName st.nextId now st.tasks).created
          h.createdTodo
          (applyStagnation_created_todo checkName st.nextId now st.tasks)
      · exact h.existingLane.trans (applyStagnation_lanePreserved checkName st.nextId now st.tasks)
  | stagnationUpdate id request now =>
      refine ⟨?_, ?_, ?_⟩
      · exact updateTaskById_preserves_unique st.tasks id request now h.uniqueOpen
      · exact h.createdTodo
      · exact h.existingLane.trans (updateTaskById_lanePreserved st.tasks id request now)

theorem runTick_preserves_safety (ops : List TickOp) (before : List TaskRecord) (st : TickState)
    (h : TickSafety before st) : TickSafety before (runTick ops st) := by
  induction ops generalizing st with
  | nil => exact h
  | cons op rest ih =>
      exact ih (runTickOp op st) (runTickOp_preserves_safety op before st h)

theorem runTick_unique_open (ops : List TickOp) (before : List TaskRecord) (st : TickState)
    (h : TickSafety before st) :
    OpenUnique (runTick ops st).tasks :=
  (runTick_preserves_safety ops before st h).uniqueOpen

theorem runTick_created_todo (ops : List TickOp) (before : List TaskRecord) (st : TickState)
    (h : TickSafety before st) :
    ∀ t ∈ (runTick ops st).created, t.lane = .todo :=
  (runTick_preserves_safety ops before st h).createdTodo

theorem runTick_existing_lane (ops : List TickOp) (before : List TaskRecord) (st : TickState)
    (h : TickSafety before st) :
    LanePreserved before (runTick ops st).tasks :=
  (runTick_preserves_safety ops before st h).existingLane

/-! ## C5/C6 の起票・抑止の具体性質

open が無く起票上限に余裕がある event は起票され、open がある event は抑止される。
これは `processEvents` の 1 ステップ版で、活性の最小形でもある。

-/

theorem event_filed_when_no_open_and_room
    (chk key : String) (cap nextId finishedAt : Nat) (tasks : List TaskRecord)
    (hcap : 0 < cap) (hopen : hasOpen tasks chk .event key = false) :
    ∃ t, t ∈ (fileEvents chk cap nextId finishedAt tasks [key]).created ∧
      t.dedupKey = key ∧ t.lane = .todo := by
  simp [fileEvents, fileEventsLoop, hopen, hcap, mkEventTask]

theorem event_suppressed_when_open
    (chk key : String) (cap nextId finishedAt : Nat) (tasks : List TaskRecord)
    (hopen : hasOpen tasks chk .event key = true) :
    (fileEvents chk cap nextId finishedAt tasks [key]).created = [] ∧
    (fileEvents chk cap nextId finishedAt tasks [key]).suppressed = 1 := by
  simp [fileEvents, fileEventsLoop, hopen]

/-! ## C7 の活性: 連続失敗と閾値

公平性の仮定として、対象 check の非 aborted な失敗が、成功系や設定変更を挟まずに
`threshold` 回連続して commit される列を `runFailureStreak` で表す。
`fault_detection_at_threshold` は、その列の閾値回目で故障 task が起票され、
`fault_count` が 0 に戻ることを述べる。既存 `CheckRunner.lean` の同名定理と同じ性質を、
lane と task key を含む tick モデルで述べ直したものである。

-/

/-- 非 aborted な失敗が連続する列。公平性の仮定を明示するためのモデル。 -/
def runFailureStreak (chkName : String) (threshold nextId finishedAt : Nat)
    (tasks : List TaskRecord) : Nat → Nat × List TaskRecord × Option TaskRecord
  | 0 => (0, tasks, none)
  | n + 1 =>
      let prev := runFailureStreak chkName threshold nextId finishedAt tasks n
      let r := applyFailure chkName prev.1 threshold (nextId + n) finishedAt prev.2.1
      (r.faultCount, r.tasks, r.created)

/-- 公平性の仮定: 対象 check の非 aborted な失敗が、成功系や設定変更を挟まずに
    threshold 回連続して commit される。`runFailureStreak` はこの列を表す。 -/
theorem streak_before_threshold (chkName : String) (threshold nextId finishedAt : Nat)
    (tasks : List TaskRecord)
    (hnoFault : hasOpen tasks chkName .fault "" = false) :
    ∀ k, k < threshold →
      (runFailureStreak chkName threshold nextId finishedAt tasks k).1 = k ∧
      (runFailureStreak chkName threshold nextId finishedAt tasks k).2.1 = tasks ∧
      (runFailureStreak chkName threshold nextId finishedAt tasks k).2.2 = none := by
  intro k
  induction k with
  | zero =>
      intro _
      simp [runFailureStreak]
  | succ m ih =>
      intro hlt
      have hm : m < threshold := Nat.lt_of_succ_lt hlt
      obtain ⟨hfc, htasks, _⟩ := ih hm
      have hnotle : ¬ threshold ≤ m + 1 := Nat.not_le_of_gt hlt
      simp [runFailureStreak, hfc, htasks, applyFailure, hnoFault, hnotle]

/-- 閾値回目の失敗で故障タスクが起票され、faultCount が 0 に戻る。
    既存 `CheckRunner.lean` の `runFailureStreak` / `fault_detection_at_threshold` と同じ性質を、
    lane と task key を含む tick モデルで述べ直したもの。 -/
theorem fault_detection_at_threshold (chkName : String) (threshold nextId finishedAt : Nat)
    (tasks : List TaskRecord) (hth : 1 ≤ threshold)
    (hnoFault : hasOpen tasks chkName .fault "" = false) :
    let r := runFailureStreak chkName threshold nextId finishedAt tasks threshold
    r.1 = 0 ∧ r.2.2.isSome = true := by
  cases threshold with
  | zero => cases hth
  | succ m =>
      obtain ⟨hfc, htasks, _⟩ :=
        streak_before_threshold chkName (m + 1) nextId finishedAt tasks
          hnoFault m (Nat.lt_succ_self m)
      simp [runFailureStreak, hfc, htasks, applyFailure, hnoFault]

/-! ## tick 列の合成

`runTick` を tick の列に合成しても、初期状態で open が一意なら一意性は保たれる。
外部 writer が同じ `(check, kind, dedup_key)` の open task を追加する場合は、
flock と `BEGIN IMMEDIATE` の外側の前提が崩れるため、この定理の対象外である。

-/

/-- tick 列の合成。 -/
def runTickSequence : List (List TickOp) → TickState → TickState
  | [], st => st
  | ops :: rest, st => runTickSequence rest (runTick ops st)

/-- tick 列の合成後も open の一意性が保たれるという命題。 -/
def TickSequenceUnique (initial : List TaskRecord) (ticks : List (List TickOp)) : Prop :=
  OpenUnique (runTickSequence ticks ⟨initial, 0, []⟩).tasks

theorem runTickSequence_preserves_safety (ticks : List (List TickOp))
    (before : List TaskRecord) (st : TickState) (h : TickSafety before st) :
    TickSafety before (runTickSequence ticks st) := by
  induction ticks generalizing st with
  | nil => exact h
  | cons ops rest ih =>
      exact ih (runTick ops st) (runTick_preserves_safety ops before st h)

/-- flock で直列化され、tick の間に外部 writer が同じ `(check, kind, dedup_key)` の
    open task を作らない限り、tick 列の合成後も open の一意性が保たれる。 -/
theorem tickSequenceUnique_holds (initial : List TaskRecord) (ticks : List (List TickOp))
    (h : OpenUnique initial) : TickSequenceUnique initial ticks :=
  (runTickSequence_preserves_safety ticks initial ⟨initial, 0, []⟩
    ⟨h, by simp, LanePreserved.refl initial⟩).uniqueOpen

/-! ## tick 間の活性 (命題のみ)

-/

/-- event だけを繰り返す tick 列。活性の命題用。 -/
def runEventTicks (chk : String) (cap : Nat) (finishedAt : Nat) :
    List (List String) → TickState → TickState
  | [], st => st
  | ks :: rest, st =>
      let b := fileEvents chk cap st.nextId finishedAt st.tasks ks
      runEventTicks chk cap finishedAt rest
        { tasks := b.tasks
          nextId := st.nextId + b.created.length
          created := st.created ++ b.created }

/-- 1 tick の key 列を先頭から見て、`key` の最初の出現より前に現れる key が
    すべて `tasks` で既に open なら true。既存 open は重複抑止されるため起票上限を
    消費しないので、このとき `key` の処理時点で上限に空きがある。 -/
def reachesKeyWithRoom (chk : String) (tasks : List TaskRecord)
    (keys : List String) (key : String) : Bool :=
  match keys with
  | [] => false
  | k :: rest =>
      if k = key then true
      else if hasOpen tasks chk .event k then reachesKeyWithRoom chk tasks rest key
      else false

/-- tick 列を先頭から実行し、各 tick の開始時点の tasks で `reachesKeyWithRoom` を評価する。
    対象 key に到達した時点で起票上限に空きがある tick が 1 つでもあれば true。 -/
def hasRoomTick (chk : String) (cap : Nat) (finishedAt : Nat)
    (ticks : List (List String)) (st : TickState) (key : String) : Bool :=
  match ticks with
  | [] => false
  | ks :: rest =>
      let b := fileEvents chk cap st.nextId finishedAt st.tasks ks
      reachesKeyWithRoom chk st.tasks ks key ||
        hasRoomTick chk cap finishedAt rest
          { tasks := b.tasks
            nextId := st.nextId + b.created.length
            created := st.created ++ b.created }
          key

/-- 命題のみ (証明は別途): 公平な tick 列の下で、open task が無く起票上限に余裕がある
    event は、いずれかの tick で起票される。1 tick 分は
    `event_filed_when_no_open_and_room` で証明済みで、ここでは tick 列の公平性
    (対象 check が due であり続け、同じ key を出力し続けること) を仮定に残す。

    先行 key が上限を消費して対象 key が deferred になる反例
    (`initial = []`, `cap = 1`, `ticks = [["first", "target"]]`) を排除するため、
    「対象 key に到達した時点で起票上限に空きがある tick が列に存在する」ことを
    `hasRoomTick` で前提に加える。`hasRoomTick` は、その tick の開始時点で対象 key
    より前に現れる key がすべて open で抑止されるため上限を消費しないことを表す。
    対象 key が tick の先頭に現れる場合は、空の先行列としてこの前提が成り立つ。 -/
def EventEventuallyFiledAcrossTicks
    (chk : String) (key : String) (cap : Nat) (finishedAt : Nat)
    (ticks : List (List String)) (initial : List TaskRecord) : Prop :=
  ticks ≠ [] →
  (∀ ks ∈ ticks, key ∈ ks) →
  0 < cap →
  hasOpen initial chk .event key = false →
  hasRoomTick chk cap finishedAt ticks ⟨initial, 0, []⟩ key = true →
  hasOpen (runEventTicks chk cap finishedAt ticks ⟨initial, 0, []⟩).tasks chk .event key = true

/-! ## 具体例の検査

-/

#guard (do
  -- C8: key の形式と長さ
  guard (keyValid "check-1/a.b_c" == true)
  guard (keyValid "" == false)
  guard (keyValid "a b" == false)
  let longKey := String.ofList (List.replicate 201 'a')
  guard (keyValid longKey == false)
  -- C8: dedup_key の導出
  let e0 : Event := ⟨none, "t", "b"⟩
  let e1 : Event := ⟨some "k1", "t", "b"⟩
  guard (Event.dedupKey e0 == "")
  guard (Event.dedupKey e1 == "k1")
  -- C3: 同一 run 内の重複 key は run 全体を不正にする
  guard (runValid [e0, e1] == true)
  guard (runValid [e1, e1] == false)
  guard (runValid [e0, e0] == false)
  guard (runValid [⟨some "", "t", "b"⟩] == false)
  guard (keyOmittedCount [e0, e1] == 1)
  -- C3 -> C5: 不正な run は起票せず failed_output になる
  let (o, b) := processRun "c" 20 1 10 [] [e1, e1]
  guard (o == .failedOutput)
  guard (b.created == [])
  -- C5/C6: open が無ければ起票、あれば抑止
  let b1 := fileEvents "c" 20 1 10 [] ["k1"]
  guard (b1.created.length == 1)
  let evTask ← b1.created.head?
  guard (evTask.lane == .todo && evTask.dedupKey == "k1")
  let b2 := fileEvents "c" 20 1 10 b1.tasks ["k1"]
  guard (b2.created == [] && b2.suppressed == 1)
  -- C7/C8/C9: 閾値到達で故障タスクを todo で起票し、key は空
  let fr := applyFailure "c" 2 3 5 10 []
  guard (fr.created.isSome == true)
  let ft := fr.created.getD ⟨0, "", .fault, "", .todo, "", 0⟩
  guard (ft.dedupKey == "" && ft.lane == .todo && fr.faultCount == 0)
  -- open fault がある間はカウンタを進めず二重起票しない
  let fr2 := applyFailure "c" 0 3 6 11 [ft]
  guard (fr2.created == none && fr2.faultCount == 0)
  -- C7 活性: 3 回連続失敗で故障 task
  let rs := runFailureStreak "c" 3 1 10 [] 3
  guard (rs.1 == 0 && rs.2.2.isSome == true)
  -- tick レベル: 複数 check を逐次処理しても (check, kind, key) ごとに open は 1 件
  let st0 : TickState := ⟨[], 0, []⟩
  let ops : List TickOp :=
    [.events "c1" 20 10 ["a"],
     .events "c2" 20 11 ["a"],
     .failure "c1" 2 3 12,
     .failure "c1" 0 3 13,
     .stagnation "task-stagnation" 14]
  let st1 := runTick ops st0
  guard (openCount st1.tasks "c1" .event "a" == 1)
  guard (openCount st1.tasks "c2" .event "a" == 1)
  guard (openCount st1.tasks "c1" .fault "" == 1)
  guard (openCount st1.tasks "task-stagnation" .stagnation "" == 1)
  guard (st1.created.all (fun t => t.lane == .todo))
  -- C9: 滞留通知の request / updated_at 更新は lane を変えない
  let st2 := runTick [.stagnationUpdate 3 "new request" 15] st1
  guard ((st2.tasks.filter (fun t => t.id == 3)).length == 1)
  guard ((st2.tasks.filter (fun t => t.id == 3)).all (fun t => t.lane == .todo))
  guard ((st2.tasks.filter (fun t => t.id == 3)).all (fun t => t.request == "new request"))
  guard ((st2.tasks.filter (fun t => t.id == 3)).all (fun t => t.updatedAt == 15))
  guard (openCount st2.tasks "task-stagnation" .stagnation "" == 1)
  pure true) == some true

#guard (do
  -- tick 間の活性: 先行 key が上限を消費する反例では、旧前提は成り立つが
  -- 結論 (target が open) は偽で、新しい前提も成り立たない
  let chk := "c"
  let key := "target"
  let cap := 1
  let finishedAt := 10
  let cexTicks : List (List String) := [["first", "target"]]
  guard (cexTicks.isEmpty == false)
  guard (cexTicks.all (fun ks => ks.contains key))
  guard (decide (0 < cap))
  guard (hasOpen ([] : List TaskRecord) chk .event key == false)
  let stCex := runEventTicks chk cap finishedAt cexTicks ⟨[], 0, []⟩
  guard (hasOpen stCex.tasks chk .event key == false)
  guard (hasRoomTick chk cap finishedAt cexTicks ⟨[], 0, []⟩ key == false)
  -- 対象 key が tick の先頭なら、新しい前提が成り立ち、key は起票される
  let okTicks : List (List String) := [[key]]
  guard (hasRoomTick chk cap finishedAt okTicks ⟨[], 0, []⟩ key == true)
  let stOk := runEventTicks chk cap finishedAt okTicks ⟨[], 0, []⟩
  guard (hasOpen stOk.tasks chk .event key == true)
  -- 先行 key が前の tick で起票済みなら、後の tick では抑止され上限を消費しない
  let seed := fileEvents chk cap 0 finishedAt [] ["first"]
  let afterSeedTicks : List (List String) := [["first", "target"]]
  guard (hasRoomTick chk cap finishedAt afterSeedTicks ⟨seed.tasks, 0, []⟩ key == true)
  let stAfterSeed := runEventTicks chk cap finishedAt afterSeedTicks ⟨seed.tasks, 0, []⟩
  guard (hasOpen stAfterSeed.tasks chk .event key == true)
  pure true) == some true

end TickSemantics
