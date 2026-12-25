#!/bin/bash
# Local & CI pre-release check script. Run from repository root: bash tools/check.sh
set -u
shopt -s nullglob
cd "$(dirname "$0")/.." || exit 1
fail=0

PHP_BIN="${PHP_BIN:-php}"

echo "== 1. PHP syntax & extensions (php -l, pdo_sqlite, gd)"
mapfile -t php_files < <(git ls-files -co --exclude-standard -- '*.php' 2>/dev/null)
if [ ${#php_files[@]} -gt 0 ]; then
  if ! command -v "$PHP_BIN" >/dev/null 2>&1; then
    echo "  ✗ PHP binary not found ($PHP_BIN)"
    fail=1
  else
    mods=$("$PHP_BIN" -m 2>/dev/null || true)
    for ext in pdo_sqlite gd mbstring; do
      if ! printf '%s\n' "$mods" | grep -iq "^${ext}$"; then
        echo "  ✗ Missing required PHP extension: ${ext}"
        fail=1
      fi
    done
    for f in "${php_files[@]}"; do
      out=$("$PHP_BIN" -l "$f" 2>&1) || { echo "  ✗ $f"; printf '%s\n' "$out" | sed 's/^/      /'; fail=1; }
    done
    echo "  Checked ${#php_files[@]} .php file(s) with $("$PHP_BIN" -v | head -n1)"
  fi
else
  echo "  Skipped (no .php files yet)"
fi

echo "== 2. PHP tests (tests/test_*.php)"
php_tests=(tests/test_*.php)
if [ ${#php_tests[@]} -gt 0 ]; then
  if ! command -v "$PHP_BIN" >/dev/null 2>&1; then
    echo "  ✗ PHP binary not found ($PHP_BIN)"
    fail=1
  else
    for t in "${php_tests[@]}"; do
      out=$("$PHP_BIN" "$t" 2>&1); rc=$?
      if [ $rc -eq 0 ]; then echo "  ✓ $t"; else echo "  ✗ $t (exit $rc)"; printf '%s\n' "$out" | tail -20 | sed 's/^/      /'; fail=1; fi
    done
  fi
fi

echo "== 3. JavaScript syntax (node --check, if available)"
mapfile -t js_files < <(git ls-files -co --exclude-standard -- 'public/assets/*.js' 2>/dev/null)
if [ ${#js_files[@]} -gt 0 ] && command -v node >/dev/null 2>&1; then
  for jf in "${js_files[@]}"; do
    out=$(node --check "$jf" 2>&1) || { echo "  ✗ $jf"; printf '%s\n' "$out" | sed 's/^/      /'; fail=1; }
  done
  echo "  Checked ${#js_files[@]} .js file(s)"
fi
js_tests=(tests/test_*.js)
if [ ${#js_tests[@]} -gt 0 ]; then
  if ! command -v node >/dev/null 2>&1; then
    echo "  ✗ node not found (required for tests/test_*.js)"
    fail=1
  else
    for t in "${js_tests[@]}"; do
      out=$(node "$t" 2>&1); rc=$?
      if [ $rc -eq 0 ]; then echo "  ✓ $t"; else echo "  ✗ $t (exit $rc)"; printf '%s\n' "$out" | tail -20 | sed 's/^/      /'; fail=1; fi
    done
  fi
fi

echo "== 4. Python tests (tests/test_*.py)"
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

echo "== 5. VERSION & CHANGELOG consistency"
v=$(tr -d '[:space:]' < VERSION 2>/dev/null); v=${v#v}
if [ -z "$v" ]; then echo "  ✗ VERSION is empty"; fail=1
elif grep -qF "## [$v]" CHANGELOG.md; then echo "  ✓ CHANGELOG.md contains section ## [$v]"
else echo "  ✗ CHANGELOG.md missing section ## [$v]"; fail=1; fi

echo "== 6. Guard against tracked local secrets/overrides"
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
