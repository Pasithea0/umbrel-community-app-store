# Pasithea Umbrel Community App Store

A [Umbrel](https://umbrel.com) Community App Store.

## Add this store to umbrelOS

1. Open your Umbrel dashboard.
2. Go to **App Store**, then open the **⋯** menu and choose **Community App Stores**.
3. Paste this URL and confirm:

   ```
   https://github.com/Pasithea0/umbrel-community-app-store
   ```

The store then appears as **Pasithea App Store** in the sidebar.

## Apps

### Silo

Self-hosted media streaming server. Silo runs with its own bundled PostgreSQL
(with pgvector) and Redis, so there is nothing else to install.

- Upstream: <https://siloserver.org> · <https://github.com/Silo-Server/silo-server>
- Install guide: <https://siloserver.org/docs/install>

Five things differ from the upstream Docker Compose instructions, all because
this is a managed Umbrel package rather than a hand-run stack:

- **Media paths.** Umbrel mounts your media at `/media` and `/downloads` inside
  Silo, not `/mnt/media`. Use those paths when you add a library. Pick a folder
  with the **Media Library** app setting, or drop files in Umbrel's Downloads
  folder.
- **Compatibility ports.** Silo's Jellyfin/Emby listener and its Audiobookshelf
  listener are published on **18096** and **13379** instead of upstream's 8096
  and 13378, because the official Jellyfin and Audiobookshelf Umbrel apps
  already own those ports. Point Jellyfin/Emby clients at 18096 and
  Audiobookshelf clients at 13379.
- **A direct API port.** The app's own port, **8104**, is Umbrel's proxy, and
  Silo's native apps will not take a local-network address from it: Silo
  authenticates a LAN address by the TLS key on it, and that key
  (`lantls`, derived from `SECRET_KEY`) is only presented by Silo's own
  listener. Port **18104** publishes that listener directly, so the Local
  network address can be `http://<umbrel-ip>:18104`.
- **Database hostnames.** Upstream calls its database and cache `postgres` and
  `redis`; here they are `silo-postgres` and `silo-redis`. See
  [Service names](#service-names-are-app-specific) for why.
- **Silo Direct's UDP port.** 0.24 turns Silo Direct (in testing) on by
  default. The engine advertises the UDP port it binds, so the host and
  container ports have to match: this package uses `18094` in its own range
  rather than upstream's 8094. Docker's NAT hides the container from STUN and
  port mapping, so the endpoint has to be told to Silo — see
  [Silo Direct](#silo-direct) below.

The package declares the `GPU` permission, so Silo finds the GPU Umbrel exposes
and offers hardware transcoding in its settings. Turn it on there; with no
usable GPU, conversion stays on the CPU.

Secrets (`SECRET_KEY`, the PostgreSQL password) are derived from Umbrel's device
seed by `pasithea-silo/exports.sh`, so they are stable across restarts and
updates and never stored in this repository.

### Silo Direct

0.24 ships Silo Direct (in testing): an extra UDP route for playback that runs
beside the HTTPS stream and falls back to it whenever a direct connection cannot
be made. The package publishes its port as `18094:18094/udp` and sets
`SILO_NET_DIRECT_UDP_PORT=18094`, because the engine announces the port it
binds — host and container have to be the same number.

Docker's NAT hides the container from the two ways Silo normally learns its own
outside address (STUN and router port mapping), so give it the address by hand:
**Admin → Settings → Direct connections**, announced endpoints
`<your-umbrel-ip>:18094`. Private addresses are allowed there, which is what
makes a home server able to announce one. Until it is set, clients keep
streaming over HTTPS as they do now.

### Service names are app-specific

umbrelOS attaches every installed app to one shared `umbrel_main_network`, and
Docker's DNS answers a service name with every container that carries it. Two
apps that both name a service `postgres` therefore publish one `postgres` name
between them, and a lookup lands on whichever one Docker picks — with the other
app's password, which fails as `password authentication failed` (or as
`Role "x" does not exist` in the server's log). This is not Vio-specific: with
Silo, Vio and Domain Locker installed, a bare `postgres` resolved to three
different containers.

So both packages name their services after the app — `silo-postgres`,
`silo-redis`, `vio-postgres`, `vio-redis` — and point their connection strings
at those names. Rename a service only together with the URLs that mention it.

### TorBox Client

Speaks the qBittorrent API so Sonarr and Radarr can use a TorBox account as their
download client. TorBox does the transfer, seeding and bandwidth in the cloud;
this box only stores the files you keep. The API key is read from a file the user
writes (`~/umbrel/app-data/pasithea-torbox/data/torbox-api-key`), never from this
repository.

- Upstream: <https://github.com/devblaze/torbox-client>

### TorBox WebDAV

Mounts the account's TorBox WebDAV endpoint as `~/TorBox` on the host, so a
media app can read cloud-only torrents as a folder with nothing downloaded up
front. rclone mounts it read-only inside the app and publishes the mount back to
the host with `rshared` propagation; a media app reaches it either by picking the
folder or with a custom mount from `/Home/TorBox`, then adds a library at the
container path. Credentials are the account email and password set in the app's
Umbrel settings (or in
`~/umbrel/app-data/pasithea-torbox-webdav/data/torbox-webdav-credentials`), never
in this repository. The app page is a read-only file browser over the same mount.

Three things are load-bearing: `devices: /dev/fuse` with `cap_add: SYS_ADMIN`
and `apparmor=unconfined` for FUSE in a container; `allow_other` plus `--uid
1000` so the uid-1000 media apps can read the mount; and full VFS caching with a
capped cache, because TorBox answers range requests but rclone will not treat the
backend as streamable. The rclone invocation is one line on purpose: umbrelOS
re-emits `docker-compose.yml` through a YAML dumper, which breaks shell
backslash continuations.

### Maintainerr

Removes watched media on a schedule so the library does not fill the disk. Rules
match on watch state, age, size and language; matches collect into a collection
with a countdown, then deletions are handed to Sonarr and Radarr so those apps
stay consistent about what they hold.

- Upstream: <https://maintainerr.info> · <https://github.com/maintainerr/maintainerr>

No `STORAGE_DOWNLOADS` mount: Maintainerr deletes through the *arr APIs rather
than the filesystem. Pair it with Silo's Jellyfin-compatible listener on **18096**
for watch state, and with `sonarr_server_1:8989` / `radarr_server_1:7878`.

### Tdarr

Re-encodes oversized video files to HEVC/H.265 in the background. A flow decides
per file whether it is worth transcoding — larger than N GB, not already HEVC,
bitrate above X — so a library of sane 2 GB encodes is left alone instead of
being churned for nothing. This is the piece that shrinks files Radarr cannot:
there is no alternative release to grab for a 30 GB remux of something nobody
re-encoded.

- Upstream: <https://tdarr.io> · <https://github.com/HaveAGitGat/Tdarr>
- Web UI on port **8265**

Three things differ from upstream's compose instructions:

- **Media is writable.** Upstream's example compose mounts media read-write and
  replaces files in place; this package mounts Umbrel's Downloads folder at
  `/downloads` read-write for the same reason, because a re-encode that cannot
  overwrite its source is not a re-encode. It is the same folder Radarr and Sonarr
  write to, so a replaced file keeps its path and stays known to them instead of
  looking like a deletion.
  `/media` is available too, if you pick a second folder in the app settings.
- **Scratch space is in the app's own data folder**, not on the media disk. A
  half-written encode never appears in a library scan, and the media disk only
  ever holds finished files. The finished file is copied over the original
  afterwards, so there is one extra copy of it in flight.
- **Images come from Docker Hub**, not GHCR: `ghcr.io/haveagitgat/tdarr` stopped
  at 2.50 and upstream publishes the 3.x line only to Docker Hub.

The `GPU` permission is what lets the bundled worker node offer VAAPI hardware
encoding. Where the iGPU is usable, 1080p HEVC finishes in minutes; without it,
software x265 still works but pins every core for hours, so start with one file
and conservative settings before pointing a flow at the library.

### Vio

Vio is a self-hosted media streaming server for films, series, audiobooks,
ebooks, podcasts and manga, and a fork of Silo. Setup is the same as Silo's
above: pick media with the **Media Library** setting or drop files in
Downloads, open Vio, create the admin account, then add a library pointing at
`/media` or `/downloads`.

- Upstream: <https://github.com/kipsilabs/Vio>
- Port **8106**; Jellyfin/Emby clients on **18097**, Audiobookshelf clients on
  **13380**
- Vio publishes no releases, so the manifest version is the commit it was built
  from, exactly as with Silo.

It keeps its own PostgreSQL (with pgvector), Redis, database and data folder, so
it can be installed beside Silo and beside the official Silo app: the two share
no catalog, no account and no login, and updating one never touches the other's
data. Vio is pre-release software and says as much itself — APIs, configuration
and migrations may change between builds — so back up
`~/umbrel/app-data/pasithea-vio/data/postgres` before an update you care about.

Its compatibility ports are shifted one past Silo's (18096 and 13379) because
the official Jellyfin and Audiobookshelf apps already own 8096 and 13378, and its
database and cache are named `vio-postgres` and `vio-redis` for the reason in
[Service names](#service-names-are-app-specific).

`SECRET_KEY` and the PostgreSQL password are derived from Umbrel's device seed
by `pasithea-vio/exports.sh`, so neither is in this repository. Unlike Silo,
this package declares no `GPU` permission and does not configure hardware
transcoding.

### Fablarr

Sonarr and Radarr for audiobooks and ebooks: a wanted list, indexer searches,
hand-off to the download client, and an import into the library by hard link.

- Upstream: <https://github.com/Darhole/fablarr>
- Web UI on port **8107**

Four things differ from upstream's example compose file:

- **One folder, chosen in Umbrel.** Upstream mounts its media root at
  `/mnt/media`; here that path is the app's folder access, defaulting to
  Umbrel's Downloads folder. Point it at the same folder TorBox Client writes to
  (`/External/<drive>/media`), because a hard-link import needs both sides to be
  the same filesystem *and* the same mount. Fablarr needs write access to that
  folder, so it cannot be read-only.
- **Unlocked.** Upstream ships with `TRACKER_ACCESS: "off"`, where the app can
  look books up but not search indexers or download. The package sets it to `on`
  in `docker-compose.yml`, which the web page cannot change either way. Undo it
  in the compose file if the app should sit inert.
- **The login is umbrelOS's.** Fablarr would otherwise print a one-time setup
  code to the container log on every start until a password is set. umbrelOS
  generates `APP_PASSWORD` per app, Fablarr reads it from the environment, so
  there is no code to hunt for and the dashboard can show the password. Any
  username is accepted; the password is what matters.
- **No `PUID`/`PGID`.** The image is built `FROM scratch` with `USER 1000:1000`
  and has no init that would honour one. That uid is the one umbrelOS owns app
  data and media with, so the bind mounts line up as-is.

The expected wiring on this device is TorBox Client plus Jackett, both by
container name — Fablarr reaches them over Umbrel's app network, not through
app proxies: download client `http://pasithea-torbox_server_1:8080` (admin /
torboxclient, categories `audiobooks-downloads` and `ebook-downloads`), and one
direct Torznab entry per Jackett tracker at
`http://jackett_server_1:9117/api/v2.0/indexers/<tracker>/results/torznab` with
API path `/api`, the Jackett API key, category `3030` for audiobooks and `7020`
for ebooks. TorBox Client saves a category to `/downloads/<category>`, so the
matching download folder in Fablarr is `/mnt/media/audiobooks-downloads` and the
library, which must be a different folder, is `/mnt/media/audiobooks`.

One wrinkle that is easy to get wrong: "Media folder as the client sees it" must
be `/downloads`, not `/mnt/media`. Fablarr locates an imported file by taking the
path the client reports and swapping that client-side prefix for its own, so the
value has to be TorBox Client's view of the folder. Set to `/mnt/media`, every
download imports into Needs attention with a size mismatch.

## Updates are automatic

`pasithea-silo` is kept current by
[`.github/workflows/update-silo.yml`](.github/workflows/update-silo.yml), which
runs daily and on demand. It follows **main**, not releases: this is the store
for builds Lucian wants to run before they are released, and upstream still
builds an image for every commit on `main`. (Since v0.24.0 Silo also publishes
weekly releases and patch releases with version tags; the official app tracks
those instead.)

Each run:

1. Resolves the head commit of `Silo-Server/silo-server` main.
2. Checks that GHCR has actually published an image for that exact commit, and
   that it covers both `linux/amd64` and `linux/arm64`. If upstream CI has not
   finished building, the run does nothing and the next one picks it up.
3. Repins `pasithea-silo/docker-compose.yml` to that commit's tag and digest.
4. Refreshes the pinned digests of the bundled PostgreSQL and Redis images.
5. Lints the package with Umbrel's own linter, then commits.

Manifest `version` follows the pinned upstream commit, which is what makes
umbrelOS offer the update. When only a bundled dependency image moves and
upstream itself has not, the version gains a `-patch.N` suffix so the update is
still offered without claiming a new upstream revision.

To update a user's install, umbrelOS needs the app-store manifest to change; the
update then lands the next time they check for app updates. Nothing needs to be
done by hand.

### Maintainerr

`pasithea-maintainerr` is kept current by
[`.github/workflows/update-maintainerr.yml`](.github/workflows/update-maintainerr.yml),
also daily. Maintainerr does publish releases, so this one reads the newest
non-prerelease release from the GitHub API and maps its `v`-prefixed git tag to
the unprefixed tag GHCR publishes (`v3.32.0` becomes `3.32.0`), checks that the
image exists for both architectures, and repins tag and digest together. Manifest
`version` follows the release, so the update is offered the usual way. If the same
release is ever rebuilt, the version takes a `-patch.N` suffix so the update is
still visible.

### Tdarr

`pasithea-tdarr` is kept current by
[`.github/workflows/update-tdarr.yml`](.github/workflows/update-tdarr.yml), also
daily. Tdarr does publish releases, and its release tag and container tag are the
same string (`3.10.00` on both sides), so the repin is a straight lookup - except
that the image has to be resolved from Docker Hub rather than GHCR. Both
architectures are checked before anything is written, and manifest `version`
follows the release so umbrelOS offers the update in the usual way.

### Vio

`pasithea-vio` is kept current by
[`.github/workflows/update-vio.yml`](.github/workflows/update-vio.yml), also
daily and on demand. Vio is a fork that publishes no releases or tags either, so
this is Silo's repin applied to it: resolve the head of `kipsilabs/Vio` main,
wait until GHCR has `ghcr.io/kipsilabs/vio:<commit>` covering both
architectures, repin tag and digest, and refresh the bundled PostgreSQL and
Redis digests. Manifest `version` is the short commit and the release notes link
the commits since the last one. Vio's own CI has to finish a commit's image
before the package can move to it; until then the run does nothing and the next
one picks it up.

### Fablarr

`pasithea-fablarr` is kept current by
[`.github/workflows/update-fablarr.yml`](.github/workflows/update-fablarr.yml),
daily and on demand. Fablarr publishes releases, and its git tag (`v1.1.0`) and
GHCR tag (`1.1.0`) differ by the `v`, so the job reads the newest non-prerelease
release, strips the prefix, checks that the image covers both architectures, and
repins tag and digest together. Manifest `version` follows the release. A release
whose image upstream has not built yet is treated as nothing to do, not a
failure — Fablarr's CI publishes the image after the release is cut.

### Running it yourself

```sh
./scripts/update-silo.sh
```

Every app has its own repin script — `scripts/update-torbox.sh`,
`scripts/update-maintainerr.sh`, `scripts/update-tdarr.sh`,
`scripts/update-vio.sh` and `scripts/update-fablarr.sh` work the same way,
each on its own package. Each
needs `curl`, `jq`, and either [`crane`](https://github.com/google/go-containerregistry)
or `docker buildx`. It prints what it found and either repins the package or
reports that it is already current. It never commits — review `git diff` and
commit yourself. TorBox WebDAV pins an rclone release (`1.71.2`) by digest
rather than a `latest` tag, so it is bumped by hand when rclone cuts a release;
`crane digest rclone/rclone:<tag>` gives the new pin.

## Validating a change

This store vendors Umbrel's official app linter, so packages are checked with
the same rules the official App Store uses:

```sh
npm install
npm run lint:apps -- --all --check-images
```

`--check-images` reaches out to the registries to confirm every pinned digest is
publicly pullable and multi-architecture. CI runs the same command on every push
and pull request.

### Known lint warnings

`npm run lint:apps` reports eleven warnings, all intentional.

Three are `access.host_mount` warnings on `pasithea-silo` for `/proc/meminfo`,
`/proc/stat`, and `/proc/loadavg`. Three more are the same warning on
`pasithea-vio`, for the same reason: Vio is a Silo fork and mounts them so it
reports its own CPU, load, and memory rather than the physical machine's, which
matters when the Docker host is itself an LXC container. They are read-only
single-file mounts, and on bare metal or a VM they are the same files the app
would read anyway.

The seventh is an `image.latest` warning on `pasithea-torbox`: upstream publishes
no release tags at all, only `latest`, so a digest-pinned `latest` is the only
way to pin that build. `pasithea-silo`, `pasithea-vio` and `pasithea-fablarr`
never trigger it because their images are tagged with the commit or version they
were built from, and `pasithea-maintainerr` publishes real release tags and is
pinned by version.

Three are on `pasithea-torbox-webdav`, and they are the price of FUSE: the
`devices: /dev/fuse` mount, `cap_add: SYS_ADMIN`, and the `apparmor=unconfined`
security option are what let rclone mount a remote filesystem inside a container
at all. The eleventh is an `image.digest` warning on the same package's
`python:3.12-alpine` sidecar, whose tag upstream has since rebuilt; the pinned
digest is kept deliberately, because the package pins by digest rather than
following a moving tag.

## Layout

```
umbrel-app-store.yml          store id and display name
pasithea-silo/                the Silo app package
  umbrel-app.yml              app manifest
  docker-compose.yml          service definitions
  exports.sh                  derived secrets
  data/                       committed bind-mount sources
pasithea-torbox/              the TorBox Client app package
  umbrel-app.yml
  docker-compose.yml
  exports.sh                  reads the API key from a user-written file
  data/                       committed bind-mount sources
pasithea-maintainerr/         the Maintainerr app package
  umbrel-app.yml
  docker-compose.yml
  data/                       committed bind-mount sources
pasithea-tdarr/               the Tdarr app package
  umbrel-app.yml
  docker-compose.yml
  data/                       committed bind-mount sources
pasithea-vio/                 the Vio app package
  umbrel-app.yml
  docker-compose.yml
  exports.sh                  derived secrets
  data/                       committed bind-mount sources
pasithea-fablarr/             the Fablarr app package
  umbrel-app.yml
  docker-compose.yml
  data/                       committed bind-mount sources
scripts/update-silo.sh        the repin logic the workflow calls
scripts/update-torbox.sh      the repin logic the workflow calls
scripts/update-maintainerr.sh  the repin logic the workflow calls
scripts/update-tdarr.sh       the repin logic the workflow calls
scripts/update-vio.sh        the repin logic the workflow calls
scripts/update-fablarr.sh     the repin logic the workflow calls
.tools/lint-apps.mjs          vendored Umbrel linter
```
