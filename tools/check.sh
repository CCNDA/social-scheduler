#!/bin/bash
# Local & CI pre-release check script. Run from repository root: bash tools/check.sh
set -u
shopt -s nullglob
cd "$(dirname "$0")/.." || exit 1
fail=0

echo "== 1. PHP syntax (php -l, if .php files exist)"
mapfile -t php_files < <(git ls-files -co --exclude-standard -- '*.php' 2>/dev/null)
if [ ${#php_files[@]} -gt 0 ]; then
  for f in "${php_files[@]}"; do
    out=$(php -l "$f" 2>&1) || { echo "  ✗ $f"; printf '%s\n' "$out" | sed 's/^/      /'; fail=1; }
  done
  echo "  Checked ${#php_files[@]} .php file(s)"
else
  echo "  Skipped (no .php files yet in W1 spec phase)"
fi

echo "== 2. PHP tests (tests/test_*.php)"
php_tests=(tests/test_*.php)
for t in "${php_tests[@]}"; do
  out=$(php "$t" 2>&1); rc=$?
  if [ $rc -eq 0 ]; then echo "  ✓ $t"; else echo "  ✗ $t (exit $rc)"; printf '%s\n' "$out" | tail -20 | sed 's/^/      /'; fail=1; fi
done

echo "== 3. Python tests (tests/test_*.py)"
py_tests=(tests/test_*.py)
if [ ${#py_tests[@]} -eq 0 ]; then echo "  ✗ No tests/test_*.py found"; fail=1; fi
PYBIN=$(command -v python3 || command -v python || true)
if [ -z "$PYBIN" ]; then
  echo "  ✗ Neither python3 nor python found"; fail=1
else
  for t in "${py_tests[@]}"; do
    out=$("$PYBIN" "$t" 2>&1); rc=$?
    if [ $rc -eq 0 ]; then echo "  ✓ $t"; else echo "  ✗ $t (exit $rc)"; printf '%s\n' "$out" | tail -20 | sed 's/^/      /'; fail=1; fi
  done
fi

echo "== 4. VERSION & CHANGELOG consistency"
v=$(tr -d '[:space:]' < VERSION 2>/dev/null); v=${v#v}
if [ -z "$v" ]; then echo "  ✗ VERSION is empty"; fail=1
elif grep -qF "## [$v]" CHANGELOG.md; then echo "  ✓ CHANGELOG.md contains section ## [$v]"
else echo "  ✗ CHANGELOG.md missing section ## [$v]"; fail=1; fi

echo "== 5. Guard against tracked local secrets/overrides"
tracked_local=$(git ls-files -- '.env' '.env.*' 'config/local/*' 'state/*' '*.sqlite' '*.token' '*.key' '*.pat' 2>/dev/null | grep -vE '^(\.env\.example|config/local/\.gitkeep)$' || true)
if [ -n "$tracked_local" ]; then
  echo "  ✗ Forbidden local/secret file(s) tracked in git:"
  printf '%s\n' "$tracked_local" | sed 's/^/      /'
  fail=1
else
  echo "  ✓ No local override or secret files tracked"
fi

echo
if [ $fail -ne 0 ]; then echo "FAILED"; exit 1; fi
echo "ALL CHECKS PASSED"; exit 0
