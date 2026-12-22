# Self-Hosted Media Automation Stack

A Docker Compose stack that lets you request a movie or TV show and have it automatically
searched, downloaded, and dropped into your media library for Jellyfin.

See `ARCHITECTURE.md` for diagrams of the pieces below and how they connect.

**Flow:** Seerr (request) → Sonarr/Radarr (grab logic) → Prowlarr (indexer search,
with FlareSolverr for Cloudflare-protected sites) → a download client actually does the
torrenting → finished files land in your movies/TV folders → Jellyfin serves them →
Bazarr backfills subtitles. Caddy fronts everything with clean local hostnames instead
of `ip:port`.

**Two selectable download-client modes**, via `DOWNLOAD_MODE` in `.env`:
- **`seedbox`** (default) — everything downloads on a remote seedbox: two separate
  clients there, qBittorrent for a private Hit & Run tracker and Transmission for
  everything else, each with independent ratio/seed-time/DHT-PEX-LSD settings, synced
  back locally via a scheduled rclone job. Needs a seedbox subscription. See section 9.
- **`local`** — a single qBittorrent container in this compose file does the actual
  downloading, no seedbox needed, zero recurring cost. No VPN by default and no ratio
  management — see the Local mode section after section 9.

Run `python scripts/setup.py` for a guided setup (asks which mode, your domain, etc. and
writes `.env` for you) instead of hand-editing `.env.example` — see section 2.

Seerr was Jellyseerr until the project merged with Overseerr and renamed itself — same
app, same config/database, just a new image (`ghcr.io/seerr-team/seerr`) and container
still named `jellyseerr` in this compose file for continuity.

Jellyfin runs as a `compose.yaml` service (`lscr.io/linuxserver/jellyfin`) like every
other app here — its image tag is pinned to a specific version rather than `:latest`,
since a version mismatch against an existing library's on-disk layout is a real, sharp
edge if you're ever migrating an existing native install's data into this stack (see the
`jellyfin` service's own comment).

**Bumping the Jellyfin version** (the pin is in `compose.yaml`; the service comment says
why each bump happened): check nobody is watching (`/Sessions?activeWithinSeconds=600`
with the API key, or `docker logs jellyfin` for `SessionManager` activity), stop the
container, back up the database folder, then pull and start the new image and watch the
first boot — point releases run EF migrations and one-off "migration routines" on
startup, and a failed routine crash-loops the container instead of serving:

```bash
sudo docker stop jellyfin
sudo cp -a "$CONFIG_ROOT/jellyfin/data/data" "$CONFIG_ROOT/jellyfin/data/data.bak-$(date +%F)"
git pull && sudo docker compose pull jellyfin && sudo docker compose up -d jellyfin
sudo docker logs -f jellyfin        # wait for "Startup complete"; Ctrl-C
```

Roll back by restoring that folder over `data/` and re-pinning the old tag — the DB
schema moves forward on upgrade and the old binary won't open the newer schema.

Built for Windows + Docker Desktop, with host paths on a `D:` drive. Adjust paths if your
setup differs.

---

## Stack components

`<domain>` below is whatever you set `DOMAIN` to in `.env` (your own domain, or a free
`<lan-ip>.nip.io` — see section 2).

| Service | Purpose | Port | LAN hostname (via Caddy) |
|---|---|---|---|
| Prowlarr | Indexer aggregator — searches configured indexers, pushes results to Sonarr/Radarr | 9696 | `prowlarr.<domain>` |
| FlareSolverr | Solves Cloudflare challenges on Prowlarr's behalf for protected indexers | 8191 | — |
| Sonarr | TV show search/grab/organize | 8989 | `sonarr.<domain>` |
| Radarr | Movie search/grab/organize | 7878 | `radarr.<domain>` |
| Bazarr | Subtitle fetching for Sonarr/Radarr libraries | 6767 | `bazarr.<domain>` |
| Seerr | Request front-end — search a title, hit request, it flows to Sonarr/Radarr | 5055 | `<domain>` (apex) |
| Jellyfin | Media server — plays back everything landed by Sonarr/Radarr | 8096 | `watch.<domain>` |
| Caddy | Reverse proxy — drops port numbers, gives every service above a clean hostname, (internal-only) injects Basic Auth for the seedbox, and terminates the public HTTPS route to Jellyfin | 80, 443 | `watch.<domain>` also routes here, over both LAN HTTP and public HTTPS — see section 6 |
| qBittorrent | **`local` mode only** — the actual torrent client, no seedbox | 8080 | `qbittorrent.<domain>` |

In `seedbox` mode the actual torrent clients (qBittorrent and Transmission) run on the
remote seedbox, not in this compose file — see section 9. In `local` mode, the
`qbittorrent` row above is the download client (see the Local mode section after
section 9).

Games are intentionally **not** included — there's no mature Sonarr/Radarr-equivalent for
game libraries. Prowlarr's own search UI plus a manual grab on the seedbox works in the
meantime.

---

## 1. Prerequisites

- Docker Desktop, with the drive holding your media enabled under
  **Settings > Resources > File Sharing**
- Decide your `DOWNLOAD_MODE` (section 2) — this determines the rest of this list:
  - **`seedbox`:** a seedbox with qBittorrent and Transmission installable from its app
    catalog, SFTP access (SSH shell access is *not* required — see section 9), and
    enough disk space to hold in-flight downloads for every tracker you use; rclone
    installed on the host (`winget install Rclone.Rclone`) to sync finished seedbox
    downloads down locally (section 9)
  - **`local`:** nothing extra — the download client is a container in this stack (see
    the Local mode section after section 9). Optionally, a VPN provider with a
    WireGuard config if you want one (`compose.vpn.yml`, same section) — not required.
- A domain of your own (or the free `<lan-ip>.nip.io` fallback, no signup needed — see
  section 2) for clean hostnames instead of `ip:port`. Pi-hole (or another local DNS
  resolver) is only needed if you want a real owned domain to resolve LAN-wide rather
  than relying on nip.io or per-machine hosts-file entries — see section 5.

---

## 2. Initial setup

**Recommended:** answer a few questions and let it write `.env` for you:

```bash
python scripts/setup.py
```

It asks for `MEDIA_ROOT`/`CONFIG_ROOT`, your domain (or offers a free `<lan-ip>.nip.io`
if you don't have one), which `DOWNLOAD_MODE` you want, and the matching seedbox or
local-qBittorrent details, then prints the exact next steps to run.

**Or by hand:**

```bash
cp .env.example .env
```

Fill in:

- `MEDIA_ROOT`, `CONFIG_ROOT` — your actual host folders (e.g. `D:/media`, `D:/appdata`).
  `MEDIA_ROOT` must contain `movies/`, `tv/`, and `downloads/` as subfolders of that
  **one** directory — not three separate folders you point three separate env vars at.
  This isn't just tidiness: Sonarr/Radarr's hardlink import (`copyUsingHardlinks`, on by
  default) can only link across a single Docker bind mount. Split them into separate
  mounts and hardlinking silently falls back to full copies — no error, just double disk
  usage on every import (this bit us once; see the Warnings in section 9). This applies
  whether you're in `seedbox` or `local` mode.
- `DOWNLOAD_MODE` (`seedbox` or `local`) and matching `COMPOSE_PROFILES` (blank, or
  `local`) — see the intro above for what differs. Keep the two in sync;
  `scripts/provision.py` checks this itself and refuses to run if they disagree.
- `DOMAIN` — your own domain (pointed at your LAN via Pi-hole, see section 5) or a free
  `<lan-ip>.nip.io` if you don't have one.
- **`seedbox` mode:** `SEEDBOX_URL`/`HOST`/`USER`/`PASS`/`BASIC_AUTH` — see section 9 for
  how these get used (Caddy shim + rclone remote).
- **`local` mode:** `QBT_CATEGORY` — see the Local mode section after section 9.

Create the host directories if they don't already exist. Jellyfin's `compose.yaml`
service mounts `${MEDIA_ROOT}` the same way every other service here does, so its
libraries just need pointing at `/media/movies` and `/media/tv` (the container paths,
not host paths) from inside its own admin UI on first run.

```bash
docker compose up -d
```

If you're in `local` mode, do the one-time qBittorrent first-run step now (see the Local
mode section after section 9) before continuing — `provision.py` needs to be able to
reach it.

Once every container has started **at least once** (so each app has generated its own
config file/API key on disk), the rest of sections 4 and 9 — Prowlarr's connections to
Sonarr/Radarr, the download client(s), indexer routing, Bazarr's connections, Seerr's
connections, Sonarr/Radarr's native Jellyfin connection (so new imports trigger a
library update with no manual refresh — needs `JELLYFIN_API_KEY` in `.env`, created by
hand in Jellyfin's own Dashboard > API Keys; skipped with a warning if that's blank),
and (seedbox mode) Remote Path Mappings and the seedbox's own qBittorrent/Transmission
ratio and privacy settings — can be wired up in one shot instead of by hand:

```bash
pip install -r scripts/requirements.txt
python scripts/provision.py
```

It's idempotent (safe to re-run any time — after recreating a container wipes a download
client, after rotating the seedbox password, whatever) and self-verifying rather than
destructive: everything is create-if-missing or set-to-desired-state, and it re-checks
indexer routing until it actually observes a stable result rather than trusting a single
pass (touching Prowlarr's Applications connection reliably kicks off a background sync
that briefly overwrites Sonarr/Radarr-side fields the script just set — expected, and it
self-heals within the same run). It deliberately does **not** touch three things that
need your own credentials or judgment: adding actual indexer/tracker accounts to
Prowlarr, Seerr's initial Jellyfin connection (needs Jellyfin admin login), and tagging
specific Cloudflare-protected indexers with the FlareSolverr proxy it creates. Read
sections 4 and 9 below regardless if you want to understand *what* it's doing and why —
the script is that same wiring encoded, not a black box.

---

## 3. Tuning Sonarr/Radarr's indexer behavior

**Minimum Seeders:** if grabs keep landing on releases with almost no seeders, the fix
isn't in the download client — it's a per-indexer setting in Sonarr/Radarr. Settings >
Indexers > edit an indexer > toggle "Show Advanced" (top right) > **Minimum Seeders**
(default `1`, i.e. no real filtering). Raising it to `3`–`5` rejects thin swarms before
they're ever grabbed. Has to be set per indexer.

Tracker-specific client settings (auto-add-trackers lists, DHT/PEX/LSD, ratio/seed-time
policy) live on the download client itself, not here — section 9 for `seedbox` mode, the
Local mode section (after section 9) for `local` mode.

---

### Steering grabs toward direct-play formats

`provision.py` also installs four **custom formats** in both apps
(`configure_playback_custom_formats`) and scores them on every quality profile:

| Custom format | Score | Why |
|---|---|---|
| Prefer - H.264 | +50 | what every client in the house direct-plays, so it wins when both exist |
| Avoid - HEVC/x265 | 0 | allowed: the GPU transcodes it for clients that can't play it |
| Avoid - 10-bit/HDR/DV | 0 | allowed: tone-mapping runs on the GPU |
| Avoid - AV1 | -1000 | no card before the RTX 30 series decodes it, so every transcode lands on the CPU |

With `minFormatScore` at 0, AV1 is rejected outright rather than ranked lower. HEVC and
10-bit/HDR are neutral: grabbed when that's what exists, never preferred over H.264. With
`cutoffFormatScore` at 0 an existing HEVC file is *not* cutoff-unmet, so nothing is
re-downloaded just to change codec. The quality cutoffs on the profiles are untouched by
`provision.py`.

Those are the scores for **`PLAYBACK_POLICY=gpu`** in `.env`: a host whose Jellyfin has a
hardware transcoder (the Linux PC target). The default is **`PLAYBACK_POLICY=cpu`**, for a
host that transcodes in software (Windows + Docker Desktop, or the NAS, where one 1080p
software encode pegs all four cores): HEVC and 10-bit/HDR score `-1000` like AV1 and the
cutoff score is `50`, which rejects those releases and replaces existing ones with H.264
over time (Wanted → Cutoff Unmet is the live redownload list). The two formats keep their
"Avoid" names either way, because renaming would orphan the ones already scored.

**Operational note:** adding a custom format makes Sonarr rescore every episode file inside
one SQLite transaction. On a 6,000-file library over SMR that held the database locked for
minutes and every concurrent API call (including provision.py's next step) failed with
`database is locked`. provision.py is idempotent, so just re-run it once Sonarr settles.

### Quality profiles beyond "Any"

Every series defaults to Sonarr's **Any** profile, which (as configured here) allows only
DVD and 1080p, with the cutoff at DVD: nothing is ever upgraded once a file exists. Two
hand-made profiles exist for the cases that doesn't fit. Neither is created by
`provision.py`, which only scores custom formats on them like on every other profile:

- **Any + 720p/SD**: Any plus every 720p and SD quality, same ranking (1080p still wins
  when it exists). For shows whose older seasons were never released in 1080p: BattleBots'
  first two seasons only exist as 720p/SD TV captures, so on Any they sat "missing"
  forever, every release rejected as `not wanted in profile`.
- **Compact**: the same qualities ranked *small-first*: DVD and SD above 720p above 1080p,
  cutoff at the lowest SD rank. A smaller release then counts as an **upgrade**, so Sonarr
  grabs it and replaces the big file on import by itself, and stops once any SD/DVD file
  is in. Used to shrink shows that were SD originally but arrived as 1080p upscales
  (Rugrats at 1.3 GB/episode, Scrubs at 2.7). Pair it with an explicit grab of the
  release you actually want: among equal ranks Sonarr picks by seeders, not size, so an
  automatic search can land a 20 GB DVD remux as happily as a 6 GB encode. Two details
  learned the hard way: within 1080p, Bluray ranks *above* WEB (DVD upscales are labelled
  Bluray-1080p, and the files they replace are mostly WEBRips), and the HEVC custom format
  scores 60 against H.264's 50 -- otherwise the x265 pack you grabbed is rejected as "not a
  Custom Format upgrade". A pack Sonarr already blocked is not re-evaluated after a profile
  change; import it from Activity > Queue > Manual Import.

A reboot or revival that shares the title gets an ignore-the-year release profile plus a
tag on the original series (`no-2026-revival` for Scrubs, `no-2021-reboot` for Rugrats):
the 2021 Rugrats packs parse as the 1991 show and would otherwise be grabbed for it.

## 4. Wire the *arr apps together

1. **Prowlarr** (`:9696`): add indexers under **Indexers > +**. Built-in list includes
   hundreds of public and private options — public need no account, private need an
   invite/signup but are generally higher quality.

   **FlareSolverr:** Settings > Indexers > Indexer Proxies, add one with URL
   `http://flaresolverr:8191`, and give it a **tag** (e.g. `flaresolverr`) — a proxy with
   no tag shows as "Disabled" even if it tests successfully, since tags are what actually
   activate it. Then edit each Cloudflare-protected indexer and add that same tag to its
   own Tags field. Note: a small number of indexers (1337x, kickasstorrents.to/.ws, and
   a few others) have known, currently-unresolved compatibility issues with Prowlarr +
   FlareSolverr even with correct setup — if one keeps 403ing after correct tagging, just
   swap to a different indexer rather than fighting it.

2. Still in Prowlarr, **Settings > Apps > +**, add:
   - Sonarr: `http://sonarr:8989` + API key from Sonarr's Settings > General
   - Radarr: `http://radarr:7878` + API key from Radarr's Settings > General

   This pushes Prowlarr's indexer list into both apps automatically. Force a sync via
   **System > Tasks > App Indexer Sync** if it doesn't appear right away.

3. **Sonarr** (`:8989`) / **Radarr** (`:7878`):
   - Settings > Media Management > Root Folders > add `/media/tv` (Sonarr) or
     `/media/movies` (Radarr) — these map to your host `MEDIA_ROOT/tv`/`MEDIA_ROOT/movies`.
     This step also has to be done before Seerr's root folder dropdown will show anything.
   - Settings > Profiles — edit your quality profile to uncheck qualities you don't
     want (e.g. Bluray/Remux) and reorder the rest by preference.
   - **Download Clients**: set up in section 9 (`seedbox` mode) or the Local mode
     section (`local` mode), not here — every indexer needs an explicit
     `downloadClientId` pointing at the right client, which `provision.py` handles for
     you either way.

4. **Bazarr** (`:6767`): connect to Sonarr and Radarr the same way (hostname + API key),
   set subtitle languages/providers.

5. **Seerr** (`:5055`):
   - Jellyfin URL: `http://jellyfin:8096` (container-to-container, same pattern as every
     other service-to-service connection below — not `host.docker.internal`, since
     Jellyfin is a `compose.yaml` service now, not a host process)
   - External URL: your machine's actual LAN IP, e.g. `http://192.168.x.x:8096` — this is
     just what gets displayed/linked to users, not used for the internal connection
   - Forgot Password URL: optional, safe to leave blank
   - Add Sonarr (`sonarr:8989`) and Radarr (`radarr:7878`) as request targets, API keys
     again, root folders `/media/tv` and `/media/movies`

None of this wiring happens automatically just because the containers are networked
together — every connection above needs its API key pasted in manually, once.

---

## 5. LAN-wide access at clean hostnames (`*.<domain>`)

The `Caddyfile` in this repo has a route for every service, each on its own subdomain of
whatever you set `DOMAIN` to in `.env` — this stack's own reference deployment uses
`correll.tv` (a domain already owned, repurposed for LAN-only names — these records are
never published publicly), but any real domain you own works the same way, and so does
the free `<lan-ip>.nip.io` fallback from section 2 if you don't have one:

| Hostname | Routes to |
|---|---|
| `<domain>` (apex) | Seerr |
| `watch.<domain>` | Jellyfin |
| `prowlarr.<domain>` | Prowlarr |
| `sonarr.<domain>` | Sonarr |
| `radarr.<domain>` | Radarr |
| `bazarr.<domain>` | Bazarr |
| `qbittorrent.<domain>` | qBittorrent (`local` mode only) |

(**`seedbox` mode:** qBittorrent/Transmission WebUIs live on the seedbox, not on a local
hostname — reach them at the seedbox's own URL directly, e.g.
`https://your-seedbox/qbittorrent/`.)

Using a real, publicly-registered domain (or nip.io, which is also a real registered
domain under the hood) instead of a made-up one matters here: browsers decide whether a
typed address is a URL or a search query based on whether the suffix is a recognized
domain — a fake TLD often gets treated as a search term instead of navigated to. A real
one is always recognized, so these load as pages, not search results, with no extra
configuration needed.

This is plain HTTP, deliberately — see the note below on why HTTPS isn't in play here.

**If you're using nip.io**, it already resolves to your LAN IP from anywhere with normal
internet DNS — skip straight to step 4. **If you own a real domain and want it to
resolve LAN-wide** (not just on this one PC), you need Pi-hole (or another local DNS
resolver) as your network's DNS:

1. **Point your router at Pi-hole.** On Google Wifi: Google Home app > Wifi > Settings
   (gear) > Advanced networking > DNS > Custom > set to your machine's LAN IP.
2. **Add a local DNS record in Pi-hole for each hostname above** — admin UI > Local DNS >
   DNS Records — every one points at the same IP, your machine's LAN IP. This only
   affects devices using your Pi-hole for DNS; it doesn't touch what your domain
   resolves to for anyone outside your network.
3. **Free up port 80 for Caddy.** Pi-hole's own admin UI often also defaults to port 80 —
   if so, remap it (e.g. `8081:80` instead of `80:80`) in Pi-hole's compose file and
   recreate it. Pi-hole's DNS function (port 53) is unaffected either way.
4. **Bring up / reload Caddy:**
   ```bash
   docker compose up -d caddy
   ```
   or, if it's already running and you just changed the `Caddyfile`/`.env`:
   ```bash
   docker compose restart caddy
   ```
5. **Reserve your PC's LAN IP** (in your router's admin UI or the Google Wifi app:
   Devices > your PC > reserve IP) so the DNS records — or a nip.io hostname baked
   around that IP — don't silently break if the router hands out a different address
   later.

