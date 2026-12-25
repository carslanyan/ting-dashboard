#!/bin/sh
# Standalone, synthetic-only preview of sstangle73/ting-recorder (MIT).
# Run over a direct LAN SSH session as the non-root NAS user with Docker access.
set -eu
umask 077
fail() { echo "$*" >&2; exit 1; }
private_ip() {
    echo "$1" | awk -F. 'NF != 4 {exit 1}
    {for(i=1;i<=4;i++) if ($i !~ /^[0-9]+$/ || $i>255) exit 1
     if (!($1==10 || ($1==172 && $2>=16 && $2<=31) || ($1==192 && $2==168))) exit 1}'
}
[ "$(id -u)" != 0 ] || fail "Run as your regular Docker user without sudo."
read -r client clientport nas sshport <<EOF
${SSH_CONNECTION:-}
EOF
private_ip "$client" && private_ip "$nas" || fail "Use direct SSH over the private IPv4 LAN."
[ "$client" != "$nas" ] || fail "SSH directly from the computer that will open the preview."
name=ting-recorder-demo
rev=6e9a7e966b40456307704947fb2a03cdbdde1d8d
cd /share/Container
tmp=$(mktemp -d /tmp/ting-demo.XXXXXX)
trap 'rm -rf "$tmp"' EXIT
export DOCKER_CONFIG="$tmp/docker"
export BUILDX_CONFIG="$tmp/docker/buildx"
mkdir -p "$BUILDX_CONFIG"
docker info >/dev/null
if docker container inspect "$name" >/dev/null 2>&1; then
    fail "Demo container already exists. Check docker ps -a --filter name=$name"
fi
if netstat -tln | grep -q ':3004[[:space:]]'; then
    fail "Port 3004 is in use. No containers were changed."
fi
if [ ! -e "$name" ]; then mkdir "$name"; fi
[ -d "$name" ] && [ ! -L "$name" ] || fail "Unsafe demo directory."
cd "$name"
if [ ! -f .synthetic-only ]; then
    [ -z "$(ls -A)" ] || fail "Refusing to reuse a nonempty directory."
    echo "$rev" > .synthetic-only
fi
[ "$(cat .synthetic-only)" = "$rev" ] || fail "Existing demo revision differs."
[ ! -L data ] || fail "Refusing a linked data directory."
mkdir -p data
[ ! -e data/auth.json ] && [ ! -e data/ting.db ] || fail "Unexpected account or live data."
mkdir "$tmp/src"
echo "Downloading pinned Ting Recorder source..."
curl -fsSL "https://github.com/sstangle73/ting-recorder/archive/$rev.tar.gz" -o "$tmp/source.tar.gz"
tar -xzf "$tmp/source.tar.gz" --strip-components=1 -C "$tmp/src"
cat > "$tmp/src/demo_patch.py" <<'PY'
from pathlib import Path
def replace(file, before, after):
    p = Path("ting_recorder") / file
    s = p.read_text()
    if s.count(before) != 1:
        raise ValueError(f"Unexpected upstream layout in {file}")
    p.write_text(s.replace(before, after))

replace("main.py", 'proxy_headers=True, forwarded_allow_ips="*"', 'proxy_headers=False')
replace("main.py", '    rec = Recorder(cfg)', '''    if not cfg.demo or cfg.db_path.name != "synthetic.db":
        raise RuntimeError("Demo only")
    rec = Recorder(cfg)''')
replace("web.py", '        if not auth.allowed(', '''        import os
        peer = request.client.host if request.client else None
        if peer != os.environ["DEMO_CLIENT"] and not (peer == "127.0.0.1" and request.url.path == "/health"):
            return PlainTextResponse("Demo restricted to the SSH client IP", status_code=403)
        if not auth.allowed(''')
PY
cat > "$tmp/src/Dockerfile.preview" <<'DOCKER'
FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install --disable-pip-version-check -r requirements.txt
ARG APP_UID
ARG APP_GID
RUN --mount=type=bind,target=/src umask 022 && cp -R --no-preserve=mode,ownership,xattr /src/ting_recorder /src/LICENSE . && python /src/demo_patch.py && chown -R "$APP_UID:$APP_GID" /srv
USER ${APP_UID}:${APP_GID}
RUN python -c "import ting_recorder.main, ting_recorder.web; open('ting_recorder/templates/live.html').close()"
HEALTHCHECK --interval=15s --timeout=6s --start-period=180s --retries=3 CMD ["python","-c","import urllib.request; urllib.request.urlopen('http://127.0.0.1:3004/health',timeout=4)"]
ENTRYPOINT ["python","-m","ting_recorder.main"]
DOCKER
cat > "$tmp/src/Dockerfile.preview.dockerignore" <<'IGNORE'
*
!LICENSE
!requirements.txt
!ting_recorder/
!ting_recorder/**
!demo_patch.py
IGNORE
docker build -f "$tmp/src/Dockerfile.preview" --build-arg APP_UID="$(id -u)" --build-arg APP_GID="$(id -g)" -t "$name:$rev" "$tmp/src"
docker run -d --name "$name" --init --restart=no --read-only --tmpfs /tmp:rw,nosuid,nodev,size=64m \
    --cap-drop ALL --security-opt no-new-privileges:true --cpus=1 --memory=1g \
    --log-opt max-size=5m --log-opt max-file=2 \
    --mount "type=bind,source=$(pwd -P)/data,target=/data" \
    -p "$nas:3004:3004" -e TING_DEMO=1 -e DEMO_CLIENT="$client" \
    -e DB_PATH=/data/synthetic.db -e TZ=America/New_York "$name:$rev"
echo "Creating the synthetic history. Only $client is allowed."
i=0
while [ "$i" -lt 60 ]; do
    state=$(docker inspect -f '{{.State.Status}} {{.State.Health.Status}}' "$name")
    case "$state" in
        'running healthy') echo "Demo ready at http://$nas:3004/"; exit 0 ;;
        'running starting') sleep 4 ;;
        *) break ;;
    esac
    i=$((i+1))
done
echo "Demo state: $state"
docker logs --tail 20 "$name"
exit 1
