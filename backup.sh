#!/bin/sh
# Safe hot backup of the database (works while everything is running).
# Schedule daily with:  crontab -e   then add:
#   15 3 * * * cd /root/tradebot && ./backup.sh
set -e
mkdir -p backups
STAMP=$(date -u +%Y%m%d)
python3 -c "import sqlite3; s=sqlite3.connect('data/tradebot.db'); d=sqlite3.connect('backups/tradebot_$STAMP.db'); s.backup(d); d.close()"
gzip -f "backups/tradebot_$STAMP.db"
ls -1t backups/*.gz | tail -n +15 | xargs -r rm --    # keep 14 days
echo "Backup written: backups/tradebot_$STAMP.db.gz"
