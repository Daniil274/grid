#!/usr/bin/env bash
# Регрессия безопасного раннего отказа: без обязательных параметров setup.sh и
# live-auth.sh завершаются ошибкой до любых привилегированных действий и не
# создают STATE/WORK. Домен и пути конкретной инсталляции задаются снаружи.
set -euo pipefail
HERE=$(cd "$(dirname "$0")/.." && pwd)
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
fail=0
ok(){ echo "PASS $*"; }
bad(){ echo "FAIL $*"; fail=1; }

# Запуск с полностью очищенными обязательными переменными.
run_clean() {
  env -u SERVER_NAME -u ORIGIN -u CORS_ORIGINS -u TLS_CERT -u TLS_KEY "$@"
}

# -- setup.sh: пустая конфигурация -- ранний отказ, ничего не создано --------
state="$WORK/setup-state"
err="$WORK/setup.err"
if STATE="$state" run_clean "$HERE/setup.sh" > /dev/null 2>"$err"; then
  bad "setup.sh without settings must fail"
else
  ok "setup.sh without settings fails"
fi
for v in SERVER_NAME CORS_ORIGINS TLS_CERT TLS_KEY; do
  grep -q "$v" "$err" && ok "setup.sh names missing $v" || bad "setup.sh did not name $v"
done
[ ! -e "$state" ] && ok "setup.sh created no STATE" || bad "setup.sh created STATE before refusing"

# -- setup.sh: частичная конфигурация и пустое значение тоже отказ ----------
err="$WORK/setup-partial.err"
if STATE="$state" run_clean env SERVER_NAME=grid.test CORS_ORIGINS=https://grid.test \
    TLS_CERT=/nonexistent TLS_KEY= "$HERE/setup.sh" > /dev/null 2>"$err"; then
  bad "setup.sh with empty TLS_KEY must fail"
else
  ok "setup.sh with empty TLS_KEY fails"
fi
grep -q 'TLS_KEY' "$err" && ok "setup.sh names empty TLS_KEY" || bad "setup.sh did not name TLS_KEY"
[ ! -e "$state" ] && ok "setup.sh created no STATE on partial config" || bad "setup.sh created STATE on partial config"

# -- live-auth.sh: обязательные параметры также проверяются до trap/mkdir ---
lstate="$WORK/live-state"; lwork="$WORK/live-work"
err="$WORK/live.err"
if STATE="$lstate" WORK="$lwork" run_clean "$HERE/tests/live-auth.sh" > /dev/null 2>"$err"; then
  bad "live-auth.sh without settings must fail"
else
  ok "live-auth.sh without settings fails"
fi
for v in SERVER_NAME ORIGIN TLS_CERT TLS_KEY; do
  grep -q "$v" "$err" && ok "live-auth.sh names missing $v" || bad "live-auth.sh did not name $v"
done
[ ! -e "$lstate" ] && ok "live-auth.sh created no STATE" || bad "live-auth.sh created STATE before refusing"
[ ! -e "$lwork" ] && ok "live-auth.sh created no WORK" || bad "live-auth.sh created WORK before refusing"

# -- verify.sh не требует SERVER_NAME: переменная не должна быть unbound -----
verr="$WORK/verify.err"
if run_clean env LIVE_CHECK=0 NS=bbr-no-such-ns STATE="$WORK/no-state" \
    "$HERE/verify.sh" > "$WORK/verify.out" 2>"$verr"; then
  bad "verify.sh without namespace unexpectedly passed"
else
  ok "verify.sh runs without SERVER_NAME and fails on missing namespace"
fi
grep -qi 'unbound variable\|SERVER_NAME' "$verr" && bad "verify.sh requires SERVER_NAME" || ok "verify.sh needs no SERVER_NAME"

echo "---"
[ "$fail" = 0 ] && echo "early-refusal: all checks passed" || echo "early-refusal: FAILURES"
exit "$fail"
