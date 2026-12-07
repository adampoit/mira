#!/usr/bin/env bash
set -euo pipefail

container=$(docker run -d --network none --user 12345:12345 \
	--tmpfs /data:rw,uid=12345,gid=12345,mode=0700 \
	-e HOME=/data -e DATABASE_URL=sqlite:////data/mira.db -e MIRA_INDEX_DIR=/data/indexes \
	-e MIRA_GITHUB_APP_ID=1 -e MIRA_GITHUB_PRIVATE_KEY=fixture -e MIRA_WEBHOOK_SECRET=fixture \
	"$1" --host 127.0.0.1 --bot-name mira-smoke)
cleanup() {
	if [[ $1 != 0 ]]; then docker logs "$container"; fi
	docker rm -f "$container" >/dev/null
}
trap 'cleanup "$?"' EXIT

docker exec -i "$container" python - <<'PY'
import hashlib
import hmac
import json
import sqlite3
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

base = "http://127.0.0.1:8000"
for attempt in range(45):
    try:
        with urlopen(base + "/health", timeout=2) as response:
            assert json.load(response) == {"status": "ok"}
        break
    except URLError:
        if attempt == 44:
            raise
        time.sleep(1)
with urlopen(base + "/", timeout=2) as response:
    assert b'<div id="root">' in response.read()
with sqlite3.connect("file:/data/mira.db?mode=ro", uri=True) as database:
    assert database.execute("PRAGMA quick_check").fetchone() == ("ok",)

# A self-authored fixture is accepted but must not queue a review.
body = b'{"action":"opened","sender":{"login":"mira-smoke[bot]"},"pull_request":{"number":1}}'
signature = hmac.new(b"fixture", body, hashlib.sha256).hexdigest()
request = Request(base + "/github/webhook", body, {
    "X-Hub-Signature-256": "sha256=" + signature,
    "X-GitHub-Event": "pull_request",
    "Content-Type": "application/json",
})
with urlopen(request, timeout=2) as response:
    assert json.load(response) == {"status": "ignored"}
PY

# An invalid start message verifies that the real worker and its imports load.
if worker_response=$(printf '{}\n' | docker exec -i "$container" mira-pi-worker); then
	echo 'Expected the worker to reject the fixture message.' >&2
	exit 1
fi
[[ $worker_response == '{"type":"error","error":"Expected start message"}' ]]
