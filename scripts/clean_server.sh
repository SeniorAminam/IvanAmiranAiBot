#!/usr/bin/env bash
# Remove everything in the server checkout that git does not track.
#
# Runtime state and secrets are excluded on purpose: deleting .env, the model
# cache, audio, datasets or logs would take the bot down. Dry-run is the
# default; --apply is required for an actual delete.
set -euo pipefail

cd "$(dirname "$0")/.."

[ -d .git ] || { printf 'ERROR: %s is not a git checkout\n' "$PWD" >&2; exit 1; }

KEEP=(
    -e .env -e .env.local -e .env.production
    -e model-cache -e var -e logs -e .deploy -e backups -e .venv
)

status=$(git status --porcelain)
if [ -n "$status" ]; then
    printf 'note: tracked files with local changes (will NOT be touched):\n%s\n\n' "$status"
fi

printf '== dry-run: untracked/ignored entries that would be removed ==\n'
git clean -ndx "${KEEP[@]}"

if [ "${1:-}" != "--apply" ]; then
    printf '\nnothing removed. to delete the entries above:\n  sudo bash scripts/clean_server.sh --apply\n'
    exit 0
fi

printf '\n== removing ==\n'
git clean -fdx "${KEEP[@]}"
git status --short
printf '\nkept: .env, model-cache/, var/, logs/, .deploy/, backups/, .venv/\n'
