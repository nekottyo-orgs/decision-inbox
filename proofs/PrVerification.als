// merge 後の確認の記録 (pr_verifications 表の 1 行) の置換モデル
// 対象: Store.record_pr_verification が env 単位で行を置き換えること。
//       異なる env の記録は適用順によらず両方残る。同一入力の再記録は行を変えない (updated_at も)。
// 前提: BEGIN IMMEDIATE が書き込みを直列化するので、並行する記録は何らかの順序で 1 つずつ適用される。
//       モデルはその順序を全て (2 件なら 2 通り) 比べる。

abstract sig Env {}
one sig Stg, Prod extends Env {}

// env の内容 (JSON) と時刻は区別だけを持つ。NULL (記録なし) も内容の 1 つとして扱う
sig Content {}
sig Time {}

sig Row {
  stg : one Content,
  prod : one Content,
  updated : one Time
}

fun slot[r : Row, e : Env] : Content { e = Stg implies r.stg else r.prod }

// record(r -> r2): 指定 env が同じ内容なら行を変えない。違えばその env だけ置き換えて updated を now にする
pred record[r, r2 : Row, e : Env, c : Content, now : Time] {
  slot[r, e] = c implies same[r, r2]
  else {
    slot[r2, e] = c
    all other : Env - e | slot[r2, other] = slot[r, other]
    r2.updated = now
  }
}

pred same[a, b : Row] { a.stg = b.stg and a.prod = b.prod and a.updated = b.updated }

// 異なる env の記録は、どちらを先に適用しても両方残る (updated は最後に書いた時刻なので比べない)
assert DifferentEnvsCommuteAndBothSurvive {
  all r, a, b, x, y : Row, c1, c2 : Content, t1, t2, t3, t4 : Time |
    (record[r, a, Stg, c1, t1] and record[a, b, Prod, c2, t2] and
     record[r, x, Prod, c2, t3] and record[x, y, Stg, c1, t4]) implies
      (b.stg = c1 and b.prod = c2 and y.stg = c1 and y.prod = c2)
}

// 同一入力の再記録は行を一切変えない (updated_at も)
assert SameInputIsIdempotent {
  all r, r2, r3 : Row, e : Env, c : Content, t1, t2 : Time |
    (record[r, r2, e, c, t1] and record[r2, r3, e, c, t2]) implies same[r2, r3]
}

// 指定していない env は変わらない
assert OtherEnvKept {
  all r, r2 : Row, e : Env, c : Content, t : Time |
    record[r, r2, e, c, t] implies (all other : Env - e | slot[r2, other] = slot[r, other])
}

check DifferentEnvsCommuteAndBothSurvive for 6 Row, 3 Content, 4 Time expect 0
check SameInputIsIdempotent for 6 Row, 3 Content, 4 Time expect 0
check OtherEnvKept for 6 Row, 3 Content, 4 Time expect 0

// 非自明性: 異なる内容を 2 つの env に実際に書き込む列が存在する (表明が空虚に成り立っていない)
run BothEnvsWritten {
  some r, a, b : Row, c1, c2 : Content, t1, t2 : Time |
    c1 != c2 and r.stg != c1 and a.prod != c2 and record[r, a, Stg, c1, t1] and record[a, b, Prod, c2, t2] and b.updated = t2
} for 4 Row, 3 Content, 3 Time expect 1