**On the machine actually running the stack**, reaching its own LAN IP can be
unreliable due to how Docker Desktop's Windows networking loops traffic back to itself.
If any of these hostnames don't resolve on that PC specifically (but work fine on every
other device), add hosts-file entries instead of relying on DNS for that one machine:

1. Open Notepad **as Administrator**
2. Open `C:\Windows\System32\drivers\etc\hosts`
3. Add one line per hostname (substituting your actual `DOMAIN`), all pointing at
   loopback:
   ```
   127.0.0.1 <domain>
   127.0.0.1 watch.<domain>
   127.0.0.1 prowlarr.<domain>
   127.0.0.1 sonarr.<domain>
   127.0.0.1 radarr.<domain>
   127.0.0.1 bazarr.<domain>
   ```
4. Save, then `ipconfig /flushdns`

### Why plain HTTP, not HTTPS (for the LAN-only routes)

A real domain (or nip.io) is being used here, but these subdomains often only resolve on
your LAN — Let's Encrypt can't issue a normal certificate for a name it can't reach, and
a self-signed cert would just bring back the "not secure" warning until every device
trusted a custom root CA. Since the whole point here was zero extra setup per device,
the `Caddyfile`'s global `auto_https disable_redirects` option keeps Caddy from ever
synthesizing an HTTP→HTTPS redirect on port 80 — every LAN-only `*.{$DOMAIN}` route
(Sonarr, Radarr, Prowlarr, Bazarr, qBittorrent) stays plain HTTP with no certificate
involved. If a browser's "HTTPS-first" mode tries `https://` before `http://` for one of
these, it gets connection-refused (nothing is listening on 443 for them) rather than a
certificate warning, and falls back to plain HTTP automatically.

`watch.{$DOMAIN}` and `{$DOMAIN}` (apex) are the exceptions, covered next — each has
both an `http://` block (LAN, unchanged) and a real `https://` block with a genuine
Let's Encrypt cert (public).

---

## 6. Access outside your home network

Two options, different risk profiles. This stack uses the second one for Jellyfin
and Seerr specifically; the *arr apps stay LAN-only either way.

**Tailscale.** Private mesh VPN between your devices — nothing exposed to the public
internet. Install on your PC and phone, same account on both, and your phone reaches the
stack as if it were on your home WiFi from anywhere. None of these apps (Sonarr, Radarr,
Prowlarr) are built with "hostile public internet" as a threat model — several have had
real CVEs over the years — so keeping them reachable only via a private mesh instead of
an open port is the safer default. Downside: every device that wants access needs the
Tailscale client installed, which rules out most TVs.

