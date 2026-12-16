#!/usr/bin/env sh
# tinyquery installer for Linux and macOS.
#
#   curl -fsSL https://raw.githubusercontent.com/dieggoggb/tinyquery/main/install.sh | sh
#
# Or from a clone:  ./install.sh
#
# Installs into $TINYQUERY_PREFIX (default ~/.local):
#   ~/.local/share/tinyquery/   the source
#   ~/.local/bin/tinyquery      a small launcher script
set -eu

REPO="${TINYQUERY_REPO:-https://github.com/dieggoggb/tinyquery}"
BRANCH="${TINYQUERY_BRANCH:-main}"
PREFIX="${TINYQUERY_PREFIX:-$HOME/.local}"
SHARE="$PREFIX/share/tinyquery"
BIN="$PREFIX/bin"

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

# 1. Find Python 3.8+ ------------------------------------------------------------
PY=""
for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1 &&
       "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' 2>/dev/null; then
        PY="$(command -v "$candidate")"
        break
    fi
done
[ -n "$PY" ] || die "Python 3.8 or newer is required (https://www.python.org/downloads/)"
say "using $("$PY" -c 'import sys; print("Python " + sys.version.split()[0])') at $PY"

# 2. Get the source: local checkout or download ------------------------------------
TMP=""
cleanup() { if [ -n "$TMP" ]; then rm -rf "$TMP"; fi; }
trap cleanup EXIT INT TERM

SCRIPT_DIR=""
case "$0" in
    */install.sh) SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)" ;;
esac

if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/tinyquery/engine.py" ]; then
    SRC="$SCRIPT_DIR"
    say "installing from local checkout $SRC"
else
    TMP="$(mktemp -d)"
    URL="$REPO/archive/refs/heads/$BRANCH.tar.gz"
    say "downloading $URL"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "$URL" -o "$TMP/src.tar.gz"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$TMP/src.tar.gz" "$URL"
    else
        die "curl or wget is required to download tinyquery"
    fi
    tar -xzf "$TMP/src.tar.gz" -C "$TMP"
    SRC="$(find "$TMP" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
    [ -f "$SRC/tinyquery/engine.py" ] || die "downloaded archive does not look like tinyquery"
fi

# 3. Copy files and write the launcher ------------------------------------------------
case "$SHARE" in
    */tinyquery) ;;
    *) die "refusing to install into unexpected directory: $SHARE" ;;
esac
rm -rf "$SHARE"
mkdir -p "$SHARE" "$BIN"
cp -R "$SRC/tinyquery" "$SRC/tinyquery.py" "$SRC/LICENSE" "$SHARE/"
[ -d "$SRC/examples" ] && cp -R "$SRC/examples" "$SHARE/"
find "$SHARE" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true

cat > "$BIN/tinyquery" <<EOF
#!/usr/bin/env sh
exec "$PY" "$SHARE/tinyquery.py" "\$@"
EOF
chmod +x "$BIN/tinyquery"

# 4. Verify --------------------------------------------------------------------------
"$BIN/tinyquery" --version >/dev/null || die "installed, but tinyquery failed to run"
ok "installed $("$BIN/tinyquery" --version) to $BIN/tinyquery"

case ":$PATH:" in
    *":$BIN:"*) ;;
    *)
        printf '\n%s is not on your PATH. Add this line to your shell profile:\n' "$BIN"
        printf '    export PATH="%s:$PATH"\n\n' "$BIN"
        ;;
esac

printf 'try it:\n    tinyquery "SELECT dept, AVG(salary) FROM %s/examples/employees.csv GROUP BY dept"\n' "$SHARE"
