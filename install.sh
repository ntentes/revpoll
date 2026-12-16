#!/bin/sh
# Install revpoll, its pre-tool-use hook and its agent skills.
#
#   curl -LsSf https://raw.githubusercontent.com/ntentes/revpoll/main/install.sh | sh
#
# Options (after `sh -s --` when piping, or as environment variables):
#   --agent NAME     hook for claude-code (default), codex or copilot   REVPOLL_AGENT
#   --no-hook        do not run `revpoll install-hook`                  REVPOLL_NO_HOOK=1
#   --no-skills      do not install the agent skills                    REVPOLL_NO_SKILLS=1
#   --ref REF        install this branch, tag or commit (default: main)  REVPOLL_REF
#   --skills-dir DIR where skills go (claude-code default: ~/.claude/skills) REVPOLL_SKILLS_DIR
#
# For example: curl -LsSf .../install.sh | sh -s -- --agent codex --no-skills
#
# It installs with uv if present, else pipx, else `python3 -m pip install --user`.
# Running it again upgrades revpoll; your ledger and baseline in ~/.revpoll are kept.

set -eu

REPO="ntentes/revpoll"
REF="${REVPOLL_REF:-main}"
AGENT="${REVPOLL_AGENT:-claude-code}"
NO_HOOK="${REVPOLL_NO_HOOK:-}"
NO_SKILLS="${REVPOLL_NO_SKILLS:-}"
SKILLS_DIR="${REVPOLL_SKILLS_DIR:-}"
SKILLS="roborev-dual-review revpoll-compare-report"

usage() {
  cat <<'USAGE'
Install revpoll, its hook and its agent skills.
  curl -LsSf https://raw.githubusercontent.com/ntentes/revpoll/main/install.sh | sh -s -- [options]
Options (or environment variables):
  --agent NAME      hook for claude-code (default), codex or copilot   REVPOLL_AGENT
  --no-hook         do not run 'revpoll install-hook'                  REVPOLL_NO_HOOK=1
  --no-skills       do not install the agent skills                    REVPOLL_NO_SKILLS=1
  --ref REF         branch, tag or commit to install (default: main)   REVPOLL_REF
  --skills-dir DIR  where skills go (default for claude-code: ~/.claude/skills)  REVPOLL_SKILLS_DIR
USAGE
}
say() { printf 'revpoll install: %s\n' "$*"; }
die() { printf 'revpoll install: %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --agent) [ $# -ge 2 ] || die "--agent needs a name"; AGENT="$2"; shift 2 ;;
    --no-hook) NO_HOOK=1; shift ;;
    --no-skills) NO_SKILLS=1; shift ;;
    --ref) [ $# -ge 2 ] || die "--ref needs a value"; REF="$2"; shift 2 ;;
    --skills-dir) [ $# -ge 2 ] || die "--skills-dir needs a path"; SKILLS_DIR="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown option: $1" ;;
  esac
done

case "$AGENT" in
  claude-code|codex|copilot) ;;
  *) die "--agent must be claude-code, codex or copilot, not '$AGENT'" ;;
esac
case "$REF" in
  *[!A-Za-z0-9._/-]*|'') die "--ref may contain only letters, digits, '.', '_', '/' and '-'" ;;
esac

# Where to install from. REVPOLL_SOURCE (a pip/uv requirement) and REVPOLL_RAW (the base
# for skill files) exist for testing a local checkout; normal installs leave them unset.
SOURCE="${REVPOLL_SOURCE:-git+https://github.com/$REPO.git@$REF}"
RAW="${REVPOLL_RAW:-https://raw.githubusercontent.com/$REPO/$REF}"

need() { command -v "$1" >/dev/null 2>&1; }

case "$SOURCE" in
  git+*) need git || die "git is needed to install from GitHub; install git and run this again" ;;
esac

# 1. revpoll itself. BIN is where the chosen tool puts its executables.
if need uv; then
  say "installing revpoll ($REF) with uv"
  uv tool install --force --reinstall --refresh "revpoll @ $SOURCE"
  BIN=$(uv tool dir --bin 2>/dev/null || true)
elif need pipx; then
  say "installing revpoll ($REF) with pipx"
  pipx install --force "$SOURCE"
  BIN=$(pipx environment --value PIPX_BIN_DIR 2>/dev/null || true)
