#!/bin/sh
set -e

python -m bot.services.migration_alert

echo "Starting bot..."
exec python -m bot.main
