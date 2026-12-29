<!-- ABOUTME: How to run Hangar Bay on your own server behind a Cloudflare Tunnel, and look after it. -->
<!-- ABOUTME: Covers setup, copying the data from Render, moving the domain, rollback and restore. -->
# Self-hosting Hangar Bay

One virtual machine runs everything with Docker Compose. Nothing is reachable from the internet
directly: `cloudflared` connects out to Cloudflare, and visitors arrive through that connection.

```
visitor → Cloudflare → cloudflared → web (Caddy) ┬→ the React app
                                                 └→ /api/v1 → api → postgres, valkey
```

A release needs no access to the server. When CI passes on `main`, `.github/workflows/images.yml`
publishes two images. `update.sh`, run by a timer every five minutes, notices them, backs up the
database, runs the migrations and then swaps the containers, with a few seconds of downtime. If a
migration fails, the running version stays up. If the new version itself does not work, it stays
installed and broken until you undo it, as described at the end.

## Set up

1. **Create the VM.** In Proxmox, use a VM and not an LXC container: this publishes a site to the
   internet, and a VM keeps it further from the host. Debian with 2 cores, 4 GB of memory and 32 GB of
   disk is a good start. Put it on a network that cannot reach your other machines. It needs no
   incoming ports, only outgoing ones (including 7844, for the tunnel).
2. **Install** `git`, `curl` and Docker Engine with the Compose plugin
   ([Docker's instructions for Debian](https://docs.docker.com/engine/install/debian/)).
3. **Get the files:**
   ```bash
   sudo git clone --branch main https://github.com/scarson/hangar-bay.git /opt/hangar-bay
   ```
4. **Check that the images can be downloaded.** This should end without an error:
   ```bash
   sudo docker pull ghcr.io/scarson/hangar-bay-api:release
   ```
   A package that a workflow creates is as public as its repository. If this one is refused, set
   `hangar-bay-api` and `hangar-bay-web` to public under your GitHub packages. If a package is ever
   created again under another name, its first publication fails with `denied`; run the workflow again.
5. **Create the tunnel** in the Cloudflare dashboard, under Networking > Tunnels. Copy only the long
   token out of the install command it shows; Compose runs `cloudflared` for you. Add a route of the
   type "Published application" with a test address such as `home.hangarbay.app` and the service URL
   `http://web:8080`.
6. **Fill in the settings.** Each one is explained in the file:
   ```bash
   sudo -i
   cd /opt/hangar-bay/deploy/home
   cp .env.example .env && chmod 600 .env
   nano .env          # PUBLIC_ORIGIN is the test address for now
   ```
7. **Start it, then switch on the timers** (still as root):
   ```bash
   ./update.sh
   cp systemd/* /etc/systemd/system/ && systemctl daemon-reload
   systemctl enable --now hangar-bay-update.timer hangar-bay-backup.timer
   ```
   The list is empty at first and fills over about 45 minutes.
8. **Have GitHub check each release.** Add a repository variable `SELF_HOSTED_ORIGIN` with the site's
   address. The Images workflow then waits for the server to run the new release, tests the live site,
   and fails if either goes wrong. Without the variable, a release that never arrives goes unnoticed.

Until the domain has moved, the site on Render gets no new versions by itself: run the Deploy workflow
by hand if it should. Signing in does not work on the test address, because EVE only returns people to the address
registered for the application. Check it after moving the domain.

## Copy the data from Render

Skip this to start empty: contracts are fetched again from EVE. It is needed to keep accounts, saved
searches, watchlists and expired contracts. `TOKEN_CIPHER_KEYS` must be the value Render has.

1. In Render, allow your home IP address under the database's access control.
2. Create `render-source.env` beside `.env`, with mode 600, from the database's external connection details:
   ```
   PGHOST=
   PGUSER=
   PGPASSWORD=
   PGDATABASE=
   PGSSLMODE=require
   ```
3. Copy and load it. This replaces everything in the database on this server:
   ```bash
   umask 077          # the dump holds accounts
   mkdir -p backups
   docker run --rm --env-file render-source.env postgres:18-alpine pg_dump --format=custom > backups/render.dump
   ./restore.sh backups/render.dump --replace-everything
   rm render-source.env
   ```
4. Remove your address from Render's access control again. Copy the dump somewhere else if you want to
   keep it: like every dump in `backups/`, it is deleted after 14 days.

## Move the domain

1. In Cloudflare's DNS settings, delete the records of `hangarbay.app` that point to Render. The site is
   down from here until the next step is done.
2. Add a second route to the tunnel: `hangarbay.app` to `http://web:8080`.
3. Set `PUBLIC_ORIGIN=https://hangarbay.app` in `.env`, and `DISCORD_DELIVERY_ENABLED` to what Render has.
   Then run `docker compose up -d`.
4. Change `SELF_HOSTED_ORIGIN` in GitHub to match, and sign in once to check that it works.

5. Suspend the `hangar-bay-api` service in Render. Left running, it would send every Discord alert twice.

Keep Render's services for a few days. To go back, resume that service, delete the tunnel's route and
restore the old DNS records.

## Look after it

| To | Do |
|---|---|
| See what is running | `docker compose ps`, or open `/api/v1/ready` |
| See why an update failed | `journalctl -u hangar-bay-update` |
| Read the logs | `docker compose logs --tail 200 api` |
| Change a setting | edit `.env`, then `docker compose up -d` |
| Stop the site for a while | `systemctl stop hangar-bay-update.timer` first, or it is started again |
| Undo a release without migrations | set `HANGAR_BAY_VERSION` to the full SHA before it in `.env`, then `./update.sh` |
| Restore a backup | `./restore.sh backups/<file>.dump --replace-everything` |

- **To undo a release with migrations**, set `HANGAR_BAY_VERSION` to the commit before it, then restore
  the backup made just before the update, `backups/before-<commit>.dump`. Without the first step the
  same migrations run again. Whatever happened after the update is lost. An older version cannot run on
  the newer database (DEPLOY-7 in `docs/pitfalls/implementation-pitfalls.md`).
- **After undoing a release**, the site stays on that commit until you set `HANGAR_BAY_VERSION=release`.
  `journalctl -u hangar-bay-update` shows which commit was installed before which.
- **A release that needs a changed `compose.yml` is not installed by itself.** The update fails, GitHub's
  check fails too, and the journal shows the commands to run. If files in `systemd/` changed, copy them
  again as in the setup.
- **Backups stay on this VM** for 14 days, so they do not survive losing it. Schedule Proxmox backups
  of the VM to another disk or machine. Keep a copy of `.env` in your password manager: without
  `TOKEN_CIPHER_KEYS`, a restored database cannot use the stored EVE sign-ins or Discord webhooks.
- **Only the two Hangar Bay images update themselves.** Versions of PostgreSQL, Valkey and `cloudflared`
  change when `compose.yml` does. A new major version of PostgreSQL needs a dump and a restore.

## Going back to Render

`render.yaml` and `.github/workflows/deploy.yml` still describe the Render setup; that workflow now runs
only by hand. Keep the settings in `render.yaml` and `compose.yml` the same when adding one. To return:
recreate the services from `render.yaml`, load a dump, run the Deploy workflow and move the DNS records.