else
  need python3 || die "python3 3.11 or later is needed (or install uv: https://docs.astral.sh/uv/)"
  python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
    || die "python3 is $(python3 -c 'import sys; print(sys.version.split()[0])'); revpoll needs 3.11 or later (or install uv, which brings its own Python)"
  say "installing revpoll ($REF) with pip --user"
  python3 -m pip install --user --upgrade --force-reinstall "revpoll @ $SOURCE" \
    || die "pip could not install revpoll (pip may be missing, or the environment externally managed); install uv (https://docs.astral.sh/uv/) or pipx and run this again"
  BIN="$(python3 -m site --user-base 2>/dev/null || echo "$HOME/.local")/bin"
fi

# The copy just installed, not whichever revpoll happens to come first on PATH.
REVPOLL=""
if [ -n "${BIN:-}" ] && [ -x "$BIN/revpoll" ]; then
  REVPOLL="$BIN/revpoll"
elif need revpoll; then
  REVPOLL=$(command -v revpoll)
  say "warning: could not confirm where revpoll was just installed; using $REVPOLL from PATH"
fi
if [ -n "$REVPOLL" ]; then
  ON_PATH=$(command -v revpoll 2>/dev/null || true)
  if [ -z "$ON_PATH" ]; then
    say "note: $(dirname "$REVPOLL") is not on your PATH; add it (for uv: uv tool update-shell)"
  elif [ "$ON_PATH" != "$REVPOLL" ]; then
    say "warning: another revpoll comes first on your PATH ($ON_PATH); the one just installed is $REVPOLL"
  fi
fi

# 2. the hook, recorded with the absolute path of the copy just installed
if [ -n "$NO_HOOK" ]; then
  say "skipping the hook (run 'revpoll install-hook --agent $AGENT' later)"
else
  [ -n "$REVPOLL" ] || die "revpoll was installed but cannot be found; add its bin directory to PATH and run: revpoll install-hook --agent $AGENT"
  say "installing the $AGENT hook"
  # install-hook writes the first revpoll on PATH into the hook, so put this one first.
  PATH="$(dirname "$REVPOLL"):$PATH" "$REVPOLL" install-hook --agent "$AGENT"
fi

# 3. the skills
if [ -z "$NO_SKILLS" ] && [ -z "$SKILLS_DIR" ]; then
  if [ "$AGENT" = "claude-code" ]; then
    SKILLS_DIR="$HOME/.claude/skills"
  else
    say "skipping the skills: give --skills-dir with the folder $AGENT reads skills from"
    NO_SKILLS=skipped
  fi
fi
if [ "$NO_SKILLS" = skipped ]; then
  :
elif [ -n "$NO_SKILLS" ]; then
  say "skipping the skills"
else
  need curl || die "curl is needed to fetch the skills (or run with --no-skills)"
  installed=""
  for name in $SKILLS; do
    dest="$SKILLS_DIR/$name"
    if [ -L "$dest" ]; then
      # Linked to a clone (see the README): leave it to follow that clone.
      say "leaving $dest alone: it is a link ($(readlink "$dest"))"
      continue
    fi
    mkdir -p "$dest"
    tmp=$(mktemp "$dest/.SKILL.md.XXXXXX") || die "cannot write in $dest"
    curl -fsSL "$RAW/skills/$name/SKILL.md" -o "$tmp" || { rm -f "$tmp"; die "could not download the $name skill"; }
    if [ -f "$dest/SKILL.md" ] && ! cmp -s "$tmp" "$dest/SKILL.md"; then
      backup="$dest/SKILL.md.$(date -u +%Y%m%dT%H%M%SZ).bak"
      n=1
      while [ -e "$backup" ]; do backup="$dest/SKILL.md.$(date -u +%Y%m%dT%H%M%SZ).$n.bak"; n=$((n + 1)); done
      mv "$dest/SKILL.md" "$backup"
      say "kept your previous $name skill as $backup"
    fi
    chmod 644 "$tmp"
    mv "$tmp" "$dest/SKILL.md"
    installed="$installed $name"
  done
  [ -z "$installed" ] || say "skills installed in $SKILLS_DIR:$installed"
fi

say "done. Run 'revpoll report' after your next triaged review."
