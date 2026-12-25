#!/bin/sh
# One-time upgrade for an existing authenticated QNAP Compose deployment.
# Run from the directory containing compose.qnap.yml. Do not use sudo.
set -eu
umask 077
revision=d12fce26cb219e114f09f55a1477ab5430eb34d7
base="https://raw.githubusercontent.com/carslanyan/ting-dashboard/$revision"
test -f compose.qnap.yml && test -s .env && test -s data/auth.json || {
    echo "Run from the existing signed-in dashboard directory."; exit 1
}
live=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' ting-dashboard)
test "$(cd "$live" && pwd -P)" = "$(cd data && pwd -P)" || {
    echo "The running container uses a different data directory. Stopping here."; exit 1
}
tmp=$(mktemp -d /tmp/ting-update.XXXXXX)
trap 'rm -rf "$tmp"' EXIT
export DOCKER_CONFIG="$tmp/docker"
export BUILDX_CONFIG="$tmp/docker/buildx"
mkdir -p "$BUILDX_CONFIG" "$tmp/app"
compose() { docker compose -f compose.qnap.yml "$@"; }
compose config --quiet
files="app/stream.py app/main.py app/store.py app/protocol.py"
for file in $files; do
    test -f "$file"
    curl -fsSL "$base/$file" -o "$tmp/$file"
done
(cd "$tmp" && sha256sum -c - <<'CHECK'
83033dc6a251f4bb4d7336be94339260055ee423d8cd2ea165514bf0281ce2a3  app/stream.py
09aa4e6fbaa2bc923eb54fd320752d0eceae9b13b5584d29e26943674fcbdcce  app/store.py
15993b5e0e473bbe4305e045d3275d021a79d513efa1a1f3211694216d1a53c4  app/main.py
a4438d974257d95f4b15e3e9a8ec59ca15d6a88d1bdd7003dbcbab23bca8e2d0  app/protocol.py
CHECK
)
backup=$(mktemp -d ../ting-backup.XXXXXX)
old="ting-dashboard:backup-${backup##*.}"
docker image tag "$(docker inspect -f '{{.Image}}' ting-dashboard)" "$old"
echo "Previous sources: $backup"
echo "Image rollback from this directory: TING_IMAGE=$old docker compose -f compose.qnap.yml up -d --no-build ting"
for file in $files; do cp "$file" "$backup/"; done
for file in $files; do cp "$tmp/$file" "$file"; done
if ! compose build ting; then
    for file in $files; do cp "$backup/${file##*/}" "$file"; done
    echo "Build failed. Previous sources restored. Container untouched."
    exit 1
fi
compose up -d --no-build ting
echo "Waiting 90 seconds for fresh readings..."
sleep 90
compose ps ting
curl -fsS --max-time 5 http://127.0.0.1:8097/healthz
echo
docker logs --since 100s ting-dashboard 2>&1 | grep -E 'Subscription acknowledged:|Optional subscription rejected:' || :
docker exec -i ting-dashboard python - <<'PY'
import sqlite3, time
db = sqlite3.connect("file:/data/ting.db?mode=ro", uri=True)
v, f, t, hz, pct = db.execute("""
 SELECT sum(n), sum(frequency_n), sum(thd_n),
        round(sum(frequency_total)/nullif(sum(frequency_n),0),3),
        round(sum(thd_total)/nullif(sum(thd_n),0),3)
 FROM voltage WHERE ts >= ?
""", (int(time.time()) - 60,)).fetchone()
print("Last 60 seconds, completed buckets only")
print("Sample counts: voltage", v or 0, "frequency", f or 0, "THD", t or 0)
print("Average Hz:", hz, "Average THD (%):", pct)
print("All three present" if v and f and t else "Incomplete. Check again after two minutes.")
PY
