# Cutover: pds.gamesgamesgamesgames.games to vlPDS

HAP-748 (under HAP-727). This runbook moves the g5 catalogue account
(`did:web:gamesgamesgamesgames.games`) from the reference PDS on the `pds` box
to vlPDS on `g5-pds` ([g5-pds.md](g5-pds.md)). It keeps the
account's DID, handle and signing key. The scripts are in
`scripts/g5-pds/convert.py`.

The data moves in place, not through a protocol migration:

- The blobs are copied server-side inside R2, from `pds-blobs` to `g5-pds`.
- The repo is the old PDS's own CAR export, imported into vlPDS.
- The DID document doesn't change: same hostname, same key.

**Who runs what.** The agent runs only the read and new steps, each one live
after Trezy's go and MARVIN's. The prod changes are Trezy's: the
freeze, the DNS, and the old box's Caddy and PDS. No step is ever armed on a
timer.

| Mark | Meaning |
|---|---|
| (read) | reads only |
| (new) | writes only to g5-pds or the `g5-pds` bucket, which aren't public yet |
| (prod) | changes what users or the relay see |

## What doesn't carry over

- **Sessions and OAuth grants.** Every client signs in again, including Tangled,
  atcr.io and Bluesky clients. **Both g5 AppView linked repos must be re-linked.**
- **The password.** The old hash is scrypt and vlPDS takes Argon2 only. Trezy
  sets the password again at step B2; the same one is fine.
- **The 3 app passwords.** Recreate them after the flip and update their
  secrets:
  - "Github Lexicon Publishing": `GAMESGAMESGAMESGAMES_GAMES_APP_PASSWORD` in
    gamesgamesgamesgamesgames/lexicon;
  - "Github-to-ATCR": the ATCR push workflow's secret;
  - "HappyView Migrations": HappyView's migration tooling.
- **The head commit.** vlPDS signs a new commit over the same data at the
  import, so the head CID and rev change but the data root doesn't. `verify`
  compares the data root.
- **The firehose seq.** It jumps from about 1.74M to vlPDS's
  `unix_micros × 256`. The relay's old cursor reads as outdated, so it gets
  `#info OutdatedCursor` and the retained events. It needs no reset.

## A. Days before

1. **g5-pds is up** (g5-pds.md, "Setting it up"), with:
   - crawlers empty;
   - `g5_pds_blob_gc_grace_secs` at 30 days;
   - Deploy g5-pds green;
   - `https://pds.gamesgamesgamesgames.games/xrpc/_health` answering from g5-pds
     itself (`curl` on g5-pds resolves the hostname to itself).
2. **The dry run passed** (below, "Dry run").
3. **The migration token.** Trezy makes an R2 token with Object Read & Write
   on `pds-blobs` and `g5-pds`. It goes to the operator's shell only, as
   `R2_ENDPOINT`, `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY`; never into a
   file in git, a vault or the node. Revoke it at step D3.
4. **The blob list** (read), on the `pds` box:

   ```
   S=/pds/actors/29/did:web:gamesgamesgamesgames.games
   sudo python3 convert.py blob-list --store $S/store.sqlite > blobs.tsv
   ```

   Record the time you started it as **T0** (UTC). The delta at the freeze
   copies blobs created since T0.

   `convert.py` is stdlib-only; copy it to the `pds` box and g5-pds with `scp`.
   The account's handle and email, and its preferences, come from the same box
   (read):

   ```
   sudo python3 convert.py account --accounts /pds/account.sqlite \
     --did did:web:gamesgamesgamesgames.games > account.json
   sudo python3 convert.py prefs --store $S/store.sqlite > prefs.json
   ```

   Both go to g5-pds for step B4. Take `prefs.json` again at B3 if anyone changed
   a preference since.
5. **The pre-copy** (new), from wherever the token is:

   ```
   python3 convert.py copy-blobs --list blobs.tsv --did did:web:gamesgamesgamesgames.games \
     --src-bucket pds-blobs --dst-bucket g5-pds --dst-prefix g5 \
     --state copy.json --missing missing.tsv --jobs 384
   ```

   It's resumable: rerun the same command after any stop. It refuses
   `pds-blobs` as the destination. Then sample the copies:

   ```
   python3 convert.py check-blobs --list blobs.tsv --did did:web:gamesgamesgamesgames.games \
     --dst-bucket g5-pds --dst-prefix g5 --sample 1000
   ```

   **Go:** every sampled copy matches size and Content-Type. `missing.tsv` holds
   only blobs that are already missing at the source (the old PDS 404s them
   too).