**Port forward + real domain + Caddy TLS (what `watch.{$DOMAIN}` and `{$DOMAIN}`
use).** Only Jellyfin and Seerr are exposed this way — plus, built the exact same way
and each behind its own login, the trace dashboard at `stats.{$DOMAIN}` (section 10) and
RomM at `games.{$DOMAIN}` (its own section below) — the *arr apps
are never forwarded, and the `lanonly` snippet in the `Caddyfile` blocks them at the app
layer too as defense in depth (see below). Both public apps sit behind their own login
(Jellyfin's own auth; Seerr's Jellyfin-backed or local login, see section 4's Seerr step),
so exposing Seerr's request UI doesn't hand out any access Jellyfin itself wouldn't already
gate. The seedbox's own torrent clients are already reached over the internet directly
(that's the nature of a seedbox) and have their own auth in front — not something this
stack's network exposure affects either way.

**Why DNS-01, not the more common HTTP-01 challenge:** HTTP-01 needs port 80 reachable
from the internet for Let's Encrypt to hit `/.well-known/acme-challenge/...`. Forwarding
80 would put every plain-HTTP LAN route (`sonarr.{$DOMAIN}`, `radarr.{$DOMAIN}`, etc.) on
the public internet the moment the router forwards it — nothing in Caddy's config would
stop that on its own. DNS-01 instead proves domain ownership by creating a TXT record via
the DNS provider's API, so **only port 443 ever needs forwarding**, and port 80 can stay
unforwarded permanently — every LAN-only route is then unreachable from outside by
construction, not just by convention.

Setup:

1. **Register a real domain** if you don't already own one — this stack's own reference
   deployment uses `correll.tv`. A domain you already use for the LAN-only hostnames
   (section 5) works fine; the public routes are additional hostnames on it
   (`watch.{$DOMAIN}`, and optionally `{$DOMAIN}` apex for Seerr), not a second domain.
2. **Add the domain to Cloudflare** (free plan) and point the registrar's nameservers at
   Cloudflare's. This is what makes DNS-01 possible — Caddy's `acme_dns cloudflare`
   directive needs the zone to actually live there.
3. **Create one `A` record per public hostname** you want (`watch`, and optionally
   `{$DOMAIN}`/apex for Seerr) → your current WAN IP (find it at
   `https://api.ipify.org`). Each can be either DNS-only (grey cloud) or **Proxied**
   (orange cloud, what this stack's reference deployment uses for both) — DNS-01
   only ever touches the separate `_acme-challenge` TXT record per hostname, so a
   record's proxy status has no effect on cert issuance or renewal either way. Proxied
   does mean routing traffic through Cloudflare's CDN, which is against their free/Pro
   tier's terms for sustained video-streaming use specifically; low-risk for a single
   person's personal remote access, but worth knowing going in (Seerr's own traffic —
   metadata/API calls, no video — isn't affected by that particular ToS concern). In
   exchange you get: your real origin IP hidden from internet-wide scanning, plus free
   WAF/bot-fight-mode. If proxied, Caddy needs to trust Cloudflare's IP ranges to recover
   the real visitor IP from the `CF-Connecting-IP` header — see the `trusted_proxies`
   block in the Caddyfile's global options (ranges from
   `https://www.cloudflare.com/ips/`, ***not*** something `caddy fmt` or Cloudflare keeps
   in sync automatically — re-check that page occasionally). Optional but recommended if
   proxied: Cloudflare dashboard → SSL/TLS → Edge Certificates → **Always Use HTTPS**, so
   a client that tries plain `http://` first gets redirected to `https://` at Cloudflare's
   edge instead of timing out against the router's unforwarded port 80.
4. **Create a scoped API token**: Cloudflare dashboard → My Profile → API Tokens →
   Create Token → permissions `Zone:DNS:Edit`, resource restricted to this one zone. Put
   it in `.env` as `CF_API_TOKEN`, along with `ACME_EMAIL`, `CF_ZONE`, and
   `DDNS_RECORDS=watch.{$DOMAIN},{$DOMAIN}` (comma-separated list —
   include only the hostnames you actually created records for; see `.env.example` for
   the full description of each var).
5. **Free port 443 on the host for Caddy** if something else already owns it — this
   stack's Pi-hole did (its HTTPS block-page listener), remapped to `8443:443` in its own
   `docker-compose.yml`. Check `docker ps` for anything else publishing `443`.
6. **Bring Caddy up with the new build**: `docker compose up -d --build caddy`. It now
   builds from `Dockerfile.caddy` (adds the Cloudflare DNS module and the rate-limit
   plugin via `xcaddy`) instead of the stock `caddy:latest` image, and persists certs in
   the `caddy_data` named volume —
   check `docker logs caddy` for `certificate obtained successfully`. That volume is what
   prevents a routine `docker compose up --force-recreate` from burning through Let's
   Encrypt's 5-duplicate-certs-per-week rate limit by re-issuing every time.
7. **Reserve this PC's LAN IP** in your router (same step as section 5) and **forward TCP
   443 only** to it. Leave 80 unforwarded.
8. **Keep the DNS record current** — residential WAN IPs aren't guaranteed static.
   `scripts/ddns-update.py` checks the current IP against Cloudflare's record every run
   and PATCHes only on a mismatch; best-effort ntfy notification on change, same pattern
   as `scripts/rclone-sync.py`. Schedule it every few minutes the same way as the other
   scheduled scripts in this repo (Task Scheduler, `pythonw.exe "C:\path\to\repo\scripts\
   ddns-update.py"` — see section 9's rclone step for why `pythonw.exe`, not `python.exe`
   or a raw `.exe`, is the action to use). **If a system-wide VPN client is connected on
   this machine**, every "what's my IP" check answers with the VPN's exit IP, and this
   script would faithfully point every public hostname at it (this happened; every public
   route returned Cloudflare `522` until the VPN was disconnected). The script now checks
   the IPv4 default routes first and skips the run — records keep their last good value —
   whenever a VPN-looking route is present, pushing one "DDNS paused" ntfy notification per
   VPN session and a "DDNS resumed" one once it's gone. Disconnecting the VPN is still the
   fix; the guard just stops the damage. **Failure pushes are rate-limited the same way**:
   a single failed run is almost always a transient on Cloudflare's side (a `500` on one
   record's read, seen 2026-10-15, with every record correct again five minutes later), so
   the script counts consecutive failures in `${CONFIG_ROOT}/ddns-failures.count` and only
   pushes "DDNS update FAILED" once two runs in a row have failed -- with the error
   classified in the message (Cloudflare server error / token rejected / timeout / no
   network) so the phone says whether it needs a human -- then one "DDNS recovered" push
   after the next success. Everything is still in `ddns-update.log` every run.
9. **Point Jellyfin's own Known Proxies / Published Server URLs at Caddy** — Dashboard →
   Networking, native Jellyfin install. Without **Known proxies** set to the address
   Caddy's requests actually arrive from, every remote session shows Caddy's IP instead of
   the real client's. **Published Server URLs** can stay per-subnet
   (`192.168.x.0/24=http://192.168.x.x:8096`, `all=https://watch.{$DOMAIN}`) so LAN clients
   keep using the LAN URL unchanged. Leave `EnableHttps`/`RequireHttps` off — TLS
   terminates at Caddy, Jellyfin stays plain HTTP behind it. Seerr needs no equivalent
   step — it calls `server.enable('trust proxy')` unconditionally in its own code, so it
   already sees the real client IP via the `X-Forwarded-*`/`X-Real-IP` headers Caddy sets.

**Rate limiting.** `Dockerfile.caddy` also builds in `mholt/caddy-ratelimit`, and the
`https://watch.{$DOMAIN}` and `https://{$DOMAIN}` blocks in
the Caddyfile each apply it per-visitor: a generous general ceiling (300 req/min) that
shouldn't affect real browsing/streaming, plus a tighter zone (10 req/min) scoped to each
app's own login endpoint specifically (Jellyfin's `/Users/AuthenticateByName`; Seerr's
`/api/v1/auth/*`, covering its Jellyfin-backed, local, and Plex login routes; RomM's
`/api/login`, `/api/token` and password-reset paths on `https://games.{$DOMAIN}`; ntfy's
`/v1/account*` on `https://ntfy.{$DOMAIN}`; Audiobookshelf's `/login` and `/auth/*` on `https://listen.{$DOMAIN}`), to blunt credential-stuffing. Both zones on both blocks are keyed on `{client_ip}`, not
`{remote_host}` — with Cloudflare proxying in front, every request's TCP peer is a
Cloudflare edge IP, so keying on the raw peer would rate-limit everyone as if they were
one visitor.

Neither Jellyfin nor Seerr allows anonymous access — every request that isn't already
authenticated gets redirected to that app's own login page (verified with `curl`: an
unauthenticated request to `{$DOMAIN}` gets a `307` to `/login`). Seerr's login itself
accepts either an existing Jellyfin account (`mediaServerLogin`, validated live against
Jellyfin's own auth API — Seerr never creates Jellyfin accounts, so a user has to already
exist in Jellyfin's Dashboard → Users first) or a pre-existing local Seerr account
(`localLogin`); a Jellyfin login auto-provisions a matching Seerr account on first
success, with basic request-only permissions unless that Jellyfin account is an admin
and it's the very first Seerr user. There's no separate self-serve Seerr signup.

No IP allowlist is applied yet — each app's own login plus the TLS connection and the
rate limiter above are the whole access-control story for now. Worth doing before going
live: update Jellyfin and Seerr, confirm admin passwords are strong and not reused, turn
off Jellyfin Quick Connect if unused, and confirm Jellyfin's own login-attempt lockout is
on. An IP-based allowlist (Caddy `remote_ip` matcher, or a Windows Firewall rule if Docker
Desktop's networking turns out to mangle source IPs — check `docker logs caddy` for the
real client IP on an external request before relying on either) is a planned fast-follow,
not yet implemented.

When a backend is down or restarting, the public hostnames don't show Caddy's bare
`502`: the `(brb)` snippet in the `Caddyfile` catches `502`/`503`/`504` on those five
blocks and serves a small "be right back" page (status `503`, `Retry-After: 60`, and a
20-second auto-refresh, so a viewer's tab recovers on its own once the app is back).

---

## 7. Start on machine boot

Docker Desktop > Settings > General > enable **"Start Docker Desktop when you log in."**
Every service in this compose file has `restart: unless-stopped`, so containers come
back up automatically once Docker Desktop launches — no compose changes needed.
`unless-stopped` means "always restart unless a human explicitly stopped it," as opposed
to `always`, which would restart even a deliberate stop. Also re-add the rclone sync
scheduled task if it was ever removed — `Register-ScheduledTask` persists across
reboots on its own, so this is normally a one-time setup, not something tied to Docker.

---

## 8. Using it

Search a title in Seerr, hit **Request**. Track status on the **Requests** tab:
Pending (not yet approved) → Processing (grabbed, downloading) → Partially Available
→ Available. Once something's fully downloaded, Jellyfin is the better place to actually
browse your library — Seerr's list is more useful for tracking things still in
progress.

---

## 9. The seedbox: every tracker's actual downloader

**`seedbox` mode only** (`DOWNLOAD_MODE=seedbox` in `.env`) — if you're running
`local` mode instead, skip to the Local mode section right after this one; none of the
setup below applies to you.

**Every indexer downloads and seeds on a remote seedbox, not locally.** Two separate
client instances there split the work by tracker class:

- **qBittorrent** — the private Hit & Run tracker. DHT/PEX/LSD off (tracker rule), ratio
  1.0 or the tracker's own seed-time requirement, whichever's sooner.
- **Transmission** — every other (public) indexer. DHT/PEX/LPD **on** (public releases
  often ship with few/weak tracker URLs and lean on these for peer discovery), its own
  independent ratio + idle-seed-time policy.

This started as a single-tracker setup (just qBittorrent, mirroring a local download for
ratio) and evolved twice: first to make the seedbox the sole downloader instead of a
mirror, then to add Transmission as a genuinely separate client instance once it became
clear that qBittorrent's global DHT/PEX/LSD settings can't be split two ways on one
instance — a single qBittorrent can't simultaneously satisfy "off for this tracker" and
"on for peer discovery on everything else." Two real client processes, each with their
own global settings, resolves that cleanly; a second Sonarr/Radarr *download client
entry* pointing at the same instance would not have (qBittorrent's globals are
per-instance, not per download-client-entry).

Finished files sync down locally afterward via a scheduled rclone job; Sonarr/Radarr
pick them up via Remote Path Mapping and import normally. Each seedbox client keeps
seeding independently the whole time, unaffected by whether or when the sync happens.

### Why a Caddy shim, specifically

The seedbox's clients sit behind a reverse proxy requiring HTTP Basic Auth (confirmed:
`curl -u user:pass https://seedbox/qbittorrent/api/v2/app/version` succeeds with no
separate client-native login at all — same for Transmission's RPC). Neither
Sonarr/Radarr's built-in qBittorrent nor Transmission download-client types have a field
for a Basic Auth layer distinct from the client's own username/password (sent as a login
body, not an `Authorization` header) — pointing Sonarr directly at the seedbox fails with
a 401 before the client is ever reached. Rather than gamble on undocumented
URL-embedded-credential behavior, Caddy reverse-proxies the *entire* seedbox host and
injects the header itself, so Sonarr/Radarr just talk plain HTTP to `caddy:8090` — no
credentials on the Sonarr/Radarr side at all. Because the shim proxies by host, not by
path, **the same `:8090` shim works for both clients** — no per-client shim needed, it
doesn't care whether the request is for `/qbittorrent/...` or Transmission's `/rpc`.

### Setup

1. **`.env`**: fill in `SEEDBOX_URL`/`USER`/`PASS` (reference values, not read by any
   container directly) and `SEEDBOX_BASIC_AUTH` — `base64("user:pass")`, computed with
   `echo -n "user:pass" | base64`. This is the value Caddy actually injects.
2. **Caddyfile**: one internal-only site, not published to the host, shared by both
   clients —
   ```
   :8090 {
   	reverse_proxy https://your-seedbox-host {
   		header_up Host your-seedbox-host
   		header_up Authorization "Basic {$SEEDBOX_BASIC_AUTH}"
   	}
   }
   ```
   Add `environment: - SEEDBOX_BASIC_AUTH=${SEEDBOX_BASIC_AUTH}` to the `caddy` service
   in `compose.yaml` so Caddy can read it, then `docker compose up -d caddy`. Verify from
   another container on the same network:
   ```bash
   docker exec sonarr curl http://caddy:8090/qbittorrent/api/v2/app/version   # qBittorrent
   docker exec sonarr curl -X POST http://caddy:8090/rpc -d '{"method":"session-get"}'  # Transmission
   ```
   Both should succeed with **no credentials** on the client side (Transmission's RPC
   correctly returns `409` + a session-id header on the first call — that's its normal
   handshake, not a failure; retry with `X-Transmission-Session-Id` set to see real data).
3. **New download client per tracker class** in Sonarr/Radarr (Settings > Download
   Clients):
   - qBittorrent type: Host=`caddy`, Port=`8090`, UseSsl=off, UrlBase=`/qbittorrent`,
     username/password dummy (auth already happened at the shim), Category `ratio`.
   - Transmission type: Host=`caddy`, Port=`8090`, UseSsl=off, **UrlBase=`""` (empty)**
     — Transmission's RPC lives at the site root (`/rpc`), *not* under `/transmission/`
     the way the field's own default and help text suggest; leaving the default in place
     causes a silent `405`, not an auth error, since Sonarr never actually reaches the
     right path — username/password dummy, Category `public`.
   - **Priority worse than whichever client ends up as the "default"** (e.g. `50`) on
     every seedbox client — see warning below, this isn't optional, and applies
     regardless of how many clients you have.
4. **Route every indexer** to the matching client via `downloadClientId` — **not tags**
   (see warning below):
   ```bash
   curl -X PUT "http://localhost:8989/api/v3/indexer/<INDEXER_ID>" \
     -H "X-Api-Key: <SONARR_API_KEY>" -H "Content-Type: application/json" \
     --data-binary @- <<'EOF'
   { ...full indexer object from GET, with "downloadClientId": <CLIENT_ID>... }
   EOF
   ```
   (Radarr is identical, port `7878`.) Do this for **every** indexer, not just the
   private tracker — an indexer with no override falls through to round-robin logic
   (see warning below).
5. **Remote Path Mapping per client** (Settings > Download Clients > Remote Path
   Mappings): Host=`caddy` for both. Remote Path=that client's actual download directory
   **including any category subfolder** the client appends on its own (check a real
   torrent via the client's own API — don't guess it; qBittorrent nests categorized
   downloads under `.../qbittorrent/<category>/`, confirmed via `GET /api/v2/torrents/info`;
   Transmission's `download-dir` from `session-get` was the flat base directory with no
   observed per-category nesting, but verify against a real grab rather than assume).
   Local Path=a distinct staging folder per client (e.g. `/media/downloads/seedbox/` for
   qBittorrent, `/media/downloads/seedbox-transmission/` for Transmission — both covered
   by the `${MEDIA_ROOT}:/media` mount, create both folders first, Sonarr/Radarr validate
   they exist before accepting the mapping). **Keep each mapping in sync with whatever
   the rclone sync actually targets for that client** — mismatching the two means
   Sonarr/Radarr look for the file one directory level away from where it lands.
6. **Seeding policy, per client — this is the actual point of running two clients**:
   - qBittorrent (private tracker): ratio `PRIVATE_TRACKER_SEED_RATIO` **or**
     `PRIVATE_TRACKER_SEED_TIME_MINUTES`, whichever's sooner — check the tracker's
     *actual* rule rather than assume the defaults (`1` / `20160` minutes). Leave
     headroom over the tracker's minimum: a seed time set to *exactly* the minimum
     (`14400` for a 240-hour rule) comes up short, because the tracker credits less
     seeding time than the client counts, and every such torrent is flagged Hit & Run.
     `POST /qbittorrent/api/v2/app/setPreferences`: `max_ratio_enabled=true`,
     `max_ratio=<PRIVATE_TRACKER_SEED_RATIO>`, `max_seeding_time_enabled=true`,
     `max_seeding_time=<PRIVATE_TRACKER_SEED_TIME_MINUTES>`.
     **Action must be `max_ratio_act=0` (Pause) — not "Remove + delete files."** Sonarr
     actively refuses to add a download client configured to auto-delete on its ratio
     limit ("qBittorrent is configured to remove torrents when they reach their Share
     Ratio Limit"), and this is a real safety catch: once Sonarr genuinely tracks a
     client, a delete-on-limit action races the rclone sync — the client could delete a
     file before rclone ever copies it down, losing it permanently. Pausing leaves the
     file in place; Sonarr's own "Remove completed downloads" (already on) cleans up the
     torrent *after* confirming a successful import, not on the client's own timeline.
   - Transmission (public trackers, no real tracker obligation): a modest ratio + a
     disk-hygiene time cap is reasonable, since there's nothing to comply with. Driven by
     its own `PUBLIC_SEED_RATIO` / `PUBLIC_SEED_TIME_MINUTES` — deliberately **separate**
     env vars from the private tracker's above, not shared, since the two clients have no
     obligation to match (an earlier version of `provision.py` reused
     `PRIVATE_TRACKER_SEED_RATIO` for both, which silently pinned Transmission's ratio to
     whatever the private tracker's Hit & Run rule required). Via the JSON-RPC endpoint
     (`session-set`): `"seedRatioLimit": <PUBLIC_SEED_RATIO>, "seedRatioLimited": true`
     plus `"idle-seeding-limit": <PUBLIC_SEED_TIME_MINUTES>, "idle-seeding-limit-enabled":
     true` as a backstop. **Important semantic gap**: Transmission's (and Deluge's) idle-seed-time
     limit means "stop after N minutes of *no* peer activity," not "stop after N minutes
     total, active or not" the way qBittorrent's `max_seeding_time` works — a torrent
     with any occasional trickle of activity never hits an idle limit no matter how long
     it's been seeding in total. In practice this matters little here since ratio
     resolves first for anything with real demand; it only means there's no hard ceiling
     on a slow-but-not-dead public swarm the way there is on the private tracker.
   - Enabling privacy settings on Transmission is a **JSON body**, not qBittorrent-style
     query params:
     ```bash
     curl -u seedit4me:pass -X POST "https://seedbox/rpc" \
       -H "X-Transmission-Session-Id: <id from the 409 handshake>" \
       -d '{"method":"session-set","arguments":{"dht-enabled":true,"pex-enabled":true,"lpd-enabled":true}}'
     ```
7. **rclone**, over the seedbox's SFTP subsystem — works without SSH shell access, since
   SFTP is a distinct SSH subsystem that only does file operations, never arbitrary
   command execution (exactly why providers commonly disable shell access while leaving
   SFTP enabled). One-time setup:
   ```bash
   rclone config create seedbox sftp host=<seedbox-host> port=<sftp-port> user=<user> pass=<pass> --obscure
   pip install -r scripts/requirements.txt
   ```
   (`requests` and `python-dotenv` — used by `scripts/seedbox-cleanup.py`; install into
   whichever Python environment `pythonw.exe`/the scheduled tasks actually run under.)
   Scheduled (Windows Task Scheduler, every few minutes) via `scripts/rclone-sync.py`
   (one `subprocess.run` call per client, sequential) — **don't point the task directly
   at `rclone.exe`**: a Task Scheduler action running under an Interactive logon (the
   default for a task created under your own user) flashes a visible console window
   every time it fires, since rclone is a console app. Task action:
   `pythonw.exe "C:\path\to\repo\scripts\rclone-sync.py"` — `pythonw.exe` has no console
   of its own, so nothing flashes, and `subprocess.run(..., creationflags=CREATE_NO_WINDOW)`
   keeps the child `rclone.exe` hidden too. All scheduled automation in this repo standardizes
   on Python for this reason (see `scripts/seedbox-cleanup.py`) rather than mixing in
   VBScript/PowerShell wrappers per script.
   The sync destinations must live under the same `MEDIA_ROOT` as the movies/TV
   folders — see the hardlink warning below for why.
   `--min-age 30s` skips files still being written remotely; rclone also writes to a
   `.partial` temp name and renames atomically on completion, which independently
   guards against Sonarr/Radarr importing a half-copied file.
   Because `rclone sync` is a mirror, it would also delete a video the dashboard has just
   unpacked from a RAR (that file exists only locally) before Sonarr/Radarr finished
   importing it. So each run excludes every video sitting beside a `.rar`, plus the
   dashboard's `_extracting/` work folder, and removes such a video itself once its
   archive is gone, which is when the torrent has left the seedbox.
   Optional: set `NTFY_TOPIC` (and `NTFY_SERVER` if self-hosting) to get a
   [ntfy.sh](https://ntfy.sh) push notification as *video* files finish syncing down —
   sidecars (nfo/srt/sfv) and anything under a `Sample` path/filename are logged but not
   notified, since notifying on every sidecar/sample copy burns through ntfy.sh's
   free-tier daily quota before the real files even get a chance. Notifications are also
   grouped by top-level synced folder (a season pack's episodes all land in one torrent
   folder, so they're one group) and batched to send at most one push per group per sync
   run rather than one per file — a 9-episode season pack finishing in one run is one
   notification, not nine (a day with 404 raw file-completion events came out to 33
   grouped notifications in practice). A heavy catch-up day can still hit the quota even
   with grouping — self-host `NTFY_SERVER` or a paid ntfy.sh plan if that becomes a
   recurring problem. A failed POST (network error or non-2xx response — a
   quota-exceeded 429 isn't a network error, so the response status is checked
   explicitly) is logged but never fails the sync.
   rclone runs via `Popen` and gets polled every 10s while alive, tailing whatever new
   bytes it has appended to its own `--log-file` since the last poll — a plain
   `subprocess.run()` would block until the *entire* multi-file sync exits, batching
   every notification up until a run that can take hours finally finishes. Byte offsets
   are tracked in binary mode (text-mode seek/tell doesn't reliably mix with manual
   length math across encodings), and only complete lines are consumed — a trailing
   partial line still being written is left for the next poll. Leave `NTFY_TOPIC` blank
   to disable. Pick a hard-to-guess topic name — anyone who knows it can read your
   notifications on public ntfy.sh, no auth by default.
8. **Cleanup** (`scripts/seedbox-cleanup.py`, on its own 30-minute scheduled task via
   `pythonw.exe`): deletes a
   torrent on the seedbox only once it's both paused/stopped at its own ratio-or-time
   target *and* confirmed already imported by Sonarr/Radarr (checked via history, not
   guessed from local disk state). Deliberately **not** done via the client's own
   "delete on limit" action — Sonarr refuses to add a client configured that way, and
   even if it didn't, the seedbox could delete a file before rclone's next sync cycle
   ever pulled it down, losing it permanently. Checking "already imported" first removes
   that race, since the library's hardlinked copy is independent of whatever happens to
   the seedbox/staging copies afterward. Only ever touches the seedbox itself — the
   local staging mirror is left for the next rclone sync run to clean up on its own,
   since `sync` already removes local files no longer present at the source. Logs to
   `<CONFIG_ROOT>\seedbox-cleanup.log` (silent/no file if nothing currently qualifies); run
   with `--dry-run` to preview without deleting anything.

### Warnings (all hit for real running this setup, not theoretical)

**Do not use indexer Tags for step 4**, even though tag-based download-client selection
exists and looks like the obvious way to do it — an indexer with *any* tag gets its
releases **rejected outright** for any series/movie that doesn't share that tag
(`IndexerTagSpecification` in Sonarr's decision engine). Since Seerr-created requests
carry no tags by default, a tagged indexer silently stops being searched for anything
requested through Seerr — not "deprioritized," genuinely never searched. `downloadClientId`
routes directly to one client with no such side effect. If you do use a tag anywhere in
this setup, the download client's own tag list must also stay empty, or the tag-matching
filter excludes it before the `downloadClientId` check ever runs, throwing
`DownloadClientUnavailableException` on every grab.

**Two same-priority download clients silently round-robin every other grab between
them.** `downloadClientId` on the indexer only short-circuits selection for *that*
indexer; any indexer with no override falls through to Sonarr/Radarr's normal
client-selection logic, which groups all *equal-priority* clients together and
load-balances across them (`DownloadClientProvider.GetDownloadClient` in Sonarr's
source). Since seedbox clients have to be untagged to avoid the tag-exclusion problem
above, they end up untagged *and* same-priority as each other unless you explicitly set
worse priorities — meaning grabs from any indexer without an explicit override randomly
land on whichever untagged client happens to win the round-robin. **Once every single
indexer has an explicit `downloadClientId`, this concern mostly disappears in practice**
(nothing is left to fall through) — but keep the priority difference anyway as a
fail-safe for the next indexer you add and forget to route. If misrouting already
happened before the priority fix went in, recategorize the wrongly-routed torrents —
filter by category on the client that received them, check each one's `private` field
(or tracker URL) to tell genuine grabs apart from the misrouted ones, and bulk-set the
correct category via that client's API (`POST /api/v2/torrents/setCategory` for
qBittorrent; Transmission has no native category concept, only the `tvCategory`/
`movieCategory` Sonarr/Radarr fields, which don't retroactively apply to
already-added torrents — move them by hand if this ever happens there).

**qBittorrent's "Seeding Time Limiting" and ratio limit share one action setting** —
`max_ratio_act` fires for whichever of ratio/seeding-time/inactive-seeding-time is met
first; there's no way to configure a different action per limit type. This is what makes
"ratio 1.0 or a set seed-time, whichever's sooner" a single native settings change (both
limits active, shared action) rather than something needing custom scripting — but it
also means a stray seeding-time cap enabled elsewhere can silently override an intended
ratio target. Worth checking if seeding durations look off from what you configured.
Transmission has no equivalent shared-action constraint (ratio and idle-time are
independent settings there), but see the idle-vs-absolute-time semantic gap above.

**Point the rclone sync at each client's category subfolder specifically, not its whole
torrent directory** — syncing the parent path pulls down *everything* on that client,
including any unrelated content that predates this setup (harmless security-wise, since
it's your own account's SFTP root, but a real waste of local disk space and bandwidth
for content that has nothing to do with what you're actually trying to sync). Scope the
sync source to the exact category subfolder from the start, and make sure it matches
whatever Remote Path Mapping (step 5) actually points at for that same client — the two
have to describe the same remote location or Sonarr/Radarr look for the synced file one
directory level away from where it actually lands.

**Sonarr/Radarr's hardlink import silently degrades to a full copy if `movies`/`tv`/
`downloads` aren't all subfolders of one single Docker volume mount.** `copyUsingHardlinks`
is on by default and does exactly what it promises — *if* the source and destination are
part of the same bind mount. Mount them as three separate `volumes:` entries instead
(even pointing at three folders on the literal same physical drive), and Docker gives the
container three separate mount points; a `link()` syscall can't cross that boundary, so
Sonarr/Radarr catch the failure and quietly fall back to a full copy — no warning, no
error, just double the disk usage on every single import, forever. This is exactly why
this repo mounts one `${MEDIA_ROOT}:/media` volume with `movies/`, `tv/`, and
`downloads/` as real subfolders underneath, rather than `${MOVIES_PATH}:/movies`,
`${TV_PATH}:/tv`, `${DOWNLOADS_PATH}:/downloads` as separate mounts. Verify it's actually
working, don't just trust the setting: `docker exec radarr stat -c '%d:%i' <a file under
/media/downloads/...>` and the same file's path after import under `/media/movies/...` —
matching inode numbers mean it's a real hardlink (one copy of the data, two names for it);
different inodes mean it silently copied.

**Relocating `MEDIA_ROOT` to a new drive breaks every existing hardlink, silently
doubling disk usage.** `robocopy` (and any plain file copy) has no concept of NTFS
hardlinks — it copies each linked path as an independent file with its own data, so a
file that only cost one copy's worth of space under `downloads/` + `movies/`/`tv/` on
the old drive costs two on the new one. This doesn't show up as a copy failure or error
of any kind; the only symptom is the destination using noticeably more space than the
source for the same file count (caught here via `du -sb` disagreeing between drives by
hundreds of GB despite matching file totals). Fix: after the copy, find every group of
files sharing an inode on the old drive (`find <old_root> -type f -printf "%i|%p\n"`,
group by inode) and recreate the same hardlink relationship on the new drive — delete
one member of each duplicated pair at the destination and `os.link()`/`mklink /H` it to
its sibling instead of leaving two independent copies. Verify with the same
matching-inode check as above once done.

**Transmission's stock web UI serves its RPC endpoint at the site root, not under its
own path** — the UI's own JS defines the RPC URL as a *relative* `../rpc`, which resolves
against the page's own URL (`/transmission/`), not the JS file's location, landing at
`/rpc` site-wide rather than `/transmission/rpc`. Confirmed by testing both: `/transmission/rpc`
returns a `405` (some other resource exists there, wrong method), while bare `/rpc`
returns the expected `409` + session-id handshake. This is why Sonarr/Radarr's
Transmission client needs `UrlBase=""` here rather than its documented default — worth
re-checking with a live request rather than trusting the field's own help text if a
different seedbox provider mounts things differently.

---

## 10. The trace dashboard

Seerr's own Requests tab tells you *what* you requested and its top-level status, but
when something's actually stuck it just links out to whichever Sonarr/Radarr page owns
it — no explanation of *why*, and nothing that ties together Seerr's request, the grab,
which of the two seedbox clients it landed on, whether it's synced down locally yet, and
whether it actually imported. `dashboard/` is a small FastAPI app that traces one request
across that whole pipeline and gives plain-language diagnoses for the stall patterns this
stack has actually hit in practice, with buttons to run the already-documented manual
fixes above instead of hunting down the right curl command again.

**The join key**: every grab has a `downloadId` in Sonarr/Radarr's history — the torrent's
own infohash, lowercased. That's what ties one Seerr request's grab to a specific torrent
on a specific client (`scripts/seedbox-cleanup.py`'s `fetch_imported_hashes()` already
relies on the exact same join). One TV request can fan out into many grabs (a season pack
covers many episodes in one grab) — the dashboard shows one card per grab, not one per
episode.

**What it diagnoses** (each maps to a fix button where one exists):
- No seeders on a still-downloading torrent, past a configurable stall threshold.
- *(seedbox mode)* Finished on the seedbox but hasn't synced down to local staging yet —
  escalates to an error if a successful rclone run has completed *since* the torrent
  finished and the file is still missing, since that's a broken sync, not a slow one.
- Import failed or blocked, showing Sonarr/Radarr's own message verbatim rather than a
  generic "something went wrong."
- **Manual import required** — the file is fully downloaded but Sonarr/Radarr won't
  auto-import because the match came from grab history (by internal ID) rather than
  parsing the filename itself. A real safety check, not a real problem — confirmed live
  against a genuinely correct match (*The Departed*) that just needed a human to confirm
  it. The fix button re-fetches Sonarr/Radarr's own best-guess match and only proceeds if
  it's a single, unambiguous, rejection-free candidate; otherwise it tells you to use the
  arr's own Manual Import screen instead of guessing.
- **Never grabbed** — matched fine, but nothing's ever searched or grabbed. This one isn't
  a fix button so much as an *answer*: it runs a live interactive search
  (`GET /api/v3/release`) and reports exactly what it finds — zero releases anywhere (not
  a quality-profile problem, the release likely doesn't exist on any configured indexer),
  releases that exist but were all rejected (with each one's actual rejection reason), or
  releases that exist and *weren't* rejected (should be gettable via a manual/automatic
  search). Confirmed live: a "never grabbed" kids' movie special turned out to have zero
  releases on any indexer at all, definitively ruling out a quality-profile cause.
- **Season-number mismatch** (TV only) — the series matched fine in Sonarr, but zero
  episodes ever resolved from Seerr's requested season numbers. Confirmed live against
  MythBusters' original run: Sonarr groups its seasons by year (2003–2018, matching
  TheTVDB), while Seerr's request used ordinal season numbers (1–16, from TMDB) — neither
  app has a season-remapping feature, so the fix bypasses Seerr's season numbers entirely,
  monitors every season Sonarr itself actually has, and triggers a full series search.
- Seerr's cached root folder path going stale (the exact bug in this README's own
  Troubleshooting section) — checked globally, independent of any one request, so it
  warns before the *next* request fails rather than after.
- The normal healthy end state — paused at its seed target *and* already confirmed
  imported, awaiting `scripts/seedbox-cleanup.py`'s next pass — is explicitly rendered as
  "done," not a stall. Getting this backwards would make the dashboard cry wolf on every
  successful download, since that's the expected terminal state for anything with
  `max_ratio_act=0` (Pause, see section 9's warnings).
- **Downloaded, but still RAR-archived** — the torrent finished and is seeding, but
  Sonarr/Radarr never imports it. Old scene-release packaging split the real video into
  multi-part RAR archives (`.rar` + `.r00`, `.r01`, ...) that nothing in this pipeline
  auto-extracts; only a small sample (if any) is visible to the *arr apps, which
  correctly reject it as a Sample rather than the real episode/movie — looks like a dead
  end with no obvious cause unless you know to check staging by hand. Confirmed live
  against two independent real cases (Scrubs S08, MythBusters S20E02). The fix
  extracts every unextracted first-volume `.rar` it finds with 7-Zip, then triggers a
  Sonarr/Radarr rescan (`DownloadedEpisodesScan`/`DownloadedMoviesScan`) so the
  newly-visible files get imported. **The background sweep runs this fix by itself**
  (`DASHBOARD_AUTO_EXTRACT`, on by default): no push, no button, just an "Extracted
  automatically" line in the in-app notification list. A failed unpack is retried on
  the next two sweeps, since the usual cause is rclone not having brought down every
  volume yet; only a third failure pushes. The button is still there for doing it by
  hand.
  **Archives are inspected before anything is unpacked, and again afterwards.** If
  7-Zip's listing shows an executable, script, installer, shortcut or disk image (`.exe`,
  `.scr`, `.bat`, `.msi`, `.lnk`, `.iso`, ...), a symbolic or hard link, a path that
  leaves its own folder, or a password, nothing from that release is extracted,
  automatically or by button, and you get one "Archive blocked, not extracted" push
  naming the file. What 7-Zip actually wrote is then checked a second time in the
  `_extracting/` staging folder before any of it is moved to where Sonarr/Radarr look, so
  a listing that lies does not get through. It's an extension tripwire for the obvious
  fake release, not a virus scan, and not a sandbox: 7-Zip still runs inside the
  dashboard container. A blocked release stays in staging until you remove it from the
  seedbox client.
  Three things are *not* a refusal: an archive with no video in it (a `Subs/` or
  `Sample/` folder, a subtitle pack) is left alone while the rest of the release is
  extracted; an archive 7-Zip cannot read yet (a volume still syncing, a stalled mount)
  counts as an ordinary failed attempt and is retried; and too little free space for the
  unpacked size fails the attempt before anything is written. After a successful unpack
  the diagnosis stays quiet for two hours while the import runs; if the download is still
  flagged after that, the unpack didn't fix it and the normal push goes out.
  `python -m unittest discover -s tests` runs the checks for all of this.

**Fix buttons** (each is preview-then-confirm — nothing mutates until you click confirm a
second time): push Seerr's corrected root folder, retry a failed request, force a Prowlarr
indexer resync, raise an indexer's Minimum Seeders, confirm a Manual Import, search live
and show why nothing's grabbed, monitor a series' real seasons and search, extract
unextracted RAR archives and import, or run `rclone-sync.py`/`seedbox-cleanup.py`
immediately instead of waiting for their schedule. The cleanup button's preview is
literally that script's own `--dry-run` output — nothing to reimplement, it already makes
the exact judgment call the preview needs.

### Now playing (`/streams`, admins only)

Who is watching what on Jellyfin right now: title, user and device, home or away, progress,
and whether the stream is direct play, a remux or a transcode (with the codec, GPU or CPU,
and Jellyfin's stated reason). Refreshes every 10 seconds. Each stream has Pause/Resume and Stop buttons where the player accepts them (some, like the Android app's native player, don't) and a box that pops a message on that screen, the same as Jellyfin's own dashboard. The page, its partial and the
header link are restricted to Jellyfin administrators, since it shows other people's
viewing. It needs `JELLYFIN_API_KEY` in `.env` (the same key `provision.py` uses) and is
fetched only while the page is open. Host statistics are deliberately not here; that is
`matey`'s job.

### Library completeness (`/library`)

A second page, distinct from the per-request tracing above: which shows/movies Sonarr
or Radarr have marked monitored but don't actually have a file for yet, sorted
worst-first. Pulled entirely from already-fetched data (Sonarr/Radarr's own
`episodeCount`/`episodeFileCount` stats) — no new API calls just to render the list.
Deliberately **not** a total inventory of the whole library, just what's missing; and
deliberately does **not** run a live release search for every gap up front, since a
single search can take 10-30+ seconds and a show can have hundreds of gaps. Two
one-click actions per gapped show instead: **Diagnose (sample search)** checks one
representative missing episode against every indexer and shows what it finds
(read-only), and **Search now** triggers Sonarr's own live search for every missing
episode of that show (the same thing its "Search Monitored" button does).

New content showing up in Jellyfin without a manual scan is a separate concern from
this page — see the note on Sonarr/Radarr's native Jellyfin connection below.

### Push notifications

A background sweep (`dashboard/sweep.py`, run from the poller on its own tier — see
`DASHBOARD_NOTIFY_POLL_SECONDS` below) runs the same real diagnosis engine as the
"stalled only" filter across every matched request, on its own schedule, independent of
whether anyone's looking at the page. The first time a diagnosis appears (or re-appears
after having cleared), it fires a push via ntfy — reusing the exact same `NTFY_SERVER`/
`NTFY_TOPIC` vars `scripts/rclone-sync.py` already uses, so anything already subscribed
on your phone just starts receiving these too. A diagnosis still open on the next sweep
does **not** re-notify; if it stops firing (fixed, or the underlying condition resolved)
its record clears, so if the exact same problem shows up again later it's treated as new
and notifies again rather than staying silently suppressed forever — **unless it was
cleared less than 24 hours ago**, in which case the old record is re-opened silently
(`REOPEN_WINDOW_HOURS` in `state.py`). That window exists because some rules flap on
their own inputs: the no-seeders rule reads the torrent's live seeder count, which on a
dying swarm flickers between 0 and 1 from one poll to the next, and without the window
every flicker back to 0 was a fresh push (23 for one torrent in two days, seen live).
Clearing is also skipped entirely for any sweep in which a source failed to fetch or a
request failed to trace — a rule going quiet because Sonarr timed out is not the
condition resolving.

Notifications are **grouped and batched by category, not sent one per diagnosis**: one
push per problem type per sweep, naming every title it hit — `No seeders (3)` /
`Tires (x2); The Curse; Nathan for You`. This went through two rounds. The first grouped
per title, the same fix `scripts/rclone-sync.py` applies to its own per-file
notifications: a season pack spans several attempts, each of which can trip the same
rule, and per-diagnosis pushing turned one stuck show into a wall of near-duplicates
(confirmed live: 8 pushes for one title). That still left a sweep that found the same
problem across six shows sending six identical-looking pushes, hence the transpose to
per-category. A title with two different problems appears in both pushes; a title that
tripped one rule across several attempts collapses to an `(xN)` suffix. Every diagnosis a
rule returns is automatically eligible — nothing extra to wire up when adding a new rule,
see `.claude/skills/dashboard-add-rule`.

Every push is also mirrored in-app: the bell icon in the header (every page, via
`/partials/notif-badge`) shows an unread count and links to `/notifications`, a full list
of every batched notification ever sent. A row links back to its request when the
category hit exactly one title; a multi-title row names them all in its message instead.
Visiting the page clears the badge. This works independent of ntfy — leaving `NTFY_TOPIC`
blank (a supported, real setup — see `.env.example`) still populates the in-app list, it
just skips the actual push.

### The request list: filters, sorting, and service health

The list page has a search box, type/status filters, and a sort order — all cheap and
instant, computed from whatever the background poller already fetched, no extra API
calls. There's also a **"Stalled only"** checkbox that's a different animal: it runs the
*real* diagnosis engine (a full trace + rule evaluation, same as opening a single
request) concurrently across every matched request, capped at 8 at a time so it doesn't
hammer Sonarr/Radarr/Prowlarr with 100+ simultaneous calls. That's genuinely slow (tens of
seconds to a couple of minutes depending on how busy the *arr apps already are) — it's
doing real work, not reading a cache, and one slow/unreachable source just gets skipped
rather than failing the whole filter.

Above the list, a **service health** section shows at-a-glance stats per app (series
count, missing episodes, queue size, indexer count, pending requests, active torrents,
etc.), split into **Services** (Sonarr/Radarr/Prowlarr/Seerr) and **Torrent clients**
(qBittorrent, and Transmission in seedbox mode) — all from the same already-fetched
snapshot data, no extra cost. Distinct from the smaller health-pill strip next to it,
which is about *poll connectivity* (is the background poller currently able to reach each
source), not service-level stats.

### Access and auth

Runs as a plain host process, not a container — the two script-triggering fix buttons
need real `subprocess` access to Windows-only scripts (`rclone-sync.py` hardcodes an
`rclone.exe` path and `CREATE_NO_WINDOW`), the same reason every other scheduled script in
this repo runs on the host. Caddy fronts it via `host.docker.internal`, the special
Docker Desktop DNS name for reaching a host process from inside a container:
`reverse_proxy host.docker.internal:8099`.

Reachable two ways, same as Jellyfin/Seerr:
- **LAN**: `http://stats.{$DOMAIN}`, plain HTTP, no TLS involved (same reasoning as every
  other LAN-only route in section 5) — still requires signing in once the page loads.
- **Public**: `https://stats.{$DOMAIN}`, real Let's Encrypt cert via the same DNS-01 setup
  as section 6, Cloudflare-proxied, rate-limited the same way (300 req/min general, 10
  req/min on `/login` specifically) — **including the `not remote_ip private_ranges`
  guard** on both zones. Without it, every LAN device sharing Docker Desktop's collapsed
  `172.18.0.1` identity (see the Troubleshooting entry on this) would share one rate
  budget and trip false 429s from nothing more than normal local use.

**Login is Jellyfin-credential delegation, the same mechanism Seerr itself uses**: the
dashboard's own login form forwards the submitted username/password straight to
Jellyfin's `POST /Users/AuthenticateByName` and trusts Jellyfin's answer — not real SSO,
no shared token, just the same household credentials working for both apps with nothing
extra to manage. Any Jellyfin account can sign in and view traces; only accounts where
Jellyfin reports `Policy.IsAdministrator: true` can see or run fix-action buttons, since
those mutate real Sonarr/Radarr/Seerr config and this is now reachable from the internet.

A session lasts 14 days, but its rights are not frozen at login: with `JELLYFIN_API_KEY`
set, the dashboard re-asks Jellyfin about the account (at most once a minute), so an admin
you demote loses the buttons within a minute and a disabled or deleted account is signed
out. The session cookie is `HttpOnly`, `SameSite=Lax`, and `Secure` when you came in over
HTTPS. Every state-changing request is a POST, and a POST whose `Origin` is any other
site, including another hostname on the same domain, is refused with a 403.

### Setup

1. `pip install -r scripts/requirements.txt -r dashboard/requirements.txt`
2. Create the DNS record and add it to `DDNS_RECORDS` the same way as section 6's other
   public hostnames — `stats.{$DOMAIN}` needs its own Cloudflare `A` record (proxied) and
   a slot in `.env`'s `DDNS_RECORDS` list.
3. Add a Pi-hole Local DNS record for `stats.{$DOMAIN}` → this machine's LAN IP (section
   5) if you want it reachable by name from inside the house too, not just publicly.
4. `.env`: `DASHBOARD_PORT` (default `8099`), `DASHBOARD_POLL_SECONDS` (default `30`),
   `DASHBOARD_HISTORY_POLL_SECONDS` (default `180`), `DASHBOARD_STALL_MINUTES` (default
   `60`), `DASHBOARD_RETENTION_DAYS` (default `90`), `DASHBOARD_NOTIFY_POLL_SECONDS`
   (default `900` — how often the background notification sweep runs, see "Push
   notifications" above) — see `.env.example`. No Jellyfin connection vars needed; it
   reads them from Seerr's own `settings.json`. Push notifications reuse `NTFY_SERVER`/
   `NTFY_TOPIC` from section 9 — leave `NTFY_TOPIC` blank to disable pushes entirely
   without affecting the in-app notifications list.
5. **Run it**: `python -m dashboard.run` (needs `-m`, not a bare file path — it's a
   package, unlike the standalone `scripts/*.py` files). For it to survive logoff/reboot,
   register it as a Task Scheduler task the same way as the other scheduled scripts, but
   with an **At log on** trigger (not a repeating interval — this is a long-running
   server, not a periodic job) and **no execution time limit** (the default kills anything
   still running after 72 hours, which for a server means "kills it after 3 days"):
   ```powershell
   $action = New-ScheduledTaskAction -Execute "C:\Users\drcor\AppData\Local\Programs\Python\Python39\pythonw.exe" `
     -Argument "-m dashboard.run" -WorkingDirectory "C:\Users\drcor\acquisitions"
   $trigger = New-ScheduledTaskTrigger -AtLogOn
   $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 1)
   Register-ScheduledTask -TaskName "acquisitions-dashboard" -Action $action -Trigger $trigger -Settings $settings
   ```
   (This needs to be run from an elevated/admin PowerShell on this machine — registering
   an At-log-on task isn't always permitted from a standard session.)
6. Check `<CONFIG_ROOT>\dashboard\dashboard.log` if it doesn't come up — same
   `RotatingFileHandler` + startup-exception pattern as every other scheduled script here.
7. **Restarting after a code change: use `Stop-ScheduledTask`/`Start-ScheduledTask`, not
   `Stop-Process`.** Once registered, the task runs under Task Scheduler's own session
   context — `Get-Process python | Stop-Process -Force` from an ordinary shell can fail
   silently against it (the process survives, `Start-ScheduledTask` afterward then fails
   to bind the port since the old process still holds it, and *that* fails silently too).
   Confirmed live: this left a stale process serving hours-old code with no obvious error
   until a genuinely new route 404'd. `Stop-ScheduledTask -TaskName "acquisitions-dashboard"`
   followed by `Start-ScheduledTask -TaskName "acquisitions-dashboard"` works regardless of
   session context; verify via `dashboard.log`'s `Started server process [PID]` line and a
   `curl http://127.0.0.1:8099/health` check rather than `Get-Process`, which doesn't
   reliably show Task-Scheduler-launched processes from an unrelated shell anyway. See the
   `dashboard-restart` skill.

### Known limits

History lookups for the request list are capped at one page (250 records) per app, same
horizon `scripts/seedbox-cleanup.py` already accepts — anything that scrolled off before
the dashboard's first run won't show on a request whose grab predates that. Opening a
single request's full trace bypasses this (it queries that item's history directly), so
this only affects the list view's freshness for very old requests. There's no test suite
in this repo (see CLAUDE.md) — this was verified by hand against the live stack during
development, including two real bugs it caught and fixed: a fully-imported movie briefly
showing a false "import blocked" (Sonarr's queue can keep a stale entry for a downloadId
that already completed) and a stage-track showing "unknown" instead of "done" for
completed grabs whose torrent had already been cleaned up from the client.

---

## Satisfactory: an unrelated add-on game server

Not part of the movie/TV pipeline at all — a `compose.yaml` service
(`wolveix/satisfactory-server`) added the same way as everything else here, but with a
genuinely different exposure story worth understanding before assuming it works like
Jellyfin/Seerr do:

**Caddy is not involved, at all.** This stack's Caddy build
(`Dockerfile.caddy`) only has the `caddy-dns/cloudflare` and `mholt/caddy-ratelimit`
plugins, and its `servers` block is pinned to `protocols h1 h2` — HTTP/HTTPS only.
Satisfactory speaks raw UDP/TCP game traffic on port `7777` (both) plus TCP `8888` for
its messaging/management API, which physically cannot pass through an HTTP-only
reverse proxy. So instead of a Caddy site block and a Cloudflare-proxied DNS record,
this needs:

1. **A router port-forward** — TCP `7777`, UDP `7777`, and TCP `8888`, all pointed at
   this machine's LAN IP. On a double-NAT setup (an ISP modem/router in front of a
   second router), both hops need the forward, not just one.
2. **Connect by raw WAN IP**, not a hostname — `curl -s https://api.ipify.org` gets the
   current one. No DNS record, no `DDNS_RECORDS` entry; deliberately kept simple.

**The real tradeoff to know**: unlike `watch`/`stats`/the apex hostname, a directly
port-forwarded service has none of Cloudflare's WAF, rate limiting, or origin-IP-hiding
in front of it — the game server is exactly as exposed as the port-forward makes it,
nothing more.

`${CONFIG_ROOT}/satisfactory` holds game files, saves, and backups (8GB+ on first run —
the container downloads the dedicated server itself on startup unless `SKIPUPDATE=true`
is set). `SATISFACTORY_MAXPLAYERS` in `.env` overrides the default player cap (`4`) if
set.

See the global `self-host-service` skill (`~/.claude/skills/`, not scoped to this repo)
for the general version of the decision this section is a worked example of — HTTP
service behind a reverse proxy vs. a raw port-forwarded one — for whatever gets added
to this stack next.

---

## RomM: a retro game library (`games.{$DOMAIN}`)

Also outside the movie/TV pipeline, but the *opposite* exposure story from Satisfactory:
[RomM](https://romm.app) is a plain HTTP web app, so it takes the normal Caddy +
Cloudflare path — `http://games.{$DOMAIN}` on the LAN (`lanonly`), `https://games.{$DOMAIN}`
publicly with the same rate-limit shape as `watch`/`stats`/apex (login zone on RomM's
`/api/login`, `/api/token` and password-reset paths). It's the fourth public hostname:
its own proxied Cloudflare `A` record, a slot in `DDNS_RECORDS`, and a Pi-hole Local DNS
record for the LAN name (section 5). RomM has its own accounts (admin/editor/viewer roles,
invite links), so sharing with someone means creating them a RomM user — Jellyfin isn't
involved. First visit shows RomM's own setup wizard (create the admin account) — do that
before handing out the link, or the first visitor gets to.

**Two containers** (`compose.yaml`): `romm` (`rommapp/romm:5`, major-pinned — it runs its
own DB migrations on start, so minor bumps are safe to take implicitly, a major bump should
be deliberate) and `romm-db` (`mariadb:11`). Redis is bundled inside the RomM image. The
database lives in the `romm_db` named volume, **not** under `${CONFIG_ROOT}` like every
other app here, on purpose: InnoDB on a Windows bind mount through Docker Desktop is a
known corruption/perf trap and RomM's own docs say to use a volume. Config, saves/states
(`assets/`) and scraped artwork (`resources/`) are normal `${CONFIG_ROOT}/romm/...` bind
mounts. Backup = `assets/` + `config/` + a DB dump:

```bash
docker exec romm-db mariadb-dump --user=romm --password="$ROMM_DB_PASSWORD" \
  --single-transaction --databases romm > romm-db-$(date +%F).sql
```

**Library layout** (`ROMS_ROOT` in `.env`, mounted as `/romm/library`):

```
<ROMS_ROOT>/roms/<platform-slug>/   game files, or one folder per multi-file game
<ROMS_ROOT>/bios/<platform-slug>/   firmware, using the exact filenames the core expects
```

Slugs are RomM's own (`snes`, `gba`, `psx`, `genesis`, … — full list at
https://docs.romm.app/latest/platforms/supported-platforms/). **The folder name has to
be the slug exactly, lowercase** (`n64`, not `N64`) — or be mapped to one in
`${CONFIG_ROOT}/romm/config/config.yml` under `system.platforms`. The match is
case-sensitive, and getting it wrong fails quietly: RomM still shows the platform under
its proper name, but creates it as a *custom* platform with no IGDB/Hasheous/RA ids, so
every ROM in it comes back "not identified" in a fraction of a second because no
provider is ever asked. Seen live with an `N64` folder (297 clean No-Intro dumps, zero
matches); `SELECT slug, igdb_id FROM platforms` in `romm-db` shows it at a glance — a
NULL `igdb_id` on a mainstream console is this. The reference deployment maps its
uppercase `GB`/`GBC`/`NES`/`N64` folders and its libretro-style `bios/` folders
(`Nintendo - Game Boy Advance` etc.) there. Name new folders as lowercase slugs and
none of this comes up — which also matters on a case-sensitive filesystem (the NAS). RomM checks for the lowercase `roms` folder literally; the
reference `ROMS_ROOT` actually has `Roms/` on disk and works anyway because Docker
Desktop's Windows bind mounts resolve paths case-insensitively (verified with a
throwaway container, not assumed — don't "fix" the casing).

**Adding games**: drop files into `roms/<slug>/`, then Library → Scan in the UI. On
Windows the nightly rescan (`SCHEDULED_RESCAN_CRON`, 4am) also picks them up, and RomM's
filesystem watcher is deliberately **off** there — it relies on inotify, which doesn't
reliably cross the NTFS-into-Linux bind-mount boundary, the same reason Jellyfin's
realtime monitor is only a backup on that host (CLAUDE.md). On the NAS it's the reverse
(`compose.nas.yml`): Btrfs delivers inotify events, so the watcher is on and the nightly
crawl is off — nothing periodic touches the drive. Hasheous (hash-based matching, no account) is always on;
IGDB/SteamGridDB/RetroAchievements/ScreenScraper are optional keys in `.env`, blank = off.

**Gotchas worth knowing before they bite:**

- Cloudflare's free-tier proxy caps request bodies at 100 MB, so uploading big ROMs
  through the *public* hostname's Upload button fails at the edge, not in RomM — use the
  LAN hostname or just the folder. Downloads and in-browser play aren't capped.
- In-browser play (EmulatorJS) needs HTTPS for PSP specifically (`SharedArrayBuffer`);
  everything else works over the plain-HTTP LAN name too. Heavy cores (Saturn, Dreamcast,
  PSP) are CPU-bound on the *player's* device, not this server.
- `ROMM_SESSION_SECURE_COOKIE` stays at its default (off) — turning it on breaks login on
  the plain-HTTP LAN name. `ROMM_BASE_URL` is the public URL so invite links and QR codes
  point at the right place.
- Host port is `8085`, not RomM's default `8080` — local-mode qBittorrent owns 8080.
- `romm-db` is never published to the host; `romm` reaches it container-to-container.

### Game requests: GG Requestz

[GG Requestz](https://github.com/XTREEMMAK/ggrequestz) is the games-side Seerr: people
search IGDB, request a title, and each game is cross-checked against RomM ("Available").
It fetches nothing; a request is a note to the admin. Three services on the `romm`
profile (`ggrequestz`, `ggrequestz-db`, `ggrequestz-redis`), `.env` keys `GGREQUESTZ_*`.

- **LAN-only for now**: `GGREQUESTZ_URL` (the host's IP, port `GGREQUESTZ_PORT`), no Caddy
  route. That URL must be exactly what people type: it is the app's `ORIGIN`, and form
  posts from any other address are refused. Going public later means a Caddy block, a
  DNS record and changing `GGREQUESTZ_URL` to the `https://` hostname.
- **Accounts are its own**, not Jellyfin's (it speaks OIDC only). The first visit to
  `/setup` creates the admin; self-registration is off, the admin adds users.
- **RomM cross-check** needs `GGREQUESTZ_ROMM_TOKEN`: a RomM Client API Token with the
  `roms.read` scope (RomM > profile > API tokens). Without it the app works, minus
  "Available".
- **Notifications**: `GGREQUESTZ_WEBHOOK_URL` is an ntfy templated publish URL
  (`http://ntfy:8086/<topic>?tpl=1&t={{.title}}&m={{.message}}&auth=...`, `auth` being
  `base64url("Bearer <token>")` without padding). The app posts only when a request is
  *approved*, so turn on **Settings > auto-approve** if every request should push;
  admins' own requests always approve.
- It has had serious security fixes (an auth bypass in 1.2.3, two critical issues in
  1.5.1). The image is major-pinned (`:1`) so `update-images.py` takes point releases
  weekly; keep it that way before making it public.
- Backup: `docker exec ggrequestz-db pg_dump -U ggrequestz ggrequestz > ggrequestz.sql`.

### Fetching games (the dashboard's Games page)

GG Requestz's webhook (`GGREQUESTZ_WEBHOOK_URL`) points at the dashboard
(`http://dashboard:8099/hooks/game-request?key=<GAMES_HOOK_KEY>`), and `dashboard/games.py`
does the rest:

1. **Search.** The moment a request arrives it searches every Prowlarr indexer (Console,
   PC and Other categories only) and ranks the results for the requested platform, then
   sends one push ("Game request: X, 9 results, top: ...") that opens `/games`.
2. **Pick.** On `/games` (Jellyfin admins only) each result shows size, seeders, indexer
   and warnings: *for another platform*, *PC or other system*, *collection*, *bundles an
   emulator*, *hack, translation or beta*, *big for one game*, *no seeders*. Nothing is
   downloaded until someone taps **Get**. You can also search for a game there yourself.
3. **Download.** The release goes to the same seedbox client Sonarr/Radarr would use for
   that indexer: the private tracker to qBittorrent (`RATIO_CATEGORY`, with
   `PRIVATE_TRACKER_SEED_*` applied to the torrent), everything else to Transmission.
   Both land in folders `rclone-sync.py` already mirrors home.
4. **Import.** Once the download has finished *and* synced, the poller checks it and
   copies the ROM(s) into `${ROMS_ROOT}/roms/<platform>/`, asks RomM to scan that platform
   (`ROMM_API_TOKEN`, a Client API Token with `tasks.run`), and pushes "Ready in RomM".
   A game made of several files (`.cue` + `.bin`s) gets its own folder.
5. **Cleanup.** When the seedbox client stops the torrent at its seed target, the
   dashboard removes it with its data. `seedbox-cleanup.py` only removes what
   Sonarr/Radarr imported, so it never touches these.

What an import refuses or stops for:

- **Refused, never copied:** anything executable or script-like anywhere in the download
  (the "ROMs + emulator" packs), links, and archives whose listing shows the same or a
  path outside the archive. Disc images (`.iso`, `.img`) are allowed here, unlike in
  video extraction, because that is what a disc-based console game is.
- **Needs a look:** more than six ROM files (a collection; **Import them all** overrides),
  no ROM for the chosen platform in it, a RAR-packed release, or a different file of the
  same name already in the library.

Only `DOWNLOAD_MODE=seedbox` is supported. The webhook path is closed on both Caddy routes
for stats (the webhook travels container to container), and the key is checked as well.
On the Linux PC the ROM library is an NFS mount, which delivers no inotify events, so
`compose.pc.yml` turns RomM's filesystem watcher off and its nightly scan back on.

---

## Push notifications: the self-hosted ntfy server (`ntfy.{$DOMAIN}`)

Every notification in this stack — rclone-sync's per-file "landed" pushes, DDNS changes,
the dashboard's diagnosis sweep — goes through [ntfy](https://ntfy.sh). It used to go
through the public ntfy.sh relay, which worked until its free-tier daily message cap got
hit for real; the `ntfy` service in `compose.yaml` (`binwiederhier/ntfy:v2`, major-pinned
like RomM) is the same server self-hosted, with no cap and no shared-secret topic name.

**Routing.** `http://ntfy.{$DOMAIN}` on the LAN and `https://ntfy.{$DOMAIN}` publicly, the
same Caddy pattern as every other public hostname (own Cloudflare `A` record, `DDNS_RECORDS`
slot, Pi-hole record, rate limits with the login zone on `/v1/account*`). The phone app uses
the public hostname. The *publishers* don't: `NTFY_SERVER` in `.env` is `http://ntfy:8086`,
the container by service name, because on the NAS the scripts run inside the `dashboard`
container and a bridge-network container can't reach Caddy's macvlan address (on Windows,
where they're host processes, it's `http://localhost:8086`).

**Access.** `NTFY_AUTH_DEFAULT_ACCESS=deny-all`: nothing is readable or writable
anonymously. One-time setup after the first `docker compose up -d ntfy`:

```bash
docker exec -e NTFY_PASSWORD='<a real password>' ntfy ntfy user add --role=admin <you>
docker exec ntfy ntfy token add <you>      # prints tk_... -> NTFY_TOKEN in .env
docker compose restart dashboard            # the dashboard reads .env at start; scripts on each run
```

Then in the Android app: Settings → Manage users → add `https://ntfy.{$DOMAIN}` with that
user/password, and subscribe to `NTFY_TOPIC` on that server. (iOS additionally needs the
app's "upstream" set to ntfy.sh, which relays only the wake-up, not the message body.)

**Gotchas.** The container runs as `PUID:PGID`, so `${CONFIG_ROOT}/ntfy/data` and
`${CONFIG_ROOT}/ntfy/cache` must exist and be owned by them *before* first start — Docker
creates missing bind-mount folders as root and ntfy then can't write its databases. That's
also why it listens on 8086 inside the container rather than 80 (non-root can't bind a
privileged port). Cloudflare's proxy is fine with ntfy's long-lived subscription streams;
ntfy's 45-second keepalive stays under Cloudflare's idle timeout.

---

## Audiobooks and podcasts: Audiobookshelf (`listen.{$DOMAIN}`)

The `audiobookshelf` service is to audiobooks what Jellyfin is to video: per-user accounts
and listening progress, and phone apps (iOS/Android, "Audiobookshelf") with offline
downloads, a sleep timer and speed control. Progress syncs between phone, web and car.

**Routing.** `http://listen.{$DOMAIN}` on the LAN, `https://listen.{$DOMAIN}` publicly, the
same pattern as ntfy (own Cloudflare `A` record, `DDNS_RECORDS` slot, Pi-hole record, rate
limits with the login zone on `/login` and `/auth/*`). The phone app's server address is the
public hostname, so it works at home and away.

**Storage.** The library is `${MEDIA_ROOT}/audiobooks` (and `${MEDIA_ROOT}/podcasts`), one
folder per book (`Author/Title/` files, or `Author/Series/Title/`). The SQLite config and the
covers/cache live under `${CONFIG_ROOT}/audiobookshelf/`, which is local disk on the PC. All
four folders must exist and be owned by `PUID:PGID` before first start, the same as for ntfy.

**First run.** The first visitor creates the root account, so do it straight after the
container starts. Then add a library pointed at `/audiobooks`, and create a user per person.

**Acquisition.** None yet: there's no request button, and nothing downloads books. Readarr,
the *arr app for books, was retired upstream; LazyLibrarian is the candidate if your
indexers turn out to carry audiobooks. Books you've bought elsewhere can be dropped into the
library folder by hand.

Audiobookshelf also makes its own nightly backup (Settings → Backups, 01:30, keep 2) into
`/backups`, which is `${MEDIA_ROOT}/backups/audiobookshelf` on the NAS. Its backup *path*
is stored in its database, not in compose. After its library is matched (Audible.com
provider), **Prefer matched metadata** is left off on purpose: Audible's listings put
"(Unabridged)" in titles and, for some editions, a promo-video URL where the title belongs,
and that setting would let a re-match overwrite hand-fixed titles.

---

## Streaming: Owncast (`stream.{$DOMAIN}`)

The `owncast` service is a self-hosted Twitch: OBS on a gaming PC pushes RTMP to it, and it
serves an HLS web player with built-in chat. Nothing to pay for, no upload caps beyond the
house's own bandwidth.

**Routing.** `http://stream.{$DOMAIN}` on the LAN (Caddy `lanonly` block plus a Pi-hole
record pointing at Caddy, like the other hostnames). It is also public at
`https://stream.{$DOMAIN}` through a **DNS-only (grey-cloud)** Cloudflare record (in
`DDNS_RECORDS`; `ddns-update.py` only patches the IP, so the record stays grey): serving
video through Cloudflare's free proxy is restricted by its terms. That record publishes the
home IP, which is the accepted tradeoff; the other public hostnames stay protected because
their blocks import `cfonly` and drop non-Cloudflare peers. The `https://dave` block must
**not** import `cfonly` (viewers connect from their own IPs) and has no Cloudflare WAF, so
its own rate limits are the only guard. Viewers pull straight from the home upload: about
7 Mbps per Source viewer, 3.3 Mbps per 720p viewer. RTMP ingest never
goes through Caddy (it isn't HTTP): port `1935` is published on the host, LAN-only. **Don't
forward 1935 at the router.**

**OBS settings** (Settings → Stream / Output, Advanced mode):

| | |
|---|---|
| Service | Custom |
| Server | `rtmp://192.168.0.172:1935/live` (the PC host's LAN IP, not Caddy's) |
| Stream key | `OWNCAST_STREAM_KEY` in `.env` |
| Encoder | NVIDIA NVENC H.264 (the gaming PC's own GPU) |
| Rate control / bitrate | CBR, 6000-8000 Kbps |
| Keyframe interval | 2 s |
| Resolution / FPS | 1920x1080, 60 |
| B-frames / profile | 2 / high (defaults are fine) |
| Audio | AAC 160 Kbps, 48 kHz |

**Quality.** Two output variants, set in Admin → Video: **Source** is passthrough (OBS's
stream copied as-is, no re-encode, no GPU), so its quality and bitrate are whatever OBS
sends; **720p** is 1280x720@60, ~3 Mbps, encoded with `h264_nvenc` on the RTX 2070 Super
(the GPU grant is in `compose.pc.yml`, like Jellyfin's). The player picks between them
automatically. Each non-passthrough variant is one NVENC session while live, shared with
Jellyfin's transcodes under the GeForce per-system session cap, so keep the list short.
The official `owncast/owncast` image can't do this -- its Alpine ffmpeg has no NVENC, and
musl can't load the driver libraries anyway -- so `Dockerfile.owncast` copies Owncast's
static binary onto Debian, whose ffmpeg has `h264_nvenc`. Owncast's version is pinned in
that file's `FROM` line (there are no major tags); `update-images.py` refreshes only the
Debian layer.

**Admin.** `http://stream.{$DOMAIN}/admin`, user `admin`, password `OWNCAST_ADMIN_PASSWORD`
in `.env` -- the container passes it as `-adminpassword` on every start, so changing it is
an `.env` edit plus `docker compose up -d owncast`. Every other setting (name, codec,
variants, chat, stream keys) lives in Owncast's SQLite database under
`${CONFIG_ROOT}/owncast` (local SSD; the nightly app-data backup snapshots it, minus the
`hls/` segments). The stream key is stored there too, so rotating it is `.env` plus:

```bash
P=$(grep -oP '^OWNCAST_ADMIN_PASSWORD=\K.*' .env); K=$(grep -oP '^OWNCAST_STREAM_KEY=\K.*' .env)
docker exec owncast curl -s -u "admin:$P" -X POST localhost:8080/api/admin/config/streamkeys \
  -d "{\"value\":[{\"key\":\"$K\",\"comment\":\"OBS\"}]}"
```

Owncast's directory listing and federation are off; leave them off unless the stream should be discoverable by strangers.

---

## Offline Wikipedia: Kiwix (`wiki.{$DOMAIN}`)

The `kiwix` service (`ghcr.io/kiwix/kiwix-serve`) serves offline copies of whole reference
sites from ZIM files: full English Wikipedia with images, Project Gutenberg's English
books, iFixit's repair guides and WikiMed (Wikipedia's medical articles, small enough to
keep even if the big one ever goes). Each book has its own full-text search, plus a search
across all of them from the library page.

**Routing.** `http://wiki.{$DOMAIN}`, **LAN-only**: a Caddy `lanonly` block plus the Pi-hole
record `192.168.0.2 wiki.<domain>` (`pihole-FTL --config dns.hosts`, like the others). No
`https://` block, no Cloudflare record, no `DDNS_RECORDS` entry. Port 8080 stays internal.

**Storage.** `KIWIX_ROOT` (`/volume2/media2/kiwix`, Volume 2 on the NAS; Volume 1 is too
full) holds the ZIMs and `library.xml`, owned `PUID:PGID`. The container mounts it
read-only at `/data` and runs `--library --monitorLibrary /data/library.xml`, so a changed
`library.xml` goes live within seconds without touching the container. ZIMs are read-only
at runtime, so NFS is fine. They are not under `${CONFIG_ROOT}`, so the nightly app-data
backup doesn't include them (nothing to back up: they re-download). As of 2026-12:

| Book (`KIWIX_BOOKS`) | File | Size |
|---|---|---|
| `wikipedia_en_all_maxi` | `wikipedia_en_all_maxi_2026-08.zim` | 118.7 GB |
| `gutenberg_en_all` | `gutenberg_en_all_2025-11.zim` | 206.1 GB |
| `ifixit_en_all` | `ifixit_en_all_2026-12.zim` | 4.0 GB |
| `wikipedia_en_medicine_maxi` | `wikipedia_en_medicine_maxi_2026-10.zim` | 1.7 GB |

`--nodatealiases` adds date-less URLs, e.g. `/content/wikipedia_en_all_maxi/Main_Page`,
that keep working across monthly swaps: bookmark those, not the dated ones search returns.

**Updates: `scripts/kiwix-update.py`.** Host cron, the 3rd of each month at 10:00 UTC
(`/etc/cron.d/acquisitions`, also in `pc-migrate.sh`). For each book it finds the newest
`<book>_YYYY-MM.zim` on download.kiwix.org and, if that file isn't here yet:

1. times a 16 MB fetch from every mirror in the file's `.meta4` and downloads from the
   fastest (Kiwix's own redirector picks by location; same-country mirrors measured
   0.1 to 95 MB/s for one file), capped at `KIWIX_RATE_MBPS` (60 MB/s) so remote Jellyfin
   viewers aren't starved, re-probing if it slows to a quarter of the probe speed;
2. writes `<file>.part` and resumes it after any failure or restart (the part is re-read
   once per run to rebuild the checksum, a few minutes for the big ones over NFS);
3. renames it only after the size and the published `.sha256` match;
4. adds it to `library.xml` (`kiwix-manage` from the same image, in a throwaway
   `docker run`), then drops the older edition from the library and, a minute later, from
   disk. A book whose new edition fails keeps serving the old one.

Smallest books go first, one at a time. A second copy started while one runs exits at once
(its own flock, `/run/lock/acq-kiwix-update.lock`), so a download that outlasts a month is
safe. One ntfy push on failure, silent otherwise. First run and update run are the same code:
an empty `KIWIX_ROOT` just means everything is new. An update briefly needs room for old and
new copies of a book (~120 GB extra for Wikipedia; Gutenberg ~210 GB).

```bash
sudo python3 scripts/kiwix-update.py --dry-run     # what would be fetched / removed
sudo tail -f /volume1/docker/appdata/kiwix-update.log   # progress every 5 minutes, with ETA
# Run it by hand detached (it takes hours), the way the first download was started:
sudo systemd-run --unit=kiwix-download -p Nice=10 /usr/bin/python3 /opt/acquisitions/scripts/kiwix-update.py
systemctl status kiwix-download; sudo systemctl stop kiwix-download   # stop = pause, it resumes
```

**Adding a book.** Find its name on https://download.kiwix.org/zim/ (the filename minus
`_YYYY-MM.zim`; the first `_`-separated word must be its folder there, true for every
standard book), append it to `KIWIX_BOOKS`, and run the updater.

---

## Backing up app data (`scripts/appdata-backup.py`)

Every app's settings and database live in `${CONFIG_ROOT}` (`/volume1/docker/appdata`), on the
PC's own SSD, deliberately not on NFS. `scripts/appdata-backup.py` copies them to the NAS
every night at 08:00 UTC (`/etc/cron.d/acquisitions`, written by `pc-migrate.sh`): one
`appdata-<date>.tar.gz` in `${MEDIA_ROOT}/backups/appdata` (`BACKUP_DEST` overrides), about
0.6 GB, under a minute. It keeps 7 dailies plus one per week for 5 weeks, and pushes to ntfy
only on failure or warnings.

**What's in it.**
- `appdata/`: every app's config. Each SQLite database (Jellyfin, the *arrs, Seerr, Bazarr,
  the dashboard, ntfy, Audiobookshelf) is taken with SQLite's online-backup API, so nothing is
  stopped and the copy is consistent. Each copy is checked with `quick_check`.
- `dbs/romm-db.sql` and `dbs/ggrequestz-db.sql`: dumps of the two databases that live in
  named volumes.
- `volumes/caddy_data.tar`: Caddy's certificates.
- `repo/.env`.
- `host/etc/...`: the cron file, fstab, kmscon and matey units, and the NVIDIA apt exclusion.

**Left out on purpose**, because it all comes back by itself:
- Jellyfin's downloaded artwork (`data/metadata`, ~13 GB), cache, transcodes and logs.
- RomM's cover cache (`resources`, ~6 GB).
- Every app's `logs`/`logs.db`.
- The old hand-made `jellyfin.db.bak-*` copies.

`sudo python3 scripts/appdata-backup.py --list` shows what goes in.

The script refuses to run if the destination is on the PC's own disk, which is what the path
silently becomes if the NFS mount is down. The archives are root-only (0700/0600) because they
hold API keys and password hashes.

**Restore** (new disk or new PC, with the repo at `/opt/acquisitions` and the NFS mounts up):

```bash
sudo mkdir /var/tmp/restore && sudo tar -xzf /volume1/media/backups/appdata/appdata-<date>.tar.gz -C /var/tmp/restore
cd /var/tmp/restore
sudo cp repo/.env /opt/acquisitions/.env
sudo cp -a appdata/. /volume1/docker/appdata/        # tar kept owners (PUID:PGID, Seerr's 1000)
sudo cp host/etc/cron.d/acquisitions /etc/cron.d/     # and any other host/ file that's missing
cd /opt/acquisitions
docker compose up -d romm-db ggrequestz-db caddy
docker exec -i romm-db sh -c 'mariadb -uroot -p"$MARIADB_ROOT_PASSWORD"' < /var/tmp/restore/dbs/romm-db.sql
docker exec -i ggrequestz-db sh -c 'psql -U "$POSTGRES_USER" "$POSTGRES_DB"' < /var/tmp/restore/dbs/ggrequestz-db.sql
docker compose stop caddy
docker run --rm -i -v acquisitions_caddy_data:/data alpine tar -C /data -xf - < /var/tmp/restore/volumes/caddy_data.tar
docker compose up -d
```

Jellyfin re-fetches artwork as items are viewed or refreshed, and RomM re-fetches its covers
on its next scan.

---

## Local mode: local qBittorrent, no seedbox

**`local` mode only** (`DOWNLOAD_MODE=local` + `COMPOSE_PROFILES=local` in `.env`) —
if you're running `seedbox` mode, this doesn't apply to you; see section 9 instead.

A single `qbittorrent` container (`compose.yaml`, gated behind the `local` Compose
profile) does the actual downloading — no seedbox, no recurring cost, no private-tracker
ratio obligation to manage. The tradeoff for that simplicity: **no VPN by default**, so
public-tracker swarms see your home IP directly, and **no ratio/seed-time management**,
so it's not suitable for most private trackers with a Hit & Run rule.

### One-time first-run step (do this before running `provision.py`)

The `linuxserver/qbittorrent` image **ignores** `QBT_USER`/`QBT_PASS` in `.env` at
container start — it generates a random temporary password on first boot instead, and
you have to set the real one yourself, matching what's in `.env` so `provision.py` can
actually log in as Sonarr/Radarr's download client (real credentials, not an
authentication bypass — qBittorrent's WebUI stays properly secured):

1. `docker compose up -d` (if you haven't already)
2. `docker logs qbittorrent` — find the line `A temporary password is provided for this
   session: <password>`
3. Log into `http://localhost:8080` as `admin` with that password
4. **Set the permanent password to exactly what's in `.env`'s `QBT_PASS`** (whatever
   `scripts/setup.py` had you choose, or whatever you put there by hand): Options > Web
   UI > Authentication
5. **Set Default Save Path to `/media/downloads`**: Options > Downloads — this is not
   optional. The image's own default (`/downloads`) isn't under the `${MEDIA_ROOT}:/media`
   mount, so Sonarr/Radarr couldn't hardlink (or even see) anything downloaded there —
   the exact bug the whole hardlink migration (see the Warnings above) fixed for seedbox
   mode, reproduced locally if this step is skipped.

Then run `scripts/provision.py` as usual (section 2) — it configures one qBittorrent
download client per app (`urlBase=""`, since this qBittorrent serves its WebUI/API at
the root, unlike the seedbox's reverse-proxy-mounted `/qbittorrent` path — get this
wrong and it's the same silent-connection-failure shape as the Transmission `UrlBase`
gotcha in section 9), routes every indexer to it (no private/public split — that
complexity in `seedbox` mode exists specifically for a ratio-obligated tracker sharing a
box with public ones, and doesn't apply here), and still strips indexer tags (the
tag-exclusion trap in section 9's Warnings applies regardless of mode).

### Adding a VPN

If you want the privacy seedbox mode gets "for free" via being remote, `compose.vpn.yml`
routes the local qBittorrent through a WireGuard VPN (Gluetun) instead — the same shape
this stack used before the seedbox migration (Gluetun + qBittorrent sharing its network
namespace + a port-forwarding sidecar so Gluetun's forwarded port reaches qBittorrent's
own settings; see git commit `cabf8d4` for the original three-service version this was
adapted from), updated to route through the single `${MEDIA_ROOT}:/media` mount instead
of the old three-way path split that broke hardlinking, and to use the real
`QBT_USER`/`QBT_PASS` credentials local mode already sets rather than env vars
qBittorrent itself never actually read.

1. Fill in `.env`'s VPN block — `VPN_SERVICE_PROVIDER`, `WIREGUARD_PRIVATE_KEY`,
   `WIREGUARD_ADDRESSES` (see
   [Gluetun's provider list](https://github.com/qdm12/gluetun-wiki/tree/main/setup) for
   your provider's exact values) — `scripts/setup.py` prompts for these directly if you
   answer yes to "route it through a VPN?" during setup.
2. Bring the stack up with the overlay layered on top, instead of plain
   `docker compose up -d`:
   ```bash
   docker compose -f compose.yaml -f compose.vpn.yml up -d
   ```
   This **replaces** the base `qbittorrent` service's networking (no ports of its own —
   they publish via `gluetun` instead, since Docker won't let a container both publish
   its own ports and share another container's network stack) and adds `gluetun` and
   `qbittorrent-port-sync` (syncs Gluetun's forwarded port into qBittorrent's own
   settings, so peers can actually reach you through the tunnel).
3. The rest is unchanged — same first-run credential/save-path step above, same
   `provision.py` run afterward. Every subsequent `docker compose` command (restart,
   logs, down) needs both `-f` flags too, as long as you're using this overlay.

Confirm it's actually tunneling before trusting it: `docker exec gluetun wget -qO-
https://ipinfo.io/ip` should show the VPN's IP, not your real one.

### What's not relevant in this mode

`scripts/rclone-sync.py` and `scripts/seedbox-cleanup.py`'s scheduled tasks are
seedbox-only — nothing in local mode needs syncing down or cleaning up remotely, since
qBittorrent already writes straight into `${MEDIA_ROOT}/downloads`. Don't bother setting
up their scheduled tasks in this mode.

---

## Running on a Synology NAS (`compose.nas.yml`)

Everything above assumes Windows + Docker Desktop. The same stack runs on a Synology NAS
(DSM 7.2+, an x86 model — built against a DS925+) with one overlay file and a handful of
`.env` values. Every app only ever sees container paths (`/media`, `/config`), so a
migrated `${CONFIG_ROOT}` needs **no** path changes inside Sonarr/Radarr/Jellyfin/Bazarr
— the work is all on the host side.

### What's different from the Windows setup, and why

| | Windows | NAS |
|---|---|---|
| Caddy's front door | host ports 80/443 | its own LAN IP via macvlan — DSM's nginx owns 80/443 on the NAS's address and reclaims them on every DSM update |
| Dashboard + scripts | host process, Task Scheduler + `pythonw.exe` | the `dashboard` container (`Dockerfile.dashboard`: Python 3.9, rclone, 7-Zip with the RAR codec); DSM needs no Python of its own |
| Scheduled jobs | Windows Task Scheduler | DSM Task Scheduler running `docker exec dashboard python scripts/<name>.py` |
| Python → apps | `http://localhost:<port>` | service names (`http://sonarr:8989`, …) via the `*_BASE_URL` overrides, since all Python now runs inside a container |
| Satisfactory | add `satisfactory` to `COMPOSE_PROFILES` | leave it off |
| Filesystem | NTFS through Docker Desktop: case-insensitive, no reliable inotify | Btrfs: **case-sensitive** (RomM's library folder must be literally `roms/`, lowercase) and inotify works, so Jellyfin's realtime monitor is finally trustworthy here |

### One-time DSM prep

1. **Container Manager** from Package Center (provides `docker` + `docker compose`), and
   **Git Server** if you want a `git` binary.
2. **Shared folders** (Control Panel → Shared Folder — File Station can't create these):
   `media` and `roms`, recycle bin **off** (otherwise every file Sonarr/Radarr replace
   on upgrade lingers in `#recycle`). `docker` already exists. `movies/`, `tv/`,
   `downloads/` are plain subfolders of `media` — a shared folder is its own Btrfs
   subvolume and hardlinks can't cross one, the same one-mount rule as everywhere else
   in this README.
3. **SSH**: Control Panel → Terminal & SNMP. Docker needs root on DSM: `sudo docker …`.
4. `id <your user>` → that's `PUID`/`PGID` (typically `1026`/`100`).
5. Set the NAS's time zone (Regional Options) — DSM's Task Scheduler runs the jobs
   below on the system clock, not on `.env`'s `TZ`.

### Bring-up

```bash
cd /volume1/docker && git clone <this repo> acquisitions && cd acquisitions
# .env isn't in git: copy the old machine's across, then change the host-side values
# and uncomment the NAS block -- .env.example documents every one of them
sudo docker compose config --quiet && echo ok      # overlay + .env parse cleanly
sudo docker compose up -d --build
sudo docker exec caddy ip route                    # MUST say: default via <your router>
```

Keep the folder named `acquisitions` — it's the Compose project name, which prefixes the
named volumes (`acquisitions_caddy_data`, `acquisitions_romm_db`).

That `ip route` check is the one thing worth not skipping: a container on two networks
gets a single default route, and if Caddy's isn't the LAN one, LAN hostnames work and
public HTTPS silently doesn't (`compose.nas.yml`'s `networks:` comment has the why).

Then, in order: point Pi-hole's local DNS records for every `*.<domain>` hostname at
`CADDY_LAN_IP`; move the router's 443 forward to `CADDY_LAN_IP` as well; run
`sudo docker exec dashboard python scripts/provision.py` (should report everything as
already existing — it's a wiring check at this point, not a setup step).

Seerr's container runs as UID 1000 no matter what `PUID` says, so after copying config
across: `sudo chown -R 1000:1000 ${CONFIG_ROOT}/jellyseerr`. Everything else wants
`PUID:PGID`.

### Migrating the data

Stop the old stack first (`docker compose down`) — the app configs are live SQLite.

- **`${CONFIG_ROOT}`**: copy the folder as-is, then `chown -R` it to `PUID:PGID` (and
  the Seerr exception above).
- **Media**: if it lives on an NTFS drive, that drive can sit in a spare bay **without
  being initialized** (DSM lists it as unallocated — creating a storage pool on it is
  what erases it) and be mounted read-only by hand:
  `sudo mount -t ntfs -o ro /dev/sataNpM /mnt/ntfs`. Copy with
  `rsync -rtH` — the `-H` matters: the library's hardlinks between `downloads/` and
  `movies/`/`tv/` survive the trip (check first that the driver exposes them:
  `find … -links +1` should find files), where any non-hardlink-aware copy would
  store every still-seeding file twice, and an empty `downloads/` would make the next
  rclone run re-pull all of them from the seedbox.
- **`romm_db`** (a named volume, not a folder): `mariadb-dump` on the old host, restore
  on the new one — see the RomM section above. `romm_redis` is disposable.
- **`caddy_data`**: either tar the volume across or let Caddy re-issue; one re-issue is
  nowhere near Let's Encrypt's duplicate-certificate limit.
- **rclone**: put `rclone.conf` at `${CONFIG_ROOT}/rclone/rclone.conf` (on Windows it's
  `%APPDATA%\rclone\rclone.conf`). If the SFTP remote uses `key_file`, put the key under
  `${CONFIG_ROOT}/rclone/` too and fix the path inside the conf — it has to be a path
  that exists *inside the dashboard container*, which `${CONFIG_ROOT}` does.

### Splitting the library across two volumes (`MOVIES_ROOT`)

Two 8 TB drives in the DS925+ can't usefully be one pool: adding the second to a
single-drive pool makes a mirror (zero new space), and RAID 0/JBOD would mean wiping the
drive that holds everything. So the second drive is its own Basic/Btrfs **Volume 2**, and
the library splits: `movies/` moves there, `tv/` stays on Volume 1.

**What deliberately does *not* move: `downloads/`.** Hardlinks can't cross volumes, so a
staging tree on each volume would need per-app seedbox categories, four rclone pairs and
per-app remote path mappings to route every finished download to the right drive. Instead
the one staging tree stays on Volume 1 and Radarr's import **copies** across — the single,
documented exception to this README's one-mount rule. The cost is a transient duplicate of
each in-flight movie (staging copy until seedbox cleanup releases it, library copy on
Volume 2); on a volume with ~2 TB free after the split that's noise. TV, the bulk of the
library and of the traffic, keeps hardlinking exactly as before.

**Nothing inside any container changes path.** `compose.nas.yml` gives Radarr Volume 2 at
`/media` with Volume 1's `downloads/` nested at `/media/downloads`, and gives Jellyfin and
Bazarr Volume 2's `movies/` nested at `/media/movies`. Radarr's root folder, its movie
file paths, the remote path mappings, Bazarr's paths and Jellyfin's library all stay
byte-identical — which matters most for Jellyfin, whose item ids derive from paths: a
moved library path would reset every movie's watched status.

**Procedure** (one-off, on the NAS; `media2` = the shared folder on Volume 2):

```bash
# 1. nothing writes to movies/ while it copies (Jellyfin only reads -- leave it up)
sudo docker compose stop radarr bazarr
# 2. copy (hours: ~1.6 TB at SMR speeds). -H keeps multi-file movies' own links; links
#    INTO downloads/ are meant to break -- the staging copy stays behind on Volume 1
sudo rsync -aH --info=progress2 /volume1/media/movies/ /volume2/media2/movies/
# 3. verify: zero files to transfer
sudo rsync -aHn --stats /volume1/media/movies/ /volume2/media2/movies/ | grep -E "transferred|created"
# 4. the Synology-ACL gotcha from the bring-up, again, for the new shared folder
sudo chown -R 1026:100 /volume2/media2 && sudo chmod -R u+rwX,g+rwX,o+rX /volume2/media2
# 5. point the stack at it; this recreates Jellyfin too, so check for sessions first
echo MOVIES_ROOT=/volume2/media2 >> .env   # or edit; see .env.example's NAS block
sudo docker compose up -d radarr bazarr jellyfin dashboard
# 6. only after Radarr shows no missing files and Jellyfin plays a movie from it:
sudo mv /volume1/media/movies /volume1/media/movies.old && df -h /volume1 /volume2
# 7. REQUIRED right after that mv (check for Jellyfin sessions first):
sudo docker restart jellyfin bazarr
# ... and a few days later: sudo rm -rf /volume1/media/movies.old
```

`sudo docker exec radarr ls /media/movies | head` and `sudo docker exec radarr ls
/media/downloads` prove the nested mounts: the first lists Volume 2, the second Volume 1.

**Step 7 is not optional, and the empty `movies/` folder it leaves on Volume 1 must stay.**
A nested bind mount needs a directory on the *outer* mount to sit on, and here that
directory is `/volume1/media/movies` -- the very folder step 6 renames away. Linux lets
you rename or delete a directory that's a mountpoint in another mount namespace, and the
container's mount survives it, but with no directory entry leading to it any more: inside
Jellyfin `ls /media/` simply has no `movies`, `docker inspect` still lists the mount, and
the log says `Skipping realtime monitor for "/media/movies" because the path does not
exist`. Seen live on the DS925+ (2026-10-07 to 10-11): Radarr kept importing to Volume 2
while Jellyfin and Bazarr silently stopped seeing any movie added after the move. A
container restart re-performs the mounts, and Docker recreates the mountpoint directory
on the host as a side effect -- that is why an empty `/volume1/media/movies` reappears,
and deleting it "to tidy up" puts both containers straight back into this state until
their next restart.

### Pi-hole on the NAS

*(On the Linux PC host it's the same service, same macvlan address; it moved there from the
desktop on 2026-12-09 by exactly the migration below. The PC's own resolver is the router,
which forwards to Pi-hole, so the host never needs to reach the macvlan address itself.)*

Pi-hole used to be a separate compose project on the Windows desktop, which made the
desktop load-bearing for every device's DNS. On the NAS it's a service in
`compose.nas.yml` with its own macvlan address (`PIHOLE_LAN_IP`, same mechanism as Caddy),
so it owns ports 53 and 80 on that IP and nothing on DSM collides with it.

**Two macvlan facts that bite:**

- The NAS host cannot talk to a macvlan container. So the NAS's **own** DNS servers must be
  set by hand (Control Panel → Network → General → "Manually configure DNS server") to the
  router or a public resolver, never to `PIHOLE_LAN_IP`. Otherwise every lookup the NAS
  itself makes fails: image pulls, DSM updates, and the seedbox hostname from inside the
  `dashboard` container, which inherits the host's resolver. Containers on the bridge
  network resolve through Docker's embedded DNS → the host's resolver, so this covers them.
- The LAN only uses it because the router hands it out: Google Wifi → Network settings →
  Advanced networking → DNS → Custom → `PIHOLE_LAN_IP`. Devices pick the change up on
  their next DHCP renewal (toggle Wi-Fi to force it).

**Migration** (one-off): export the old instance (Settings → Teleporter, or
`GET /api/teleporter` with a session id), bring the new one up, import the archive the
same way. Everything comes across: local DNS records, the `filter-rr=HTTPS` dnsmasq line
(the ECH fix, CLAUDE.md), blocklists, clients, the lot. Then move the router's DNS, confirm
`nslookup watch.correll.tv PIHOLE_LAN_IP` answers with Caddy's IP, and only then stop the
old container on the desktop.

### The inotify watch limit (realtime monitoring)

DSM ships `fs.inotify.max_user_watches=8192`. Jellyfin's realtime monitor needs one watch
per directory it watches, and the TV tree alone is thousands, so on a stock NAS it dies
with `The configured user limit (8192) on the number of inotify watches has been reached`
(seen in Jellyfin's log) and silently falls back to scheduled scans — the same "realtime
is only a backup" situation as Windows, for a different reason. Raise it with a boot-time
task: Control Panel → Task Scheduler → Create → Triggered Task → User-defined script,
event **Boot-up**, user `root`:

```
sysctl -w fs.inotify.max_user_watches=524288
sysctl -w fs.inotify.max_user_instances=512
```

Run it once by hand after creating it (sysctl values don't survive a reboot otherwise,
which is the whole point of the boot trigger), then restart `jellyfin` (and `romm`,
whose watcher has the same need) so they re-register their watches.

### Scheduled jobs

Control Panel → Task Scheduler → Create → Scheduled Task → User-defined script, user
`root`, one each, same cadences as section 9's Windows tasks:

```bash
docker exec dashboard python scripts/rclone-sync.py
docker exec dashboard python scripts/seedbox-cleanup.py
docker exec dashboard python scripts/ddns-update.py
```

Each script still logs to `${CONFIG_ROOT}` exactly as before, so the dashboard's
rclone/cleanup stage detectors keep working unchanged. `ddns-update.py`'s VPN guard is
Windows-only by construction and simply doesn't run here; a NAS with no VPN client on it
doesn't have the problem the guard exists for.

After a dashboard code change: `sudo docker compose restart dashboard` (the repo is
bind-mounted into the container, so no rebuild). After a Caddyfile change: the same
validate-then-`caddy reload` flow as everywhere else, minus the `MSYS_NO_PATHCONV=1`
prefix, which is a Git-Bash-on-Windows workaround.

---

## Running on a Linux PC with the NAS as storage (`compose.pc.yml`)

A third target, for when the NAS has the disks but not the horsepower (4 GB of RAM and no
GPU made every app swap and every transcode a software one). An ordinary Linux box with an
NVIDIA card runs **every container**; the NAS does nothing but serve its media over NFS.
Built against Ubuntu Server 26.04 with Docker from Docker's own apt repo and
`nvidia-container-toolkit`.

`compose.pc.yml` layers **on top of** the NAS overlay, not instead of it:

```bash
COMPOSE_FILE=compose.yaml:compose.nas.yml:compose.pc.yml
```

### What's different from the NAS setup, and why

| | NAS | Linux PC |
|---|---|---|
| Media paths | local volumes | the *same* paths, as NFS mounts of the NAS (`/volume1/media`, `/volume2/media2`, `/volume1/roms`) — one NFS mount per NAS volume, so Sonarr's hardlinks inside `/volume1/media` still work |
| `${CONFIG_ROOT}` | `/volume1/docker/appdata` on the NAS | the same path, but a **local SSD directory**. Never put it on NFS: every app here keeps a SQLite (or MariaDB) database in it, and those corrupt over NFS |
| `.env` | — | the NAS's `.env` with only `COMPOSE_FILE` and `LAN_PARENT_IFACE` changed (plus `COMPOSE_PROFILES`) |
| Caddy | macvlan, `CADDY_LAN_IP` | the same IP, so the router's 443 forward and the Pi-hole records don't move — plus a **pinned MAC** (below) |
| Jellyfin transcoding | software | NVENC (`runtime: nvidia`); `pc-migrate.sh cutover` flips `encoding.xml` to `nvenc` |
| Realtime library monitor | works (inotify, once the watch limit is raised) | **dead by design** — inotify doesn't cross NFS. Sonarr/Radarr's native Jellyfin connection is the only library-update path |
| Pi-hole | part of the overlay | runs here too (moved off the desktop 2026-12-09), macvlan `PIHOLE_LAN_IP`; the router's DNS points at it, and the PC host itself resolves via the router (it can't reach a macvlan address) |
| Scheduled jobs | DSM Task Scheduler | `/etc/cron.d/acquisitions`, same `docker exec dashboard python scripts/<name>.py` lines |
| `docker` | needs `sudo` | doesn't, for a user in the `docker` group |

**Only one host may run the stack at a time.** Both would claim Caddy's LAN IP and both
would write the same app databases. After a cutover the NAS's copy of the app data is
stale; delete the NAS's three scheduled tasks and don't start its stack again without a
plan to sync the data back first.

### The pinned Caddy MAC

`compose.pc.yml` sets `mac_address` on Caddy's macvlan interface (`CADDY_LAN_MAC`,
defaulting to the address older Docker derived from the IP). Docker 28+ gives a recreated
macvlan container a **random** MAC, and some routers (Google Wifi, for one) bind a port
forward to a *device* — a MAC — not an IP. Without the pin, the first `docker compose up`
after a recreate silently orphans the 443 forward: every public hostname returns a
Cloudflare `522` while every LAN route keeps working, because LAN clients reach Caddy
directly. A LAN-side `curl` does **not** test this. Test the public path through a
Cloudflare edge address instead:

```bash
EDGE=$(curl -s -H 'accept: application/dns-json' \
  'https://1.1.1.1/dns-query?name=watch.<domain>&type=A' | grep -o '"data":"[0-9.]*"' | head -1 | cut -d'"' -f4)
curl -s -o /dev/null -w '%{http_code}\n' --resolve "watch.<domain>:443:$EDGE" https://watch.<domain>/
```

### Moving the stack: `scripts/pc-migrate.sh`

On the NAS first: enable NFS (Control Panel → File Services), and give the PC's IP
read/write NFS permission with **no squash mapping** on each media shared folder, plus
read-only on the `docker` share (that's where the app data is copied from). Then, on the
PC:

```bash
sudo bash pc-migrate.sh prepare    # safe any time: mounts, fstab, pre-copies app data, pulls images
# ... on the NAS: sudo docker compose down ...
sudo bash pc-migrate.sh cutover    # final rsync of app data, NVENC, docker compose up, cron
sudo bash pc-migrate.sh rollback   # stops the stack here; then `docker compose up -d` on the NAS
```

`prepare` copies the app data while the NAS stack is still running, so the downtime in
`cutover` is only a delta sync. `cutover` refuses to run while Jellyfin still answers on
the NAS. The script also adds a systemd drop-in so Docker waits for the NFS mounts at
boot — without it a container can start against an empty mountpoint.

RomM's database is a named volume, which an `rsync` of the app data doesn't carry. Dump it
on the NAS before `down` (`mariadb-dump` into `/volume1/docker/romm-db-<date>.sql`);
`cutover` restores the newest dump into an empty `romm-db`.

---

### Keeping images current (`scripts/update-images.py`)

Nothing in Compose updates a running container. The `:latest` and major-version tags only
move when someone pulls, and the dashboard image freezes 7-Zip and rclone at whatever
shipped on the day it was built, which matters because 7-Zip unpacks archives from the
internet. `scripts/update-images.py` is the weekly refresh, from cron on Mondays at
09:30 UTC (`/etc/cron.d/acquisitions`):

1. pulls every running service's image and rebuilds `caddy` and `dashboard` on fresh base
   layers;
2. recreates **only** the containers whose image changed, never starting anything that
   was stopped and never applying unrelated compose changes;
3. skips everything in `UPDATE_SKIP` (default `jellyfin`, which is pinned and bumped by
   hand, see "Bumping the Jellyfin version");
4. holds Caddy back while anyone is watching (every stream runs through it) and the
   dashboard back while it is unpacking or syncing; those wait for the next run;
5. sends one ntfy push when something was updated, deferred or failed, and nothing
   otherwise.

`sudo python3 scripts/update-images.py --dry-run` pulls and builds but recreates nothing.
Replaced images are kept for 14 days and `${CONFIG_ROOT}/update-images.log` records the
old image ID for every recreate, so a bad update is rolled back with
`docker tag <old id> <image>` and `docker compose up -d <service>`. It runs on the host
with the system Python (stdlib only) and does not `git pull`.

---

### `matey`: a terminal dashboard for the box itself

`scripts/matey.py` is a live, read-only status board for the Linux host, for the monitor
plugged into it or an SSH session. It is separate from the trace dashboard: that one
follows a *request* through the pipeline, this one shows the *machine*.

```bash
sudo apt install python3-rich python3-psutil
printf '#!/bin/sh\nexec python3 /opt/acquisitions/scripts/matey.py "$@"\n' | sudo tee /usr/local/bin/matey
sudo chmod +x /usr/local/bin/matey

matey            # live; q or Ctrl+C to leave
matey --once     # one frame, then exit:  ssh <host> matey --once
```

What's on it: who is watching what on Jellyfin and whether each stream is direct play, a
remux or a transcode (and on the GPU or the CPU, and why); per-core CPU, memory and swap;
GPU load, encode/decode, VRAM, temperature and power; network throughput with ping to the
router, the NAS and the internet; free space on every volume, flagged loudly if an NFS
mount is missing or not answering; every container's state with CPU and memory; the
Sonarr/Radarr queues; and whether the public hostnames answer **from the internet side**
(through a Cloudflare edge address, the same test as "The pinned Caddy MAC" above). The
face in the header reports the overall mood, and names the first problem when there is one.

It runs on the host, not in a container, because it reads the host (psutil, `nvidia-smi`,
`docker ps`). It needs nothing configured beyond the repo's `.env`. On the bare Linux
console, which has no emoji or box-drawing glyphs to speak of, it switches to an ASCII
look by itself (`--plain` forces it).

#### `matey` on the box's own screen (kmscon)

Over SSH `matey` looks right because your desktop's terminal draws it. The server's own
monitor is the bare Linux text console (`TERM=linux`): a few hundred glyphs and 16
colours, so `matey` drops to ASCII there. `kmscon` is a replacement console that
renders real fonts in 256 colours without a desktop, and `scripts/matey-screen.service`
runs `matey` in it on tty1 at boot (install steps are in the file's header):

- It starts by itself at every boot (`matey-screen.service`, enabled), as the unprivileged
  user, with no login and no shell. `q` or Ctrl+C only restarts it (3 s later), so a
  keyboard on the box never reaches a prompt through tty1.
- `--term=xterm-256color` is load-bearing: kmscon's default `TERM` is `linux`, which is
  exactly what makes `matey` go ASCII.
- Size and orientation are flags on the unit (`--font-size`, `--rotate=normal|right|
  upside-down|left`). On a keyboard plugged into the box, Ctrl+Plus/Minus changes the
  size and Win+Plus/Minus rotates, until the next restart.
- The same rotation and font are also set for every *other* kmscon console in
  `/etc/kmscon/kmscon.conf` (`rotate=upside-down`, `font-name=DejaVu Sans Mono`,
  `font-size=14`), so the login on tty2 is the right way up on the upside-down monitor.
  Not in the repo; recreate it on a reinstall.
- tty1's normal logins are masked: `getty@tty1`, plus kmscon's own `kmsconvt@tty1` /
  `autovt@tty1`. Masking only getty works until the next reboot, when kmscon's login takes
  the display first and `matey` loops on `Cannot set drm master` behind a login prompt.

**Getting a shell on the box itself** (keyboard plugged into the PC):

| You want | Do |
|---|---|
| A login, `matey` keeps running | **Ctrl+Alt+F2** (F3–F6 work too). Log in as `dc`. **Ctrl+Alt+F1** goes back to `matey`. |
| `matey` off until the next reboot | from that login: `sudo systemctl stop matey-screen`. Start it again with `sudo systemctl start matey-screen`. |
| `matey` off for good, plain console back on tty1 | `sudo systemctl disable --now matey-screen && sudo systemctl unmask getty@tty1 kmsconvt@tty1 autovt@tty1 && sudo systemctl start getty@tty1` |
| The box boots but no console works (kmscon broken) | at the GRUB menu press `e`, add `systemd.mask=matey-screen.service` to the `linux` line, Ctrl+X. One boot only. If every VT is broken, also add `systemd.unit=multi-user.target` and log in over SSH. |
| No keyboard handy | `ssh dc@192.168.0.172`: none of this touches SSH. |
- The NVIDIA driver must have `nvidia_drm.modeset=Y` (the default on current drivers;
  `cat /sys/module/nvidia_drm/parameters/modeset`).

The monitor on the reference PC is a small USB-C portable display. The RTX 2070 Super
there (Gigabyte, 3x DP + HDMI) has no USB-C video port, and the Z170 board's USB-C
(ASMedia ASM1142) carries data only and too little power for the screen. So video goes
over HDMI and the screen is powered from a wall charger. One cable would need a
DisplayPort-*source*-to-USB-C cable, and most USB-C/DP cables only work the other way.

---

## Subtitles: English, plain text, never burned in

Goal: every movie and episode has English subtitles that every Jellyfin client can show
**without re-encoding the video**. Only plain text qualifies. SRT (and WebVTT) is drawn
by the player itself on every client. ASS/SSA is styled text that most TV apps can't
render, and PGS/VobSub are pictures. For either of those, Jellyfin burns the subtitles
into the picture, which means a full video transcode (`TranscodeReasons:
SubtitleCodecNotSupported`). That is what made an episode stutter on the living-room
projector, not the network.

Four pieces, each covering a different gap:

1. **Bazarr** (`bazarr.<domain>`, LAN only) downloads missing English SRTs. One language
   profile, "English" (id 1), is the default for new series and movies and is assigned to
   every existing one. Embedded ASS, PGS and VobSub are set to *not count* as having
   English (`ignore_ass_subs` / `ignore_pgs_subs` / `ignore_vobsub_subs`), so those items
   still get a text SRT. Providers: OpenSubtitles.com (a VIP account; set up in Bazarr's
   own UI, credentials live in its `config.yaml`) and TVSubtitles. New downloads are
   covered from here on with nothing else to run.
2. **`scripts/subs-to-srt.py`** handles items whose only English subtitles are an embedded
   ASS track. It extracts that track to `<video>.en.srt` (`.en.forced.srt` for signs-only)
   with jellyfin-ffmpeg in a throwaway container, strips ffmpeg's `<font>` styling, and
   never overwrites anything or touches the video.
3. **`scripts/subs-defaults.py`** handles MKVs whose default-flagged subtitle track is the
   wrong one (ASS, PGS, foreign, forced-only). It flags the first English plain-text
   track as default and clears the flag everywhere else with `mkvpropedit`, a few bytes in
   the header with no remux. It reads the real track list with `mkvmerge -J` first, and
   falls back to Jellyfin's own track list for the odd file whose track names mkvmerge
   can't print. An external SRT needs no flag: Jellyfin ranks it ahead of embedded tracks
   once none of those claims the default.
4. **Jellyfin user settings:** every user except the admin is on subtitle language
   `eng` + mode **Smart** (subtitles only when the audio isn't English). The admin's
   account stays on **Always**.

Both scripts run host side on the Linux PC (stdlib only, read `.env`) and take
`--dry-run` and `--limit N`:

```bash
sudo python3 scripts/subs-to-srt.py --dry-run
sudo python3 scripts/subs-defaults.py --dry-run
```

> **Run them when nobody is watching.** Neither script is heavy itself, but after each
> changed item it asks Jellyfin to refresh that item, and the refresh queues the Intro
> Skipper plugin's ffmpeg `blackframe` analysis (all CPU cores plus NAS reads). Hundreds
> of refreshes back to back made live playback lag twice. Schedule a library-wide pass
> overnight, for example a one-off
> `sudo systemd-run --unit=subs-overnight --on-calendar="<date> 05:00:00 UTC" -p RuntimeMaxSec=21600 --working-directory=/opt/acquisitions /bin/sh -c "python3 -u scripts/subs-to-srt.py; python3 -u scripts/subs-defaults.py"`,
> then check `journalctl -u subs-overnight`.

Left alone on purpose:
- **Non-English tracks *inside* video files.** Removing them means rewriting every file
  (terabytes). With the default flag cleared and every user on English, they're never
  picked automatically.
- **Image-only English subtitles** that Bazarr can't find a text version of. Those would
  need OCR.

Foreign *external* subtitle files were moved out of the library, not deleted, to
`${CONFIG_ROOT}/subs-removed/`.

---

## Updating a container in place (e.g. Pi-hole)

Config lives in mounted volumes, not the image, so updates are non-destructive:

```bash
docker pull <image>:latest
docker compose pull <service>
docker compose up -d <service>
```

Back up first if it's something with a lot of manual config (Pi-hole: admin UI >
Settings > Teleporter > download backup). If the container wasn't originally started via
this compose file, `docker inspect <container> --format='{{.Config.Labels}}'` will show
its actual compose project directory if one exists — run the update commands from there
instead.

**Note on `:latest` tags:** pulling `:latest` only resolves to whatever the maintainer
had tagged `latest` *the moment you pull* — Docker never re-checks it on its own.
Restarting or recreating a container reuses the already-pulled image; if it's been a
while, `docker compose pull <service>` first or you may be running something far older
than "latest" implies. `docker image inspect <image> --format '{{.Created}}'` shows when
the image was actually built, not when you downloaded it — a useful gap check.

**Seerr specifically** needed more than a routine image bump when it renamed from
Jellyseerr (`fallenbagel/jellyseerr` → `ghcr.io/seerr-team/seerr`): the container now
runs as non-root UID 1000, so its config folder needs `chown 1000:1000` first, and the
compose service needs `init: true` added. Config/database migrate automatically on
first start otherwise. Worth remembering in case a future rename/breaking-change pattern
shows up again — check the project's own migration guide before assuming a plain image
swap is enough.

---

## Troubleshooting

**Downloads stuck on "Downloading metadata" or "Stalled"**
Check the seedbox client directly (qBittorrent or Transmission, whichever the indexer
routed to — section 9) for a forwarded/open port; most seedbox providers forward ports
automatically and it's rarely misconfigured on this end, but it's the first thing to
rule out. Otherwise, this usually just means a genuinely thin swarm — see "Grabbed
torrents have almost no seeders/peers" below.

**Sonarr/Radarr: "Unable to connect to qBittorrent" or "...to Transmission"**
- Confirm the Caddy shim itself works first — from another container:
  `docker exec sonarr curl http://caddy:8090/qbittorrent/api/v2/app/version` (or `/rpc`
  for Transmission, expect a `409` + session-id, not a connection error). If this fails,
  the problem is Caddy/the seedbox, not Sonarr/Radarr's client config.
- Double check the Transmission client's **UrlBase is empty (`""`)**, not the field's
  documented default (`/transmission/`) — see section 9's setup steps, this is the most
  common cause of a Transmission-specific connection failure.
- Confirm you're using the seedbox's current password, not an old/rotated one.
- Repeated failed logins can trigger a client's own IP ban — restart the client on the
  seedbox to clear it if logins start failing after working previously.

**No indexers showing in Sonarr/Radarr**
Check, in order: (1) Prowlarr actually has indexers added, (2) the Prowlarr → Sonarr/
Radarr "app" connection shows green not red (bad API key or wrong internal address are
the usual culprits — use `http://sonarr:8989`, not `localhost`), (3) manually force
**System > Tasks > App Indexer Sync** in Prowlarr rather than waiting.

**Setting an indexer's Priority to 1 doesn't seem to make it get picked over others**
Priority isn't a "prefer this indexer" setting — it's the *last* tiebreaker in Sonarr's
decision engine, checked only after quality, Custom Format score, protocol preference,
and episode matching are already tied between two releases. In practice those rarely
tie, so priority rarely ends up being what decides anything. To actually prefer one
indexer's releases over another's, use a **Custom Format** with an Indexer condition
and a positive score — Custom Format Score is compared right after quality, so it
reliably outranks competing releases the way priority usually doesn't.

**Forgot Prowlarr's password**
```bash
docker compose stop prowlarr
```
Edit `<CONFIG_ROOT>/prowlarr/config.xml`, find
`<AuthenticationMethod>Forms</AuthenticationMethod>`, change to
`<AuthenticationMethod>None</AuthenticationMethod>` (make sure there's only one such line
in the file). Restart, log in with no password, set new credentials under Settings >
General > Security, then optionally switch `AuthenticationMethod` back to `Forms`
afterward.

**FlareSolverr shows "Disabled"**
Not an error — it only activates when a **tag** links it to specific indexers. A proxy
with no matching indexer tag always shows Disabled, even if it tests successfully.

**Specific indexer keeps returning "blocked by CloudFlare Protection" or 403 even with
FlareSolverr correctly tagged**
Some indexers (1337x, kickasstorrents.to/.ws, and others) have open, unresolved
compatibility bugs with how Prowlarr replays FlareSolverr's solved requests — not a
config problem on your end. Swap to a different indexer.

**A seedbox client's WebUI suddenly returns an empty page or 502**
That's the seedbox's own reverse proxy or the client process itself, not anything in
this stack — check the seedbox provider's own status/panel, or restart the client from
its app catalog. The Caddy shim just forwards whatever the seedbox returns; it has
nothing to fix on this end.

**Seerr's root folder dropdown is empty**
Sonarr/Radarr need a root folder configured first (Settings > Media Management > Root
Folders) — Seerr's dropdown just mirrors whatever exists there.

**New requests fail immediately, Sonarr/Radarr logs show `Root folder '/tv' does not
exist` or `Root folder '/movies' does not exist`**
Seerr keeps its **own separate copy** of which root folder to send new requests to
(Settings > Services > Sonarr/Radarr > root folder) — it does not read this live from
Sonarr/Radarr each time. If you ever change Sonarr/Radarr's root folder path (e.g. the
`MEDIA_ROOT` migration in section 9), Seerr's copy goes stale silently: existing
requests and already-imported media are unaffected, but **every new request fails**
with this exact validation error, since Seerr is still telling Sonarr/Radarr to use a
path that no longer exists. Fix via Seerr's Settings UI, or directly:
```bash
curl -X PUT "http://localhost:5055/api/v1/settings/sonarr/0" -H "X-Api-Key: <SEERR_API_KEY>" \
  -H "Content-Type: application/json" -d '{...full object from GET, "activeDirectory": "/media/tv"...}'
```
(Radarr identical, `/settings/radarr/0`, `/media/movies`.) Any requests that already
failed this way stay failed — retry them individually via
`POST /api/v1/request/<id>/retry` once the setting's fixed, they don't self-heal.

**Grabbed torrents have almost no seeders/peers**
Check, in order: (1) On Transmission specifically, confirm `dht-enabled`/`pex-enabled`/
`lpd-enabled` are actually on (section 9) — public releases often ship with few/weak
tracker URLs and lean on these for peer discovery; if they got toggled off somehow,
public-tracker grabs lose most of their discovery path. (2) the client's own tracker
view (qBittorrent: right-click a torrent > Trackers tab; Transmission: torrent details
> Trackers) — `status: Working` with real leecher counts but 0 seeds usually just means
the swarm for that specific release is genuinely thin, not a config problem; try a
different release/group. (3) Sonarr/Radarr's per-indexer **Minimum Seeders** (see
section 3) — if it's still the default `1`, thin releases are getting grabbed instead of
rejected.

**A hostname works from other devices but not from the PC running the stack**
Known Docker Desktop / Windows networking quirk looping a machine back to its own LAN
IP unreliably. Use the hosts-file workaround in section 5 rather than chasing it further.

**A hostname stopped resolving on all devices, including phones**
Check, in order: (1) Pi-hole's Query Log — does the query even show up when you try to
load the page? If not, the device isn't asking Pi-hole at all — check the router's DNS
setting hasn't reverted to Automatic, and check the device itself doesn't have a manual
DNS override (iOS: WiFi network's DNS field; Android: Private DNS setting; browsers:
Chrome/Edge/Firefox's built-in "Secure DNS" / DNS-over-HTTPS setting, which bypasses
whatever the OS/router provides entirely). (2) If it does show up in the Query Log, check
the record itself in Local DNS > DNS Records for a typo or missing entry.

**A `*arr` app's page looks unfamiliar / seems to "redirect" somewhere unexpected**
Often just that app's own login page, which can look surprising the first time. Confirm
with a direct request bypassing browser cache:
```powershell
Invoke-WebRequest -Uri http://sonarr.<domain> -MaximumRedirection 0
```
Check the `Location` header in the error response — if it points to that same app's own
`/login`, it's working correctly. If it points somewhere else entirely, that's an actual
Caddy routing problem worth digging into.