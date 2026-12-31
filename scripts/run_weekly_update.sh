#!/bin/zsh
set -e
cd /Users/yi/Documents/GitHub/web
source .venv/bin/activate
python scripts/fetch_researchmap.py

git add data/researchmap.json images/auto/
if ! git diff --staged --quiet; then
  git commit -m "Auto update researchmap data"
  git pull --rebase origin main
  git push
fi