6. **The rehearsal** (new). Steps B2–B4 below, without the freeze and without
   `--activate`. The account then exists on g5-pds, deactivated, with a full
   repo, and the window only re-imports. Check:
   - `verify` says the data root matches;
   - a sample of `getBlob` from g5-pds (`curl` on g5-pds to
     `127.0.0.1:2583/xrpc/com.atproto.sync.getBlob?did=…&cid=…`) answers 200
     with the right Content-Type;
   - `docker exec g5-pds vlpds admin check-repo did:web:gamesgamesgamesgames.games`
     is clean.
7. **DNS TTL:** Trezy sets `pds.gamesgamesgamesgames.games`'s A record TTL to 60,
   at least 5 minutes before the window (it's 300 now).
8. **The writers** to freeze, listed with their owners:
   - Cartridge's writers;
   - HappyView jobs writing as g5;
   - the lexicon CI;
   - ATCR pushes;
   - Pentaract scripts.

   Check the old PDS's `authorized_client` and `refresh_token` tables (client
   names only) for any writer missing from the list.

## B. The window

About 1 hour. The CAR export takes about 5 minutes; the rehearsal (A6) gives
the import time on g5-pds.

**Go/no-go before B1** (Trezy and MARVIN, live):

- g5-pds healthy, rehearsal passed, pre-copy done;
- no deploy running on cartridge-infra;
- no other maintenance open;
- the Mac kept awake (`caffeinate`).

1. **Freeze** (prod, Trezy). Stop the writers in A8. Then on the `pds` box,
   watch the rev:

   ```
   curl -s 'http://127.0.0.1:3000/xrpc/com.atproto.sync.getLatestCommit?did=did:web:gamesgamesgamesgames.games'
   ```

   **Go:** the rev is unchanged for 5 minutes.
2. **Delta blobs** (new), with the T0 recorded at A4:

   ```
   sudo python3 convert.py blob-list --store $S/store.sqlite --since T0 > delta.tsv
   python3 convert.py copy-blobs --list delta.tsv --did did:web:gamesgamesgamesgames.games \
     --src-bucket pds-blobs --dst-bucket g5-pds --dst-prefix g5 \
     --state copy-delta.json --missing missing-delta.tsv
   ```

3. **Export the CAR** (read), on the `pds` box, straight to g5-pds, so it's never
   stored on the Mac:

   ```
   ssh pds "curl -sf 'http://127.0.0.1:3000/xrpc/com.atproto.sync.getRepo?did=did:web:gamesgamesgamesgames.games'" \
     | ssh g5-pds 'cat > /opt/g5-pds/cutover/g5.car'
   ssh g5-pds python3 convert.py car-root /opt/g5-pds/cutover/g5.car
   ```

   **Go:** the CAR's rev equals the frozen rev from B1.
4. **Import** (new), on g5-pds. The admin password file holds the admin token.
   The key goes from the `pds` box to a 0600 file under `/run` on g5-pds, and is
   removed right after (`shred -u`):

   ```
   python3 convert.py import --node http://127.0.0.1:2583 --admin http://127.0.0.1:2585 \
     --admin-password-file admin-token --did did:web:gamesgamesgamesgames.games \
     --service-did did:web:pds.gamesgamesgamesgames.games --account account.json \
     --password-file password --key /run/g5-key --car /opt/g5-pds/cutover/g5.car \
     --prefs prefs.json --state import.json
   ```

   After the rehearsal, the state file skips account creation and the key. It
   re-imports the repo and preferences, because the CAR root changed.
5. **Verify** (read), on g5-pds:

   ```
   python3 convert.py verify --node http://127.0.0.1:2583 \
     --did did:web:gamesgamesgamesgames.games --car /opt/g5-pds/cutover/g5.car
   ```

   **Go:**
   - the data root matches;
   - `listRecords` counts per collection match the old PDS's;
   - a 1,000-CID `check-blobs` sample of the delta is clean;
   - `getBlob` for 20 CIDs answers through g5-pds's Caddy (`curl --resolve
     pds.gamesgamesgamesgames.games:443:127.0.0.1`);
   - `describeServer` answers;
   - `com.atproto.identity.resolveHandle?handle=gamesgamesgamesgames.games`
     returns the DID.

   **No-go:** anything else. Stop here; nothing public has changed. Thaw the
   writers against the old PDS.
6. **Activate** (new): the step B4 command again, with `--activate`. vlPDS
   checks that the DID document names `https://pds.gamesgamesgamesgames.games`
   and the account's key.
7. **Flip DNS** (prod, Trezy): the A record of `pds.gamesgamesgamesgames.games`
   to g5-pds's IPv4.
