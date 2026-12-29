#!/bin/sh
# Apply pending migrations, then run the container's command.
set -e
flask --app main db upgrade
exec "$@"
