#!/usr/bin/env bash
# PR で足した行に、鍵・token・実環境の識別子が入っていないかを検査する。
#
# 使い方: scan.sh <owner/name> <base commit> <head commit>
# 終了コード: 0 = 検出なし、1 = 検出あり、2 = 検査できなかった (成功にしない)
#
# - commit ごとの差分と、PR 全体の差分の両方を見る。途中の commit で足して後で消した値も、branch には残るため
# - 除外の設定か検査の script を変えた PR では、repo 全体を検査する。除外の不足をその PR で見つけるため
# - 検出した値は表示しない。CI の log は誰でも読めるため、場所と種類だけを出す
# - 検査器は固定した release を sha256 で照合して使う。PR 側で build した物は使わない。PR で検査器を弱めても通らないようにするため
# - 固定するのは検査器だけで、この script と policy.json は PR 側の内容を使う。除外の足しすぎは検査では分からないので、差分のレビューで見る
set -euo pipefail

SCANNER_URL='https://github.com/nekottyo-orgs/agent-tools/releases/download/secret-scan%2Fv0.1.8/secret-scan-x86_64-unknown-linux-gnu'
SCANNER_SHA256='b28d033bea45f7ed7148b8de5bb13560c88a26a5265576af90e232320ae7d70a'

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
policy="$here/policy.json"

die() {
  printf 'diff-scan: %s\n' "$1" >&2
  exit 2
}

[ "$#" -eq 3 ] || die 'usage: scan.sh <owner/name> <base> <head>'
repo="$1"
base="$(git rev-parse --verify --quiet "$2^{commit}")" || die 'base の commit が見つからない'
head="$(git rev-parse --verify --quiet "$3^{commit}")" || die 'head の commit が見つからない'
merge_base="$(git merge-base "$base" "$head")" || die 'merge-base が見つからない'

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# テストは DIFF_SCAN_SCANNER で差し替える
scanner="${DIFF_SCAN_SCANNER:-}"
if [ -z "$scanner" ]; then
  scanner="$work/secret-scan"
  curl -sSfL --retry 3 -o "$scanner" "$SCANNER_URL" || die '検査器を取得できない'
  printf '%s  %s\n' "$SCANNER_SHA256" "$scanner" | sha256sum -c - >/dev/null || die '検査器の sha256 が一致しない'
  chmod +x "$scanner"
fi

# 検出を「場所 種類」の行で found に足す。scanned が true でない結果は、検査していないので失敗にする
scan() {
  local input="$1" output="$2" result
  result="$("$scanner" --policy "$policy" --repo "$repo" <"$input")" || die '検査器が失敗した'
  jq -e '.scanned == true and (.findings | type == "array")' >/dev/null 2>&1 <<<"$result" || die '検査器の結果を読めない、または repo が設定に無い'
  jq -r '.findings[] | "\(.file):\(.line) \(.class)/\(.rule)" | gsub("[[:cntrl:]]"; "?")' <<<"$result" >>"$output" || die '検査器の結果を読めない'
}

diff_flags=(--unified=0 --diff-filter=d --no-color --no-ext-diff --no-textconv)

# 検査器と設定が働いていることを毎回確かめる。値はこの file 自身が検出されないよう、分けて書く
printf 'diff --git a/diff-scan-canary.txt b/diff-scan-canary.txt\n--- /dev/null\n+++ b/diff-scan-canary.txt\n@@ -0,0 +1 @@\n+%s%s\n' \
  'AKIA' 'Q7ZK2M9XT4WB8RLD' >"$work/canary.diff"
: >"$work/canary.found"
scan "$work/canary.diff" "$work/canary.found"
grep -qx 'diff-scan-canary.txt:1 credential/aws-akid' "$work/canary.found" || die '試験用の鍵を検出しなかった'

: >"$work/found"
commits="$(git rev-list "$merge_base..$head")" || die 'commit の一覧を取れない'
for commit in $commits; do
  parents="$(git rev-list --parents -n 1 "$commit" | wc -w)" || die '親の commit を取れない'
  case "$((parents - 1))" in
    0 | 1) git -c core.quotepath=false diff-tree --root -r -p --no-commit-id "${diff_flags[@]}" "$commit" ;;
    # merge は、merge し直した結果との差分を見る。親との差分では、取り込んだ base の変更まで拾う
    2) git -c core.quotepath=false show --remerge-diff --format= "${diff_flags[@]}" "$commit" ;;
    # 親が 3 つ以上だと --remerge-diff は何も出さない
    *) die '親が 3 つ以上の merge commit は検査できない' ;;
  esac >"$work/commit.diff" || die '差分を取れない'
  scan "$work/commit.diff" "$work/found"
done
git -c core.quotepath=false diff "${diff_flags[@]}" "$merge_base" "$head" >"$work/total.diff" || die '差分を取れない'
scan "$work/total.diff" "$work/found"

if ! git diff --quiet "$merge_base" "$head" -- "$here/scan.sh" "$policy"; then
  echo 'diff-scan: 検査の設定が変わったので、repo 全体を検査する'
  git -c core.quotepath=false diff "${diff_flags[@]}" "$(git hash-object -t tree /dev/null)" "$head" >"$work/tree.diff" || die '差分を取れない'
  scan "$work/tree.diff" "$work/found"
fi

if [ -s "$work/found" ]; then
  echo 'diff-scan: 鍵か識別子の形をした値がある (値は表示しない)'
  sort -u "$work/found"
  echo '本物の鍵なら、まず無効にする。commit を消しても、push した値は読まれたものとして扱う。'
  echo '試験用の値なら、実行時に組み立てるか、.github/scripts/diff-scan/policy.json に path と規則の組で除外を足す。'
  exit 1
fi
echo 'diff-scan: 検出なし'
