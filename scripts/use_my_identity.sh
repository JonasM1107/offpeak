#!/usr/bin/env bash
# Sign this clone's commits with your own name, and fix your commits that are not pushed yet.
#
#   scripts/use_my_identity.sh "Your Name" "you@example.com"
#
# For working on offpeak from more than one account or cloud session: run it once in each new
# clone, and again before a push. It only touches commits that are not on the remote yet
# (between the upstream branch and HEAD), never history others already have, so it never
# needs a force-push of shared work. Name and email are arguments, so they stay out of the
# public repository.
set -euo pipefail

if [ $# -ne 2 ]; then
  echo "usage: $0 \"Your Name\" \"you@example.com\"" >&2
  exit 1
fi
if ! git diff --quiet || ! git diff --cached --quiet; then
  echo "Commit or stash your changes first." >&2
  exit 1
fi

git config user.name "$1"
git config user.email "$2"

upstream=$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || echo origin/main)
count=$(git rev-list --count "$upstream"..HEAD)
if [ "$count" -eq 0 ]; then
  echo "Identity set. No unpushed commits to fix."
  exit 0
fi
# --reset-author takes the name and email set above; the message and the changes stay as they are
git rebase --quiet --rebase-merges --exec 'git commit --amend --no-edit --reset-author --allow-empty --quiet' "$upstream"
echo "Identity set. $count unpushed commit(s) now carry $1 <$2>."
