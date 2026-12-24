# Container Station setup

Use a Docker host with the Compose v2 CLI. No VM, privileged container or USB
passthrough is needed. These commands run on the NAS in a private local directory.
Use a user with Docker access. Download the fork as a ZIP and extract it if Git is
unavailable. Keep the working tree, .env and data out of shared logs folders.

```sh
docker compose version
git clone https://github.com/carslanyan/ting-dashboard.git
cd ting-dashboard
umask 077
mkdir -p data
id -u
id -g
```

Create a private file named `.env` in this directory. Set the numeric UID and GID
to the **non-root** account that owns and can write to data. Replace all three
placeholders. Use a unique randomly generated dashboard password (e.g. 32
alphanumeric characters). Leave Ting credentials out of this file.

```dotenv
TING_UID=REPLACE_WITH_UID
TING_GID=REPLACE_WITH_GID
DASHBOARD_PASSWORD=REPLACE_WITH_RANDOM_PASSWORD
```

```sh
chmod 600 .env
chmod 700 data
docker compose -f compose.qnap.yml config --quiet
docker compose -f compose.qnap.yml up -d --build
docker compose -f compose.qnap.yml ps
docker compose -f compose.qnap.yml logs --tail 40 ting
```

Keep the setup code in those logs private. The dashboard listens on NAS loopback.
From a laptop with authorized SSH access to the NAS, substitute the login and host.

```sh
ssh -N -L 127.0.0.1:8097:127.0.0.1:8097 user@nas-host
```

Open http://127.0.0.1:8097 in that laptop's browser, sign in with the dashboard
password and follow account setup. Enter the one-time code and Ting credentials
only in the local setup form. Keep the official app for alerts. This third-party
client depends on internet access and an unofficial API. A healthy container
alone does not prove the stream is receiving data.

Check live THD and Hz against Ting. Close both apps for 10 minutes, reopen the
dashboard, and check History → 1h for new samples in all three plots.
Closing the SSH tunnel leaves the collector running. If a field stays blank,
check the sensor payload names before relying on it.

## Backup and migration

Keep SQLite on a local volume. The data directory includes an account refresh
token. For backup, stop the container, copy the entire directory to protected
storage and restart. To move to a Pi, leave the NAS container stopped, copy the
directory securely onto Pi-local storage, set ownership to the Pi container user,
and rebuild from this same revision on the Pi. Run one collector per account.
Do not mount a live SQLite WAL database over SMB. The 5-second buckets and
90-day retention can be changed in compose.qnap.yml.

```sh
docker compose -f compose.qnap.yml stop
# Make the private backup here.
docker compose -f compose.qnap.yml start
```
