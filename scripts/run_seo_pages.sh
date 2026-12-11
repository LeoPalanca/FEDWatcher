#!/bin/bash
# Rebuild the static statement archive, sitemap and prerendered homepage blocks
# from fedwatcher.db into the public web root. Cheap and idempotent: only changed files are written.

cd /home/programming/FEDWatcher || exit 1

source venv/bin/activate

mkdir -p logs

flock -n /tmp/fedwatcher-seo-pages.lock \
  python scripts/build_seo_pages.py --db fedwatcher.db --out "${FEDWATCHER_WEB_ROOT:-/var/www/fedwatcher}" \
  >> logs/seo_pages.log 2>&1
