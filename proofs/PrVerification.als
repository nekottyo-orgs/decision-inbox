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
// title・change・merged_at・url をまとめた区別 (これらも同一でなければ「同一入力」ではない)
sig Meta {}

sig Row {
  stg : one Content,
  prod : one Content,
  meta : one Meta,
  updated : one Time
}

fun slot[r : Row, e : Env] : Content { e = Stg implies r.stg else r.prod }

// record(r -> r2): 指定 env の内容と meta (title・change・merged_at・url) が同じなら行を変えない。違えば指定 env を置き換え、meta を m にして updated を now にする
pred record[r, r2 : Row, e : Env, c : Content, m : Meta, now : Time] {
  (slot[r, e] = c and r.meta = m) implies same[r, r2]
  else {
    slot[r2, e] = c
    r2.meta = m
    all other : Env - e | slot[r2, other] = slot[r, other]
    r2.updated = now
  }
}

pred same[a, b : Row] { a.stg = b.stg and a.prod = b.prod and a.meta = b.meta and a.updated = b.updated }

// 同じ meta で異なる env の記録は、どちらを先に適用しても両方残る (updated は最後に書いた時刻なので比べない)
assert DifferentEnvsCommuteAndBothSurvive {
  all r, a, b, x, y : Row, c1, c2 : Content, m : Meta, t1, t2, t3, t4 : Time |
    (record[r, a, Stg, c1, m, t1] and record[a, b, Prod, c2, m, t2] and
     record[r, x, Prod, c2, m, t3] and record[x, y, Stg, c1, m, t4]) implies
      (b.stg = c1 and b.prod = c2 and y.stg = c1 and y.prod = c2)
}

// 同一入力 (env の内容・meta とも同じ) の再記録は行を一切変えない (updated_at も)
assert SameInputIsIdempotent {
  all r, r2, r3 : Row, e : Env, c : Content, m : Meta, t1, t2 : Time |
    (record[r, r2, e, c, m, t1] and record[r2, r3, e, c, m, t2]) implies same[r2, r3]
}

// 指定していない env は変わらない
assert OtherEnvKept {
  all r, r2 : Row, e : Env, c : Content, m : Meta, t : Time |
    record[r, r2, e, c, m, t] implies (all other : Env - e | slot[r2, other] = slot[r, other])
}

check DifferentEnvsCommuteAndBothSurvive for 6 Row, 3 Content, 2 Meta, 4 Time expect 0
check SameInputIsIdempotent for 6 Row, 3 Content, 2 Meta, 4 Time expect 0
check OtherEnvKept for 6 Row, 3 Content, 2 Meta, 4 Time expect 0

// 非自明性: 異なる内容を 2 つの env に実際に書き込む列が存在する (表明が空虚に成り立っていない)
run BothEnvsWritten {
  some r, a, b : Row, c1, c2 : Content, m : Meta, t1, t2 : Time |
    c1 != c2 and r.stg != c1 and a.prod != c2 and record[r, a, Stg, c1, m, t1] and record[a, b, Prod, c2, m, t2] and b.updated = t2
} for 4 Row, 3 Content, 2 Meta, 3 Time expect 1
