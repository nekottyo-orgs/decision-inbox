// Cue の外の画面 (同期する plugin) から来る回答を、revision と取り消し回数で照合するモデル
// 対象: 判断 1 件。Store.answer の照合、Store.undo / update / withdraw と、判断を質問として写して回答を戻す同期の手順。
// 質問は同じ key で引くと閉じた後でも同じ 1 件が返り、同期は送信の記録を持たない。
// 前提: BEGIN IMMEDIATE が Cue の書き込みを直列化するので、1 step に 1 つの操作だけが起きる。
//       同期と画面が読んだ内容は、使う時点では古いことがある。送った回答は遅れる・消える・2 回届くことがある。
// 範囲外: claim の後の処理 (ClaimLease.lean)。取り消しは claim の前だけなので、claim は取り消しを減らす方向にしか働かない。

open util/ordering[N]

// revision と取り消し回数の値 (scope 3 なら 0..2)
sig N {}

// 実装が守る 5 つの検査。1 つずつ外した形で、表明が破れることも確かめる
enum Rule { MatchUndo, MatchRevision, RefuseAnswered, KeyHasUndo, CloseOnlyOlder }
one sig Impl { rules : set Rule }

enum Status { Open, Answered, Declined, Closed }

// 出した時点の revision と取り消し回数を持つ質問。st が無ければまだ出していない
sig Question { qrev, qundo : one N, var st : lone Status }
fact OneQuestionPerKey { all r, u : N | one q : Question | q.qrev = r and q.qundo = u }

one sig Local {}  // Cue の Web / TUI / CLI での回答

one sig Cue {
  var rev, undo : one N,
  var ans : lone (Question + Local),
  var withdrawn : lone Local
}
// 同期が最後に読んだ未回答の判断。無ければ空
one sig Sync { var srev, sundo : lone N }
// 画面が最後に読んだ判断。回答済み・取り下げ済みでも読む (vdone)
one sig Page { var vrev, vundo : lone N, var vdone : lone Local }
// 送信中の回答: どの質問の回答を、どの revision と取り消し回数で送ったか
one sig Net { var flight : Question -> N -> N }

pred undecided { no Cue.ans and no Cue.withdrawn }
pred current[q : Question] { q.qrev = Cue.rev and q.qundo = Cue.undo }

