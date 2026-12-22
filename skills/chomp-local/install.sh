#!/bin/sh
# install.sh - Install the chomp-local skill into a directory of your choice.
#
# One-line install:
#   curl -fsSL https://raw.githubusercontent.com/shippopotamuslabs/chomp-reviewer/main/skills/chomp-local/install.sh | bash
#
# Usage:
#   install.sh [DEST] [--ref REF] [--force] [-h|--help]
#
# DEST defaults to $HOME/.agents/skills/chomp-local. The install places
# SKILL.md and prompts/{correctness,structure,contract}.md under DEST.
set -eu

REPO_URL="https://github.com/shippopotamuslabs/chomp-reviewer.git"
ARCHIVE_BASE="https://github.com/shippopotamuslabs/chomp-reviewer/archive"

usage() {
    cat <<'EOF'
Usage: install.sh [DEST] [--ref REF] [--force] [-h|--help]

Install the chomp-local skill (SKILL.md plus prompts/correctness.md,
prompts/structure.md, and prompts/contract.md) into DEST.

Arguments:
  DEST              Destination directory. When omitted, install.sh uses
                    $CHOMP_LOCAL_DEST, then asks interactively when a
                    terminal is available, then falls back to
                    $HOME/.agents/skills/chomp-local. A leading ~/ expands
                    to $HOME.

Options:
  --ref REF         Git ref to install (branch or tag). The --ref=REF form
                    also works. When omitted, install.sh uses
                    $CHOMP_LOCAL_REF, then the latest release tag, then main.
  --force           Overwrite an existing install without asking.
  -h, --help        Show this help and exit.

Environment:
  CHOMP_LOCAL_DEST      Default destination when no DEST argument is given.
  CHOMP_LOCAL_REF       Default ref when --ref is not given.
  CHOMP_LOCAL_TARBALL   Local tarball file, or http(s) URL, to install from
                        instead of downloading from GitHub.
EOF
}

die() {
    printf 'install.sh: error: %s\n' "$*" >&2
    exit 1
}

usage_error() {
    printf 'install.sh: error: %s\n' "$*" >&2
    usage >&2
    exit 2
}

download_url() {
    dl_url=$1
    dl_out=$2
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL -o "$dl_out" "$dl_url"
    elif command -v wget >/dev/null 2>&1; then
        wget -q -O "$dl_out" "$dl_url"
    else
        die "neither curl nor wget is available to download the tarball"
    fi
}

