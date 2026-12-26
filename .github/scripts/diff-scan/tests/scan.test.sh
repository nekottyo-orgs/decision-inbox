#!/usr/bin/env bash
# diff-scan の回帰テスト。検査器は、行に LEAK があれば検出する stub に差し替える
set -uo pipefail

SCAN_SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
pass=0 fail=0

cat >"$work/stub" <<'STUB'
#!/usr/bin/env bash
input="$(cat)"
case "${STUB_MODE:-}" in
  exit2) exit 2 ;;
  empty) exit 0 ;;
  unscanned) echo '{"findings":[],"scanned":false}'; exit 0 ;;
  blind) echo '{"findings":[],"scanned":true}'; exit 0 ;;
esac
awk '
  /^\+\+\+ b\// { file = substr($0, 7); next }
  /^\+.*AKIA/ { print file "\tcredential\taws-akid" }
  /^\+.*LEAK/ { print file "\tcredential\tgeneric" }
' <<<"$input" | jq -Rn '{findings: [inputs | split("\t") | {file: .[0], line: 1, class: .[1], rule: .[2], value: "SHOULD-NOT-APPEAR"}], scanned: true}'
STUB
chmod +x "$work/stub"

export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.com GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.com
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null

new_repo() {
  repo="$work/repo-$1"
  git init -q -b main "$repo"
  mkdir -p "$repo/.github/scripts/diff-scan"
  cp "$SCAN_SOURCE/scan.sh" "$SCAN_SOURCE/policy.json" "$repo/.github/scripts/diff-scan/"
  echo 'LEAK が元からある行' >"$repo/existing.txt"
  git -C "$repo" add -A && git -C "$repo" commit -q -m base
  base="$(git -C "$repo" rev-parse HEAD)"
}

commit() {
  printf '%s\n' "$2" >"$repo/$1"
  git -C "$repo" add -A && git -C "$repo" commit -q -m change
}

expect() {
  local want="$1" text="$2" name="$3" rc
  out="$(cd "$repo" && DIFF_SCAN_SCANNER="${SCANNER-$work/stub}" bash .github/scripts/diff-scan/scan.sh example/repo "${BASE:-$base}" HEAD 2>&1)"
  rc=$?
  if [ "$rc" -eq "$want" ] && [[ "$out" == *"$text"* ]] && [[ "$out" != *SHOULD-NOT-APPEAR* ]]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    printf 'NG   %s: 期待 [%s, %s] / 実際 [%s]\n%s\n' "$name" "$want" "$text" "$rc" "$out" >&2
  fi
}

new_repo clean
commit a.txt 'ふつうの行'
expect 0 '検出なし' '足した行に無ければ、元からある行では止めない'
commit 日本語.txt 'LEAK'
expect 1 '日本語.txt:1 credential/generic' '非 ASCII の path の検出を場所つきで出す'
commit 日本語.txt '消した'
expect 1 '日本語.txt:1 credential/generic' '途中の commit で足して消した値も止める'

new_repo merge
git -C "$repo" checkout -q -b topic
commit topic.txt 'ふつうの行'
git -C "$repo" checkout -q main
commit upstream.txt 'LEAK'
base="$(git -C "$repo" rev-parse HEAD)"
git -C "$repo" checkout -q topic
expect 0 '検出なし' 'base 側だけの変更は見ない'
git -C "$repo" merge -q --no-commit main >/dev/null
echo 'LEAK' >"$repo/evil.txt"
git -C "$repo" add -A && git -C "$repo" commit -q -m merge
expect 1 'evil.txt:1 credential/generic' 'merge commit で足した値も止める'
commit evil.txt '消した'
expect 1 'evil.txt:1 credential/generic' 'merge commit で足して後で消した値も止める'
[[ "$out" != *upstream.txt* ]] || { fail=$((fail + 1)); echo 'NG   merge で取り込んだ base の変更を拾った' >&2; }

new_repo conflict
git -C "$repo" checkout -q -b topic
commit same.txt 'topic の行'
git -C "$repo" checkout -q main
commit same.txt 'main の行'
base="$(git -C "$repo" rev-parse HEAD)"
git -C "$repo" checkout -q topic
git -C "$repo" merge -q main >/dev/null 2>&1
commit same.txt 'LEAK'
commit same.txt '消した'
expect 1 'same.txt:1 credential/generic' '競合の解消で足して後で消した値も止める'

new_repo octopus
for name in one two; do
  git -C "$repo" checkout -q -b "$name" main
  commit "$name.txt" 'ふつうの行'
done
git -C "$repo" checkout -q -b topic main
commit topic.txt 'ふつうの行'
git -C "$repo" merge -q one two >/dev/null
expect 2 '親が 3 つ以上' '検査できない merge commit を成功にしない'

new_repo policy
echo >>"$repo/.github/scripts/diff-scan/policy.json"
git -C "$repo" commit -q -am policy
expect 1 'existing.txt:1 credential/generic' '設定を変えた PR では repo 全体を見る'

new_repo script
echo '# 変更' >>"$repo/.github/scripts/diff-scan/scan.sh"
git -C "$repo" commit -q -am script
expect 1 'existing.txt:1 credential/generic' '検査の script を変えた PR でも repo 全体を見る'

new_repo failure
commit a.txt 'ふつうの行'
STUB_MODE=exit2 expect 2 '検査器が失敗した' '検査器の失敗を成功にしない'
STUB_MODE=empty expect 2 '結果を読めない' '空の出力を成功にしない'
STUB_MODE=unscanned expect 2 '結果を読めない' '検査していない結果を成功にしない'
STUB_MODE=blind expect 2 '試験用の鍵を検出しなかった' '何も検出しない検査器を成功にしない'
SCANNER="$work/missing" expect 2 '検査器が失敗した' '検査器が無ければ失敗'
mkdir "$work/bin"
cat >"$work/bin/curl" <<'STUB'
#!/usr/bin/env bash
while [ "$1" != -o ]; do shift; done
echo '別の検査器' >"$2"
STUB
chmod +x "$work/bin/curl"
SCANNER='' PATH="$work/bin:$PATH" expect 2 'sha256 が一致しない' '固定した物と違う検査器を使わない'
BASE=missing expect 2 'base の commit が見つからない' 'base が読めなければ失敗'

printf '結果: pass=%d fail=%d\n' "$pass" "$fail"
[ "$fail" -eq 0 ]
