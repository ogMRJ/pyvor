#!/bin/sh
# Pyvor regression suite: examples, unit tests, and the tier-1 bug fixes
# (list copy semantics, print spacing, definite assignment, checked
# overflow, StringBuilder). Run from the repo root:  sh tests/run_regression.sh
set -u
cd "$(dirname "$0")/.." || exit 1
PV="${PYVOR:-./pyvor}"
fail=0
check() { # name, expected_status(0/nonzero), command...
    name="$1"; want="$2"; shift 2
    "$@" >/tmp/pv_reg_out.txt 2>/tmp/pv_reg_err.txt
    st=$?
    if [ "$want" = "0" ] && [ "$st" -ne 0 ]; then echo "FAIL $name (exit $st)"; cat /tmp/pv_reg_err.txt; fail=1; return; fi
    if [ "$want" != "0" ] && [ "$st" -eq 0 ]; then echo "FAIL $name (expected failure, got exit 0)"; fail=1; return; fi
    echo "PASS $name"
}

if command -v python3 >/dev/null 2>&1 && [ -f pyvor.py ]; then
    python3 -m py_compile pyvor.py || fail=1
fi

for f in examples/*.pv; do
    check "example $f" 0 "$PV" run "$f"
done

check "unit tests" 0 "$PV" test tests/test_tier1.pv

# print spacing: print(1, 2, 3) must be "1 2 3"
printf 'print(1, 2, 3)\n' > /tmp/pv_t_print.pv
"$PV" run /tmp/pv_t_print.pv > /tmp/pv_t_print.out 2>/dev/null
if tr -d '\r' < /tmp/pv_t_print.out | grep -qx "1 2 3"; then echo "PASS print spacing"; else echo "FAIL print spacing: $(cat /tmp/pv_t_print.out)"; fail=1; fi

# definite assignment: set only inside a false if must not compile
printf 'if False:\n    x = 5\nprint(x)\n' > /tmp/pv_t_def.pv
check "definite assignment (if)" nonzero "$PV" check /tmp/pv_t_def.pv

# declared but never assigned must not compile
printf 'x: int\nprint(x)\n' > /tmp/pv_t_def2.pv
check "definite assignment (declared)" nonzero "$PV" check /tmp/pv_t_def2.pv

# overflow: checked by default (runtime abort), wraps with --overflow=wrap
printf 'x = 4611686018427387904\nprint(x + x)\n' > /tmp/pv_t_over.pv
check "overflow checked" nonzero "$PV" run /tmp/pv_t_over.pv
"$PV" build /tmp/pv_t_over.pv -o /tmp/pv_t_over_wrap --overflow=wrap >/dev/null 2>&1
if [ "$(/tmp/pv_t_over_wrap)" = "-9223372036854775808" ]; then echo "PASS overflow wrap opt-out"; else echo "FAIL overflow wrap opt-out"; fail=1; fi

# list aliasing must copy (no shared backing store)
printf 'a = [1, 2]\nb = a\nb.append(3)\nprint(len(a))\nprint(len(b))\n' > /tmp/pv_t_alias.pv
"$PV" run /tmp/pv_t_alias.pv > /tmp/pv_t_alias.out 2>/dev/null
_a=$(sed -n '1p' /tmp/pv_t_alias.out | tr -d '\r')
_b=$(sed -n '2p' /tmp/pv_t_alias.out | tr -d '\r')
if [ "$_a" = "2" ] && [ "$_b" = "3" ]; then echo "PASS list copy semantics"; else echo "FAIL list copy semantics: $(cat /tmp/pv_t_alias.out)"; fail=1; fi

if [ "$fail" -eq 0 ]; then echo "ALL REGRESSION CHECKS PASSED"; else echo "REGRESSION FAILURES PRESENT"; exit 1; fi
