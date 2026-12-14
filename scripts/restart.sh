#!/usr/bin/env bash
set -euo pipefail

systemctl --user restart myenglish-dic

for attempt in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
  if curl --fail --silent --output /dev/null http://127.0.0.1:8870/; then
    systemctl --user is-active --quiet myenglish-dic
    echo "myenglish-dic restarted; HTTP health check passed on port 8870."
    exit 0
  fi
  sleep 1
done

echo "myenglish-dic did not become healthy on port 8870." >&2
systemctl --user status myenglish-dic --no-pager >&2 || true
exit 1
