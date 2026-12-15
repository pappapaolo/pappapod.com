#!/bin/sh
# Rebuild /newsletter/ from the Substack feed and push it, from any machine that
# Substack's Cloudflare lets through (GitHub runners get 403). Safe to run hourly.
set -e
cd "$(dirname "$0")/.."
git pull --rebase -q origin main
python3 tools/build_newsletter.py
git add -A newsletter index.html
git diff --cached --quiet && exit 0
git commit -q -m "Newsletter: aggiorna dal feed Substack"
git push -q origin HEAD:main