pred sameCue { rev' = rev and undo' = undo and ans' = ans and withdrawn' = withdrawn }
pred sameSync { srev' = srev and sundo' = sundo }
pred samePage { vrev' = vrev and vundo' = vundo and vdone' = vdone }
pred sameNet { flight' = flight }
pred sameSt { st' = st }
pred setSt[q : Question, s : Status] { st' = st ++ q -> s }

pred init {
  Cue.rev = first and Cue.undo = first and no ans and no withdrawn
  no st and no srev and no sundo and no vrev and no vundo and no vdone and no flight
}

// --- Cue の画面での操作
pred localAnswer { undecided and ans' = Cue -> Local and rev' = rev and undo' = undo and withdrawn' = withdrawn
  sameSync and samePage and sameNet and sameSt }
pred undoAnswer { some Cue.ans and some next[Cue.undo] and no ans' and undo' = Cue -> next[Cue.undo] and rev' = rev and withdrawn' = withdrawn
  sameSync and samePage and sameNet and sameSt }
pred update { undecided and some next[Cue.rev] and rev' = Cue -> next[Cue.rev] and undo' = undo and ans' = ans and withdrawn' = withdrawn
  sameSync and samePage and sameNet and sameSt }
pred withdraw { undecided and withdrawn' = Cue -> Local and rev' = rev and undo' = undo and ans' = ans
  sameSync and samePage and sameNet and sameSt }

// --- 同期。読む、質問を引く、回答を送る、の間に他の操作が入る
pred syncRead {
  (undecided implies (srev' = Sync -> Cue.rev and sundo' = Sync -> Cue.undo) else (no srev' and no sundo'))
  sameCue and samePage and sameNet and sameSt }
// key で引いた質問。key に取り消し回数が無ければ、同じ revision で先に出した質問が返る
pred found[q : Question] {
  some Sync.srev and q.qrev = Sync.srev
  let earlier = { p : Question | p.qrev = Sync.srev and some p.st } |
    (KeyHasUndo in Impl.rules or no earlier) implies q.qundo = Sync.sundo else q in earlier
}
pred raise[q : Question] { found[q] and no q.st and setSt[q, Open] and sameCue and sameSync and samePage and sameNet }
pred send[q : Question] { found[q] and q.st = Answered and flight' = flight + Net -> q -> Sync.srev -> Sync.sundo
  sameCue and sameSync and samePage and sameSt }
// 停止と再開。送信の記録を持たないので、失うのは読んだ内容だけ
pred crash { some srev and no srev' and no sundo' and sameCue and samePage and sameNet and sameSt }

// --- 届く。応答が失われると同じ回答がもう一度届きうるので、届いても消えるとは限らない
pred accepts[r, u : N] {
  no Cue.withdrawn
  RefuseAnswered in Impl.rules implies no Cue.ans
  MatchRevision in Impl.rules implies r = Cue.rev
  MatchUndo in Impl.rules implies u = Cue.undo
}
pred deliver[q : Question, r, u : N] {
  q -> r -> u in Net.flight
  (accepts[r, u] implies ans' = Cue -> q else ans' = ans) and rev' = rev and undo' = undo and withdrawn' = withdrawn
  (sameNet or flight' = flight - Net -> q -> r -> u)
  sameSync and samePage and sameSt }
pred lose { some q : Question, r, u : N | q -> r -> u in Net.flight and flight' = flight - Net -> q -> r -> u
  sameCue and sameSync and samePage and sameSt }

// --- 人と、開いている画面
pred human[q : Question, s : Status] { q.st = Open and s in Answered + Declined and setSt[q, s] and sameCue and sameSync and samePage and sameNet }
pred pageRead { vrev' = Page -> Cue.rev and vundo' = Page -> Cue.undo and (undecided implies no vdone' else vdone' = Page -> Local)
  sameCue and sameSync and sameNet and sameSt }
// 読んだ内容より古い質問か、読んだ内容と同じバージョンで回答済み・取り下げ済みの質問だけを閉じる。
// 「読んだ内容と違えば閉じる」では、画面が読んだ後に出た新しい質問を閉じてしまう
pred obsolete[q : Question] {
  some Page.vrev
  CloseOnlyOlder in Impl.rules
    implies (lt[q.qrev, Page.vrev] or lt[q.qundo, Page.vundo] or (q.qrev = Page.vrev and q.qundo = Page.vundo and some Page.vdone))
    else (q.qrev != Page.vrev or q.qundo != Page.vundo or some Page.vdone)
}
pred close[q : Question] { q.st = Open and obsolete[q] and setSt[q, Closed] and sameCue and sameSync and samePage and sameNet }

pred stutter { sameCue and sameSync and samePage and sameNet and sameSt }

pred cueStep { localAnswer or undoAnswer or update or withdraw }
pred step {
  cueStep or syncRead or crash or lose or pageRead or stutter
  or (some q : Question | raise[q] or send[q] or close[q] or (some s : Status | human[q, s]) or (some r, u : N | deliver[q, r, u]))
}
fact Trace { init and always step }

// --- 安全性
pred enters[q : Question] { Cue.ans != q and Cue.ans' = q }

// 入る回答は、質問を出した時点の revision と取り消し回数のもの
pred OnlyCurrentAnswerEnters { always all q : Question | enters[q] implies current[q] }
// 1 つの質問の回答は多くて 1 回入る。取り消した回答は戻らない
pred EntersAtMostOnce { always all q : Question | enters[q] implies after always not enters[q] }
// 確定した回答は、取り消し以外で変わらない
pred AnswerIsNotOverwritten { always (some Cue.ans implies (ans' = ans or (no ans' and undo' = Cue -> next[Cue.undo]))) }
// 未回答の判断の今のバージョンの質問を、画面が閉じない
pred CurrentQuestionIsNotClosed { always all q : Question | (undecided and current[q]) implies q.st != Closed }

pred allRules { Impl.rules = Rule }
assert Safety { allRules implies (OnlyCurrentAnswerEnters and EntersAtMostOnce and AnswerIsNotOverwritten and CurrentQuestionIsNotClosed) }

// --- 活性。Cue の操作・停止・紛失がいつか止み、動ける操作がいつか動くなら
pred fair {
  eventually always not (cueStep or crash or lose)
  always eventually syncRead
  always eventually pageRead
  all q : Question {
    (always eventually (found[q] and no q.st)) implies always eventually raise[q]
    (always eventually (found[q] and q.st = Answered)) implies always eventually send[q]
    (always eventually (q.st = Open and obsolete[q])) implies always eventually close[q]
    all r, u : N | (always eventually q -> r -> u in Net.flight) implies always eventually deliver[q, r, u]
  }
}
// 未回答のままなら、今のバージョンの質問が人を待っているか、人が断っている。人が答えていればいつか Cue に入る。古い質問は残らない
pred settles {
  eventually always (undecided implies some q : Question | current[q] and some q.st and q.st in Open + Declined)
  eventually always no q : Question | q.st = Open and not (undecided and current[q])
}
assert Liveness { (allRules and fair) implies settles }

check Safety for 9 Question, 3 N, 12 steps expect 0
check Liveness for 4 Question, 2 N, 10 steps expect 0

// 検査を 1 つずつ外すと表明が破れる (モデルが順序を実際に探している)
run WithoutMatchUndo { Impl.rules = Rule - MatchUndo and not OnlyCurrentAnswerEnters } for 4 Question, 2 N, 10 steps expect 1
run WithoutMatchRevision { Impl.rules = Rule - MatchRevision and not OnlyCurrentAnswerEnters } for 4 Question, 2 N, 10 steps expect 1
run WithoutRefuseAnswered { Impl.rules = Rule - RefuseAnswered and not AnswerIsNotOverwritten } for 4 Question, 2 N, 10 steps expect 1
run WithoutKeyHasUndo { Impl.rules = Rule - KeyHasUndo and not OnlyCurrentAnswerEnters } for 4 Question, 2 N, 10 steps expect 1
run WithoutCloseOnlyOlder { Impl.rules = Rule - CloseOnlyOlder and not CurrentQuestionIsNotClosed } for 4 Question, 2 N, 10 steps expect 1
// key に取り消し回数が無いと、取り消した後の質問が出ず、判断が人を待たないまま残る
run WithoutKeyHasUndoStuck { Impl.rules = Rule - KeyHasUndo and fair and not settles } for 4 Question, 2 N, 10 steps expect 1
// 取り消した回答がもう一度入る (MatchUndo を足す前の Cue に、記録を持たない同期をつないだ形)
run UndoneAnswerReturns { Impl.rules = Rule - MatchUndo and not EntersAtMostOnce } for 4 Question, 2 N, 10 steps expect 1

// 非自明性: 全部の検査がある形で、取り消しの後に出し直した質問の回答が入る。活性の前提も満たせる
run AnswerAfterUndo { allRules and eventually (Cue.undo != first and some q : Question | enters[q]) } for 4 Question, 2 N, 10 steps expect 1
run FairTraceExists { allRules and fair and eventually (some q : Question | enters[q]) } for 4 Question, 2 N, 10 steps expect 1