latest_tag() {
    lt_tags=$(git ls-remote --tags "$REPO_URL" 2>/dev/null || true)
    printf '%s\n' "$lt_tags" | while IFS= read -r lt_line; do
        case "$lt_line" in
            *refs/tags/*)
                lt_ref=${lt_line##*refs/tags/}
                lt_ref=${lt_ref%\^\{\}}
                printf '%s\n' "$lt_ref"
                ;;
        esac
    done | sort -V | tail -n 1
}

expand_tilde() {
    case "$1" in
        '~') printf '%s' "${HOME:-}" ;;
        '~/'*) printf '%s/%s' "${HOME:-}" "${1#\~/}" ;;
        *) printf '%s' "$1" ;;
    esac
}

DEST_ARG=""
REF_ARG=""
FORCE=0

while [ $# -gt 0 ]; do
    case "$1" in
        -h|--help)
            usage
            exit 0
            ;;
        --ref)
            [ $# -ge 2 ] || usage_error "--ref needs a value"
            REF_ARG=$2
            [ -n "$REF_ARG" ] || usage_error "--ref needs a value"
            shift 2
            ;;
        --ref=*)
            REF_ARG=${1#--ref=}
            [ -n "$REF_ARG" ] || usage_error "--ref needs a value"
            shift
            ;;
        --force)
            FORCE=1
            shift
            ;;
        -*)
            usage_error "unknown option: $1"
            ;;
        *)
            [ -z "$DEST_ARG" ] || usage_error "unexpected extra argument: $1"
            DEST_ARG=$1
            shift
            ;;
    esac
done

DEFAULT_DEST="${HOME:-}/.agents/skills/chomp-local"

DEST=""
if [ -n "$DEST_ARG" ]; then
    DEST=$DEST_ARG
elif [ -n "${CHOMP_LOCAL_DEST:-}" ]; then
    DEST=$CHOMP_LOCAL_DEST
elif [ -r /dev/tty ] && [ -w /dev/tty ]; then
    printf 'Install destination [%s]: ' "$DEFAULT_DEST" > /dev/tty
    ANSWER=""
    IFS= read -r ANSWER < /dev/tty || ANSWER=""
    if [ -n "$ANSWER" ]; then
        DEST=$ANSWER
    else
        DEST=$DEFAULT_DEST
    fi
else
    DEST=$DEFAULT_DEST
fi
DEST=$(expand_tilde "$DEST")

# Resolve the ref. A supplied tarball already pins the content, so the
# latest-tag lookup (a network call) is skipped in that case.
REF=""
if [ -n "$REF_ARG" ]; then
    REF=$REF_ARG
elif [ -n "${CHOMP_LOCAL_REF:-}" ]; then
    REF=$CHOMP_LOCAL_REF
elif [ -n "${CHOMP_LOCAL_TARBALL:-}" ]; then
    REF="main"
elif command -v git >/dev/null 2>&1; then
    REF=$(latest_tag || true)
    [ -n "$REF" ] || REF="main"
else
    REF="main"
fi

WORK_DIR=$(mktemp -d)
trap 'rm -rf "$WORK_DIR"' EXIT INT TERM

ARCHIVE="$WORK_DIR/archive.tar.gz"

if [ -n "${CHOMP_LOCAL_TARBALL:-}" ]; then
    case "$CHOMP_LOCAL_TARBALL" in
        http://*|https://*)
            download_url "$CHOMP_LOCAL_TARBALL" "$ARCHIVE" \
                || die "failed to download tarball from $CHOMP_LOCAL_TARBALL"
            ;;
        *)
            [ -f "$CHOMP_LOCAL_TARBALL" ] \
                || die "CHOMP_LOCAL_TARBALL is not an existing file or an http(s) URL: $CHOMP_LOCAL_TARBALL"
            cp "$CHOMP_LOCAL_TARBALL" "$ARCHIVE" \
                || die "failed to copy tarball from $CHOMP_LOCAL_TARBALL"
            ;;
    esac
else
    DOWNLOADED=0
    for URL in \
        "$ARCHIVE_BASE/$REF.tar.gz" \
        "$ARCHIVE_BASE/refs/tags/$REF.tar.gz" \
        "$ARCHIVE_BASE/refs/heads/$REF.tar.gz"
    do
        if download_url "$URL" "$ARCHIVE"; then
            DOWNLOADED=1
            break
        fi
        rm -f "$ARCHIVE"
    done
    [ "$DOWNLOADED" = "1" ] \
        || die "failed to download the chomp-reviewer tarball for ref $REF (tried $ARCHIVE_BASE, $ARCHIVE_BASE/refs/tags, and $ARCHIVE_BASE/refs/heads)"
fi

EXTRACT_DIR="$WORK_DIR/extract"
mkdir -p "$EXTRACT_DIR"
tar -xzf "$ARCHIVE" -C "$EXTRACT_DIR" \
    || die "failed to extract the tarball"

TOP_DIR=$(find "$EXTRACT_DIR" -mindepth 1 -maxdepth 1 -type d | sort | head -n 1)
[ -n "$TOP_DIR" ] || die "tarball contains no top-level directory"

SKILL_SRC="$TOP_DIR/skills/chomp-local/SKILL.md"
CORRECTNESS_SRC="$TOP_DIR/agent/prompts/correctness.md"
STRUCTURE_SRC="$TOP_DIR/agent/prompts/structure.md"
CONTRACT_SRC="$TOP_DIR/agent/prompts/contract.md"

MISSING=""
for SRC in "$SKILL_SRC" "$CORRECTNESS_SRC" "$STRUCTURE_SRC" "$CONTRACT_SRC"; do
    [ -f "$SRC" ] || MISSING="$MISSING $SRC"
done
if [ -n "$MISSING" ]; then
    die "missing required file(s) in tarball:$MISSING"
fi

if [ -f "$DEST/SKILL.md" ] && [ "$FORCE" != "1" ]; then
    die "$DEST/SKILL.md already exists; re-run with --force to overwrite it"
fi

mkdir -p "$DEST/prompts" || die "failed to create $DEST/prompts"

sed -e 's#Embed `agent/prompts/correctness.md`#Embed `prompts/correctness.md`#g' \
    -e 's#Embed `agent/prompts/structure.md`#Embed `prompts/structure.md`#g' \
    -e 's#Embed `agent/prompts/contract.md`#Embed `prompts/contract.md`#g' \
    "$SKILL_SRC" > "$DEST/SKILL.md" \
    || die "failed to write $DEST/SKILL.md"

cp "$CORRECTNESS_SRC" "$DEST/prompts/correctness.md" \
    || die "failed to copy $DEST/prompts/correctness.md"
cp "$STRUCTURE_SRC" "$DEST/prompts/structure.md" \
    || die "failed to copy $DEST/prompts/structure.md"
cp "$CONTRACT_SRC" "$DEST/prompts/contract.md" \
    || die "failed to copy $DEST/prompts/contract.md"

if command -v python3 >/dev/null 2>&1; then
    if ! python3 -c 'import pr_agent' >/dev/null 2>&1; then
        printf 'install.sh: warning: the pr_agent package was not found. The skill PR-Agent-prompt stage needs the pr_agent package templates. Install it with: python3 -m pip install pr-agent\n' >&2
    fi
fi

printf 'Installed chomp-local skill (ref: %s).\n' "$REF"
printf 'Destination: %s\n' "$DEST"
printf 'Installed files:\n'
printf '  %s\n' "$DEST/SKILL.md"
printf '  %s\n' "$DEST/prompts/correctness.md"
printf '  %s\n' "$DEST/prompts/structure.md"
printf '  %s\n' "$DEST/prompts/contract.md"
printf 'Restart your agent session so the skill is picked up.\n'