8. **Forward the old box** (prod, Trezy). On the `pds` box, in
   `/pds/caddy/etc/caddy/Caddyfile`, change the PDS site's
   `reverse_proxy http://localhost:3000` to:

   ```
   reverse_proxy https://<g5-pds IPv4> {
       header_up Host pds.gamesgamesgamesgames.games
       transport http {
           tls_server_name pds.gamesgamesgamesgames.games
       }
   }
   ```

   Then `docker restart caddy`. Clients with the old address cached now reach
   vlPDS, and the restart drops the relay's open connection.
   `grafana.gamesgamesgamesgames.games` on the same Caddy is unaffected. Its
   `on_demand_tls ask` still points at the old PDS, which is fine until step
   B9 stops it: certificates already issued keep working.

   **Don't run Deploy pds from here on:** it would render the old Caddyfile
   back and send everyone to the stopped PDS.
9. **Stop the old PDS** (prod, Trezy): `docker stop pds` on the `pds` box. Its
   data and key are untouched. Don't remove the container or `/pds`.
10. **Tell the relay** (new): on g5-pds,
    `docker exec g5-pds vlpds admin request-crawl bsky.network`. Then open a PR
    setting `g5_pds_crawlers: [bsky.network]` and `g5_pds_self_resolve: false`
    in `playbooks/g5-pds.yml`.
11. **Re-link and thaw** (prod, Trezy):
    - re-link both g5 AppView linked repos;
    - recreate the 3 app passwords and update their secrets;
    - thaw the writers one at a time, checking each one's first write lands.

## C. Watch (24 hours)

- `com.atproto.sync.getRepoStatus` for the DID at `bsky.network`: active, and
  the rev advancing with the thawed writers.
- The AppViews ingest the thawed writers' records.
- g5-pds's Caddy logs: no run of 404s on `getBlob`. A 404 for a CID in
  `missing.tsv` is expected.
- g5-pds's Discord alert stays quiet.

## D. After

1. Once the cutover is verified, a PR setting `g5_pds_blob_gc_grace_secs: ""`
   (back to 6 hours).
2. Point any external uptime check for pds.gamesgamesgamesgames.games at
   `/xrpc/_health`.
3. Trezy revokes the migration token.
4. After 14 days without rollback:
   - delete the old `blocks/` objects in `pds-blobs`;
   - retire the `pds` box (grafana.gamesgamesgamesgames.games moves first or
     goes with it);
   - remove `playbooks/pds.yml`, `templates/pds/`, `files/pds/` and
     `.github/workflows/deploy-pds.yml`.

## Rollback

**Before B7** (the DNS flip): nothing public changed. Thaw the writers against
the old PDS. Leave g5-pds's account deactivated.

**After B7, before B11's thaw:**

1. DNS back to the old IPv4.
2. Revert the old Caddyfile and `docker restart caddy`.
3. `docker start pds`.
4. On g5-pds, deactivate the account (`com.atproto.server.deactivateAccount`
   with its session on `127.0.0.1:2583`), so a relay that reached g5-pds stops
   taking events from it.
5. Thaw.

The old PDS's data, key and sessions are untouched, so nothing is lost. The
app passwords and AppView links weren't changed yet.

**After the thaw:** the same steps, but writes made on vlPDS since the thaw are
lost unless carried back. Export them with `getRepo` from g5-pds and
`importRepo` into the old PDS, or replay them from the writers' logs. This is
why the thaw comes last.

The old R2 objects are never modified, so blobs need no rollback.

## Dry run

On a throwaway vlPDS and bucket, never the real identity. It measures the copy
and the import before the window.

- **Blob copy:** `copy-blobs --sample 10000 --dst-did did:plc:dryrun…` from
  `pds-blobs` to a throwaway bucket, then `check-blobs`. Gives copies per
  second.
- **Import:** a CAR from the old PDS (step B3's `getRepo`, read-only) into a
  throwaway vlPDS with `import --fresh-did`: a new account and a throwaway
  key, so nothing signs as g5. Gives the import time, and `verify` checks the
  data root.
- Delete the throwaway bucket, node and CAR afterwards: they hold a copy of
  the account.

Results (2026-12-10):

| Step | Result |
|---|---|
| CAR export (`getRepo` on the old PDS's loopback, piped over ssh) | 1.45 GB in 282 s, about 5 MB/s |
| `importRepo` into a local vlPDS release build on local MinIO, `--max-import-mb 4096` | 19 s. The node peaked at about 4 GB RSS |
| `verify` | the data root matches the CAR's |
| `vlpds admin check-repo` | 1,147,138 records (the old PDS has 1,147,138), MST rebuilt and matching, no missing nodes or index rows |
| R2 `CopyObject`, `pds-blobs` to a throwaway bucket, 20K random blobs | 321/s at 128 in flight, 825/s at 384 (`--jobs 384`): about 46 minutes for all 2,269,867. None missing; a 1,000-blob check matched; a rerun skips everything in 1 s |

On g5-pds against R2 the import will be slower than on local MinIO. The
rehearsal (A6) measures it there, and the window's estimate uses that.
