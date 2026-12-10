# g5-pds: pds.gamesgamesgamesgames.games on vlPDS

HAP-748 (under HAP-727). `g5-pds` runs vlPDS for pds.gamesgamesgamesgames.games,
the PDS of the catalogue account `did:web:gamesgamesgamesgames.games`, and hosts
the game groups at `<game rkey>.groups.kart.sh`. It takes over the hostname
from the reference PDS on `pds` at the cutover
([g5-pds-cutover.md](g5-pds-cutover.md)). The account keeps its DID, handle and
signing key, so its DID document doesn't change.

## Shape

| | |
|---|---|
| Server | Cartridge's Hetzner project; a CX33 (4 vCPU, 8 GB) is enough, since all state is in R2 and the disk is only a cache |
| Playbook | `playbooks/g5-pds.yml`, templates in `templates/g5-pds/`, deployed by **Deploy g5-pds** |
| Image | HappyProto's vlPDS build, `ghcr.io/happyproto/vlpds`, pinned by digest in the playbook. It's public, so no registry login. A new digest is a PR here |
| Caddy | `ghcr.io/gamesgamesgamesgamesgames/caddy-cloudflare`, the kart-pds image |
| Certificates | both by DNS-01: `pds.gamesgamesgamesgames.games` in its own zone, `*.groups.kart.sh` in the kart.sh zone. The hostname's is issued before DNS points here |
| Storage | R2 bucket `g5-pds`, prefix `g5`, in the account that holds `pds-blobs`, so the cutover's blob copy is server-side |
| Admin | vlPDS's admin listener on loopback only (2585), for the cutover scripts and `docker exec g5-pds vlpds admin` |
| Limits | imports up to 4,096 MiB; no blob quota (the catalogue has 254 GB) |
| Blob GC grace | 30 days until the cutover is verified, then the 6-hour default. The blobs are copied in days before the repo that references them, and vlPDS deletes unreferenced blobs older than the grace |
| Mail | none: nobody signs up. Invites are required |
| Relay | none until the cutover |
| Alerts | a 5-minute timer posts to Discord when `/xrpc/_health` fails or a disk passes 85% |
| Backups | none: Hubble holds the catalogue's data |

Until the cutover, `g5_pds_self_resolve` maps the hostname to 127.0.0.1 on this
host, so the deploy's checks and the cutover scripts reach this node while
everyone else still reaches `pds`.

## Secrets

GitHub secrets, passed to the playbook by the deploy workflow:

| Secret | What |
|---|---|
| `G5_PDS_SSH_KEY`, `G5_PDS_SERVER_IP` | the deploy key and the server's IPv4 |
| `G5_PDS_JWT_SECRET`, `G5_PDS_ADMIN_TOKEN`, `G5_PDS_INTERNAL_TOKEN` | `openssl rand -hex 32` each, all different |
| `G5_PDS_KEK` | `openssl rand -hex 32`. Wraps every account's signing key, including the catalogue's: keep two offline copies |
| `G5_PDS_PLC_ROTATION_KEY` | `vlpds --generate-did-key`, then wrapped under the KEK (`vlpds --wrap-plc-rotation-key` with `VLPDS_KEK_FILE` set); the `vw1.` string. Signs the groups' PLC operations. Keep the raw hex offline |
| `G5_PDS_S3_ACCESS_KEY`, `G5_PDS_S3_SECRET_KEY` | an R2 token with Object Read & Write on `g5-pds` only |
| `G5_PDS_CLOUDFLARE_API_TOKEN` | Zone:DNS:Edit on kart.sh and gamesgamesgamesgames.games |
| `G5_PDS_DISCORD_ALERT_WEBHOOK_URL` | optional; the alert timer is off without it |

**The operator recovery key** for the groups is new, not HappyProto's. Make it
offline with `vlpds --generate-did-key`; the private hex goes in two offline
copies, never in a secret or on a host. Its `did:key` goes in
`g5_pds_plc_recovery_did_key` in the playbook. It outranks the server key in
every group's DID, so within 72 hours it can undo anything a leaked server key
signs.

The cutover's blob copy uses a separate token with Read & Write on `pds-blobs`
and `g5-pds`, held only in the operator's shell and revoked afterwards.

## Setting it up (Trezy)

1. **R2:** the bucket `g5-pds`, a lifecycle rule aborting incomplete multipart
   uploads after 1 day, and the token above.
2. **The server:** a CX33 in Cartridge's Hetzner project, Ubuntu 24.04, with
   the deploy key. Set `G5_PDS_SSH_KEY` and `G5_PDS_SERVER_IP`.
3. **DNS** (grey cloud): `*.groups.kart.sh` A → the server's IPv4. It takes
   only the names under `groups.kart.sh`; `*.kart.sh` still goes to kart-pds.
   Leave `pds.gamesgamesgamesgames.games` alone until the cutover.
4. **Keys and secrets** as above, and a PR setting
   `g5_pds_plc_recovery_did_key` and `g5_pds_image` (the digest of the vlPDS
   build with `importSigningKey`).
5. **The repository variable** `G5_PDS_ENABLED=true`, then run **Deploy
   g5-pds**. It starts vlPDS on the empty bucket, gets both certificates,
   checks `describeServer` through Caddy, and checks that vlPDS listens on
   loopback only.

## After the cutover

PRs to the playbook:

- `g5_pds_crawlers: [bsky.network]`;
- `g5_pds_self_resolve: false`;
- `g5_pds_blob_gc_grace_secs: ""` (back to 6 hours).

Then turn on the groups' handle domain. vlPDS serves `groups.kart.sh` from the
first start; bulk group creation waits for the relay limit raise (HAP-727).
