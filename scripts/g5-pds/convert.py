#!/usr/bin/env python3
"""Converts pds.gamesgamesgamesgames.games from the reference PDS to vlPDS in
place (HAP-748, docs/g5-pds-cutover.md). Stdlib only.

On the old host, read-only:
  blob-list     the actor store's blobs as TSV (cid, mime type, size, created)
  prefs         the account's preferences as JSON
  account       the account's handle and email as JSON

Anywhere with the migration bucket key:
  copy-blobs    R2 CopyObject from the reference layout (blocks/{did}/{cid})
                to vlPDS's ({prefix}/blob/{did}/{cid}) with the Content-Type;
                resumable, and refuses to write to the source bucket
  check-blobs   HEADs a sample of the copies: size and Content-Type

On the new host, against the vlPDS node:
  car-root      the commit, rev and data root of an exported CAR
  import        account, signing key, repo, preferences and activation; a
                state file skips the steps already done
  verify        the node's head against the CAR's data root, and the account

Prints counts and timings, never keys, passwords or email addresses.
"""
import argparse
import base64
import concurrent.futures
import contextlib
import datetime as dt
import hashlib
import hmac
import http.client
import json
import os
import random
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
CAR_MIME = "application/vnd.ipld.car"


def fail(msg):
    print(f"FAIL: {msg}", file=sys.stderr)
    sys.exit(1)


@contextlib.contextmanager
def readonly_db(path):
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        yield db
    finally:
        db.close()


# --- old host, read-only ---

@dataclass(frozen=True)
class Blob:
    cid: str
    mime: str
    size: int
    created: str


def blob_rows(store, since=None):
    sql = "SELECT cid, mimeType, size, createdAt FROM blob WHERE tempKey IS NULL AND takedownRef IS NULL"
    args = ()
    if since:
        sql += " AND createdAt >= ?"
        args = (since,)
    with readonly_db(store) as db:
        for cid, mime, size, created in db.execute(sql + " ORDER BY cid", args):
            yield Blob(cid, mime, int(size), created)


def write_blob_list(blobs, out):
    n = 0
    for b in blobs:
        out.write(f"{b.cid}\t{b.mime}\t{b.size}\t{b.created}\n")
        n += 1
    return n


def read_blob_list(path):
    out = []
    with open(path) as f:
        for line in f:
            cid, mime, size, created = line.rstrip("\n").split("\t")
            out.append(Blob(cid, mime, int(size), created))
    return out


def prefs(store):
    with readonly_db(store) as db:
        return [json.loads(v) for (v,) in db.execute("SELECT valueJson FROM account_pref ORDER BY id")]


def account(accounts_db, did):
    with readonly_db(accounts_db) as db:
        row = db.execute(
            "SELECT actor.handle, account.email FROM actor JOIN account ON account.did = actor.did WHERE actor.did = ?",
            (did,),
        ).fetchone()
    if not row:
        fail(f"no account {did}")
    return {"handle": row[0], "email": row[1]}


# --- R2 (S3 SigV4) ---

@dataclass(frozen=True)
class S3:
    endpoint: str
    access_key: str
    secret_key: str
    region: str = "auto"

    @property
    def host(self):
        return urllib.parse.urlsplit(self.endpoint).netloc


def s3_quote(key):
    return urllib.parse.quote(key, safe="/-_.~")


def sigv4(method, host, path, headers, payload_hash, now, region, access_key, secret_key, service="s3"):
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = amz_date[:8]
    h = {k.lower(): str(v).strip() for k, v in headers.items()}
    h["host"] = host
    h["x-amz-date"] = amz_date
    h["x-amz-content-sha256"] = payload_hash
    names = sorted(h)
    canonical = "\n".join([
        method, path, "",
        "".join(f"{n}:{h[n]}\n" for n in names),
        ";".join(names),
        payload_hash,
    ])
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    k = f"AWS4{secret_key}".encode()
    for part in (day, region, service, "aws4_request"):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    h["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={';'.join(names)}, Signature={sig}"
    )
    return h


class Retry(Exception):
    pass


class S3Client:
    def __init__(self, s3):
        self.s3 = s3
        self.local = threading.local()

    def conn(self):
        c = getattr(self.local, "conn", None)
        if c is None:
            c = http.client.HTTPSConnection(self.s3.host, timeout=60)
            self.local.conn = c
        return c

    def request(self, method, bucket, key, headers):
        path = s3_quote(f"/{bucket}/{key}")
        signed = sigv4(method, self.s3.host, path, headers, EMPTY_SHA256, dt.datetime.now(dt.timezone.utc),
                       self.s3.region, self.s3.access_key, self.s3.secret_key)
        c = self.conn()
        try:
            c.request(method, path, headers=signed)
            r = c.getresponse()
            body = r.read()
        except (OSError, http.client.HTTPException) as e:
            c.close()
            self.local.conn = None
            raise Retry(str(e))
        return r.status, dict((k.lower(), v) for k, v in r.getheaders()), body

    def copy(self, src_bucket, src_key, dst_bucket, dst_key, mime):
        headers = {
            "x-amz-copy-source": s3_quote(f"/{src_bucket}/{src_key}"),
            "x-amz-metadata-directive": "REPLACE",
            "content-type": mime,
        }
        status, _, body = self.request("PUT", dst_bucket, dst_key, headers)
        if status == 200 and b"<Error>" not in body:
            return True
        if status == 404:
            return False
        if status == 429 or status >= 500 or b"<Error>" in body:
            raise Retry(f"{status} {body[:200]!r}")
        fail(f"CopyObject {status}: {body[:300]!r}")

    def head(self, bucket, key):
        status, headers, _ = self.request("HEAD", bucket, key, {})
        return status, headers


def with_retries(fn, attempts=6):
    for i in range(attempts):
        try:
            return fn()
        except Retry as e:
            if i == attempts - 1:
                fail(f"gave up after {attempts} attempts: {e}")
            time.sleep(min(30, 0.5 * 2 ** i) * (0.5 + random.random()))


def s3_from_env():
    try:
        return S3(os.environ["R2_ENDPOINT"], os.environ["R2_ACCESS_KEY_ID"], os.environ["R2_SECRET_ACCESS_KEY"])
    except KeyError as e:
        fail(f"{e.args[0]} is not set")


def src_key(did, cid):
    return f"blocks/{did}/{cid}"


def dst_key(prefix, did, cid):
    return f"{prefix}/blob/{did}/{cid}" if prefix else f"blob/{did}/{cid}"


@dataclass
class CopyState:
    path: Path
    done: int = 0
    missing: int = 0

    @classmethod
    def load(cls, path, list_digest):
        p = Path(path)
        if p.exists():
            s = json.loads(p.read_text())
            if s["list"] != list_digest:
                fail(f"{path} is for another blob list; remove it to start over")
            return cls(p, s["done"], s["missing"])
        return cls(p)

    def save(self, list_digest):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"list": list_digest, "done": self.done, "missing": self.missing}))
        tmp.replace(self.path)


def file_digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def copy_blobs(blobs, copy_one, state, save, jobs, chunk, missing_out, report=print):
    start, started = state.done, time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(jobs) as pool:
        while state.done < len(blobs):
            batch = blobs[state.done:state.done + chunk]
            found = list(pool.map(lambda b: with_retries(lambda: copy_one(b)), batch))
            for b, ok in zip(batch, found):
                if not ok:
                    state.missing += 1
                    missing_out.write(f"{b.cid}\n")
            missing_out.flush()
            state.done += len(batch)
            save()
            secs = time.monotonic() - started
            rate = (state.done - start) / secs if secs else 0
            report(f"copied {state.done}/{len(blobs)} ({state.missing} missing at the source), {rate:.0f}/s")
    return state


# --- CAR and DAG-CBOR ---

def read_varint(f):
    shift = n = 0
    while True:
        b = f.read(1)
        if not b:
            return None
        n |= (b[0] & 0x7F) << shift
        if b[0] < 0x80:
            return n
        shift += 7


def varint_at(buf, i):
    shift = n = 0
    while True:
        b = buf[i]
        i += 1
        n |= (b & 0x7F) << shift
        if b < 0x80:
            return n, i
        shift += 7


def cid_len(buf, i=0):
    start = i
    version, i = varint_at(buf, i)
    if version != 1:
        fail("only CIDv1 is supported")
    _, i = varint_at(buf, i)
    _, i = varint_at(buf, i)
    size, i = varint_at(buf, i)
    return i + size - start


def cid_str(raw):
    return "b" + base64.b32encode(raw).decode().lower().rstrip("=")


class Cbor:
    def __init__(self, buf):
        self.buf, self.i = buf, 0

    def arg(self, info):
        if info < 24:
            return info
        size = {24: 1, 25: 2, 26: 4, 27: 8}[info]
        v = int.from_bytes(self.buf[self.i:self.i + size], "big")
        self.i += size
        return v

    def value(self):
        head = self.buf[self.i]
        self.i += 1
        major, info = head >> 5, head & 0x1F
        if major == 7:
            return {20: False, 21: True, 22: None}[info]
        n = self.arg(info)
        if major == 0:
            return n
        if major == 1:
            return -1 - n
        if major in (2, 3):
            v = bytes(self.buf[self.i:self.i + n])
            self.i += n
            return v if major == 2 else v.decode()
        if major == 4:
            return [self.value() for _ in range(n)]
        if major == 5:
            return {self.value(): self.value() for _ in range(n)}
        if major == 6 and n == 42:
            return Cid(self.value()[1:])
        fail(f"unsupported CBOR major type {major}")


@dataclass(frozen=True)
class Cid:
    raw: bytes

    def __str__(self):
        return cid_str(self.raw)


@dataclass(frozen=True)
class Commit:
    cid: str
    did: str
    rev: str
    data: str


def decode_commit(cid, block):
    c = Cbor(block).value()
    return Commit(cid, c["did"], c["rev"], str(c["data"]))


def car_blocks(f):
    size = read_varint(f)
    header = Cbor(f.read(size)).value()
    yield "header", header
    while True:
        size = read_varint(f)
        if size is None:
            return
        block = f.read(size)
        n = cid_len(block)
        yield cid_str(block[:n]), block[n:]


def car_commit(path):
    with open(path, "rb") as f:
        blocks = car_blocks(f)
        _, header = next(blocks)
        root = str(header["roots"][0])
        for cid, data in blocks:
            if cid == root:
                return decode_commit(cid, data)
    fail(f"{path}: the root block {root} is missing")


def commit_of_block_car(raw, cid):
    import io
    for got, data in car_blocks(io.BytesIO(raw)):
        if got == cid:
            return decode_commit(cid, data)
    fail(f"getBlocks returned no block {cid}")


# --- ES256K service auth ---

P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
G = (0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
     0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)


def ec_add(a, b):
    if a is None:
        return b
    if b is None:
        return a
    if a[0] == b[0] and (a[1] + b[1]) % P == 0:
        return None
    if a == b:
        m = 3 * a[0] * a[0] * pow(2 * a[1], -1, P) % P
    else:
        m = (b[1] - a[1]) * pow(b[0] - a[0], -1, P) % P
    x = (m * m - a[0] - b[0]) % P
    return x, (m * (a[0] - x) - a[1]) % P


def ec_mul(k, pt=G):
    out = None
    while k:
        if k & 1:
            out = ec_add(out, pt)
        pt = ec_add(pt, pt)
        k >>= 1
    return out


def es256k_sign(secret, msg):
    d = int.from_bytes(secret, "big")
    if not 0 < d < N:
        fail("the key is not a secp256k1 private key")
    z = int.from_bytes(hashlib.sha256(msg).digest(), "big")
    while True:
        k = secrets.randbelow(N - 1) + 1
        r = ec_mul(k)[0] % N
        s = pow(k, -1, N) * (z + r * d) % N
        if r and s:
            s = min(s, N - s)
            return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def b64url(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def service_auth(secret, iss, aud, lxm, ttl=300, now=None):
    now = int(now or time.time())
    header = {"typ": "JWT", "alg": "ES256K"}
    payload = {"iat": now, "iss": iss, "aud": aud, "exp": now + ttl, "lxm": lxm, "jti": secrets.token_hex(16)}
    signing_input = f"{b64url(json.dumps(header).encode())}.{b64url(json.dumps(payload).encode())}".encode()
    return f"{signing_input.decode()}.{b64url(es256k_sign(secret, signing_input))}"


def read_key(path):
    raw = Path(path).read_bytes()
    if len(raw) == 32:
        return raw
    text = raw.decode().strip()
    if len(text) == 64:
        return bytes.fromhex(text)
    fail(f"{path} must hold a 32-byte key, raw or as 64 hex chars")


# --- the vlPDS node ---

class Xrpc:
    def __init__(self, base, auth=None):
        self.base, self.auth = base.rstrip("/"), auth

    def call(self, method, nsid, params=None, body=None, auth=None, headers=None, timeout=120):
        url = f"{self.base}/xrpc/{nsid}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        h = dict(headers or {})
        if auth or self.auth:
            h["Authorization"] = auth or self.auth
        data = body
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return r.status, raw
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def json(self, method, nsid, **kw):
        status, raw = self.call(method, nsid, **kw)
        try:
            return status, json.loads(raw) if raw else {}
        except ValueError:
            return status, {"raw": raw[:200].decode(errors="replace")}


def basic(password):
    return "Basic " + base64.b64encode(f"admin:{password}".encode()).decode()


def is_vlpds(node):
    status, h = node.json("GET", "_health")
    return status == 200 and "+" in str(h.get("version", ""))


def must(status, body, what):
    if status != 200:
        fail(f"{what}: {status} {body.get('error', '')} {body.get('message', '')}")
    return body


@dataclass
class ImportState:
    path: Path
    car_root: str
    did: str = None
    done: list = None

    @classmethod
    def load(cls, path, car_root):
        p = Path(path)
        if not p.exists():
            return cls(p, car_root, None, [])
        saved = json.loads(p.read_text())
        done = saved["done"]
        if saved["carRoot"] != car_root:
            done = [step for step in done if step in ("create", "key")]
        return cls(p, car_root, saved.get("did"), done)

    def mark(self, step):
        self.done.append(step)
        self.path.write_text(json.dumps({"carRoot": self.car_root, "did": self.did, "done": self.done}))


def import_account(a, node, admin, state, report=print):
    session = None
    a.did = state.did or a.did

    def login():
        status, body = node.json("POST", "com.atproto.server.createSession",
                                 body={"identifier": a.did, "password": a.password})
        return "Bearer " + must(status, body, "createSession")["accessJwt"]

    if "create" not in state.done:
        status, body = admin.json("POST", "com.atproto.server.createInviteCode", body={"useCount": 1})
        invite = must(status, body, "createInviteCode")["code"]
        req = {"handle": a.handle, "email": a.email, "password": a.password, "inviteCode": invite}
        auth = None
        if a.key:
            req["did"] = a.did
            auth = "Bearer " + service_auth(a.key, a.did, a.service_did, "com.atproto.server.createAccount")
        status, body = node.json("POST", "com.atproto.server.createAccount", body=req, auth=auth)
        body = must(status, body, "createAccount")
        a.did = state.did = body["did"]
        session = "Bearer " + body["accessJwt"]
        state.mark("create")
        report(f"account created ({'its own DID' if a.key else 'a new DID'})")

    if "key" not in state.done and a.import_key:
        t = time.monotonic()
        status, body = admin.json("POST", "vlpds.admin.importSigningKey",
                                  body={"did": a.did, "privateKey": a.import_key.hex()})
        must(status, body, "importSigningKey")
        state.mark("key")
        report(f"signing key imported, {time.monotonic() - t:.1f}s")

    if "repo" not in state.done:
        session = session or login()
        size = Path(a.car).stat().st_size
        t = time.monotonic()
        with open(a.car, "rb") as f:
            status, raw = node.call("POST", "com.atproto.repo.importRepo", body=f, auth=session, timeout=6 * 3600,
                                    headers={"Content-Type": CAR_MIME, "Content-Length": str(size)})
        if status != 200:
            fail(f"importRepo: {status} {raw[:300]!r}")
        state.mark("repo")
        secs = time.monotonic() - t
        report(f"repo imported: {size / 1e9:.2f} GB in {secs:.0f}s ({size / 1e6 / max(secs, 1):.1f} MB/s)")

    if "prefs" not in state.done and a.prefs is not None:
        session = login()
        status, body = node.json("POST", "app.bsky.actor.putPreferences", body={"preferences": a.prefs},
                                 auth=session)
        must(status, body, "putPreferences")
        state.mark("prefs")
        report(f"{len(a.prefs)} preferences written")

    if "activate" not in state.done and a.activate:
        session = login()
        status, body = node.json("POST", "com.atproto.server.activateAccount", auth=session)
        must(status, body, "activateAccount")
        state.mark("activate")
        report("account activated")
    return a.did


@dataclass
class NewAccount:
    did: str
    handle: str
    email: str
    password: str
    car: str
    service_did: str
    key: bytes = None
    import_key: bytes = None
    prefs: list = None
    activate: bool = False


def node_head(node, did):
    status, body = node.json("GET", "com.atproto.sync.getLatestCommit", params={"did": did})
    head = must(status, body, "getLatestCommit")
    status, raw = node.call("GET", "com.atproto.sync.getBlocks", params={"did": did, "cids": head["cid"]})
    if status != 200:
        fail(f"getBlocks: {status}")
    return commit_of_block_car(raw, head["cid"])


# --- commands ---

def cmd_blob_list(args):
    n = write_blob_list(blob_rows(args.store, args.since), sys.stdout)
    print(f"{n} blobs", file=sys.stderr)


def cmd_prefs(args):
    json.dump(prefs(args.store), sys.stdout)


def cmd_account(args):
    json.dump(account(args.accounts, args.did), sys.stdout)


def cmd_copy_blobs(args):
    if args.src_bucket == args.dst_bucket:
        fail("the destination bucket is the source bucket: this tool never writes there")
    blobs = read_blob_list(args.list)
    if args.sample:
        blobs = random.Random(args.seed).sample(blobs, min(args.sample, len(blobs)))
        blobs.sort(key=lambda b: b.cid)
    digest = hashlib.sha256((file_digest(args.list) + f":{args.sample}:{args.seed}").encode()).hexdigest()
    state = CopyState.load(args.state, digest)
    client = S3Client(s3_from_env())
    dst_did = args.dst_did or args.did

    def copy_one(b):
        return client.copy(args.src_bucket, src_key(args.did, b.cid), args.dst_bucket,
                           dst_key(args.dst_prefix, dst_did, b.cid), b.mime)

    with open(args.missing, "a") as missing:
        copy_blobs(blobs, copy_one, state, lambda: state.save(digest), args.jobs, args.chunk, missing)
    print(f"done: {state.done} copied or checked, {state.missing} missing at the source (listed in {args.missing})")


def cmd_check_blobs(args):
    listed = read_blob_list(args.list)
    blobs = random.Random(args.seed).sample(listed, min(args.sample, len(listed)))
    client = S3Client(s3_from_env())
    bad = 0
    for b in blobs:
        status, h = with_retries(lambda: client.head(args.dst_bucket, dst_key(args.dst_prefix, args.did, b.cid)))
        if status != 200 or int(h.get("content-length", -1)) != b.size or h.get("content-type") != b.mime:
            bad += 1
    print(f"checked {len(blobs)}: {len(blobs) - bad} match, {bad} differ or are missing")
    if bad:
        sys.exit(1)


def cmd_car_root(args):
    c = car_commit(args.car)
    print(json.dumps({"commit": c.cid, "did": c.did, "rev": c.rev, "data": c.data}))


def cmd_import(args):
    node = Xrpc(args.node)
    admin = Xrpc(args.admin, basic(Path(args.admin_password_file).read_text().strip()))
    if not is_vlpds(node):
        fail(f"{args.node} is not a vlPDS node: this tool never writes to the old PDS")
    commit = car_commit(args.car)
    acct = json.loads(Path(args.account).read_text())
    key = read_key(args.key) if args.key else None
    a = NewAccount(
        did=args.did,
        handle=args.handle or acct["handle"],
        email=acct["email"],
        password=Path(args.password_file).read_text().strip(),
        car=args.car,
        service_did=args.service_did,
        key=key if not args.fresh_did else None,
        import_key=key or (secrets.token_bytes(32) if args.fresh_did else None),
        prefs=json.loads(Path(args.prefs).read_text()) if args.prefs else None,
        activate=args.activate,
    )
    state = ImportState.load(args.state, commit.cid)
    did = import_account(a, node, admin, state)
    print(json.dumps({"did": did, "steps": state.done}))


def cmd_verify(args):
    node = Xrpc(args.node)
    want = car_commit(args.car)
    head = node_head(node, args.did)
    ok = head.data == want.data
    print(f"data root: {'matches' if ok else 'DIFFERS'} the CAR's; head rev {head.rev}, CAR rev {want.rev}")
    status, body = node.json("GET", "com.atproto.sync.getRepoStatus", params={"did": args.did})
    print(f"repo status: {body.get('active')} {body.get('status', '')}".rstrip())
    status, body = node.json("GET", "com.atproto.repo.describeRepo", params={"repo": args.did})
    print(f"handle correct: {body.get('handleIsCorrect')}")
    if not ok:
        sys.exit(1)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("blob-list")
    s.add_argument("--store", required=True)
    s.add_argument("--since", help="only blobs created at or after this ISO time (the delta)")
    s.set_defaults(fn=cmd_blob_list)

    s = sub.add_parser("prefs")
    s.add_argument("--store", required=True)
    s.set_defaults(fn=cmd_prefs)

    s = sub.add_parser("account")
    s.add_argument("--accounts", required=True)
    s.add_argument("--did", required=True)
    s.set_defaults(fn=cmd_account)

    s = sub.add_parser("copy-blobs")
    s.add_argument("--list", required=True)
    s.add_argument("--did", required=True)
    s.add_argument("--dst-did", help="the DID to file the copies under (the dry run's account)")
    s.add_argument("--src-bucket", required=True)
    s.add_argument("--dst-bucket", required=True)
    s.add_argument("--dst-prefix", required=True)
    s.add_argument("--state", required=True)
    s.add_argument("--missing", required=True)
    s.add_argument("--jobs", type=int, default=128)
    s.add_argument("--chunk", type=int, default=4096)
    s.add_argument("--sample", type=int, default=0)
    s.add_argument("--seed", type=int, default=727)
    s.set_defaults(fn=cmd_copy_blobs)

    s = sub.add_parser("check-blobs")
    s.add_argument("--list", required=True)
    s.add_argument("--did", required=True)
    s.add_argument("--dst-bucket", required=True)
    s.add_argument("--dst-prefix", required=True)
    s.add_argument("--sample", type=int, default=1000)
    s.add_argument("--seed", type=int, default=0)
    s.set_defaults(fn=cmd_check_blobs)

    s = sub.add_parser("car-root")
    s.add_argument("car")
    s.set_defaults(fn=cmd_car_root)

    s = sub.add_parser("import")
    s.add_argument("--node", required=True, help="the vlPDS node's XRPC base, e.g. http://127.0.0.1:2583")
    s.add_argument("--admin", required=True, help="its admin listener, e.g. http://127.0.0.1:2585")
    s.add_argument("--admin-password-file", required=True)
    s.add_argument("--did", required=True)
    s.add_argument("--handle", help="default: the old account's")
    s.add_argument("--service-did", required=True, help="the node's service DID (the JWT's aud)")
    s.add_argument("--account", required=True, help="the `account` command's JSON")
    s.add_argument("--password-file", required=True)
    s.add_argument("--key", help="the account's signing key, 32 raw bytes or 64 hex chars")
    s.add_argument("--car", required=True)
    s.add_argument("--prefs")
    s.add_argument("--state", required=True)
    s.add_argument("--activate", action="store_true")
    s.add_argument("--fresh-did", action="store_true",
                   help="dry run: a new account under --handle, a throwaway key, never the real identity")
    s.set_defaults(fn=cmd_import)

    s = sub.add_parser("verify")
    s.add_argument("--node", required=True)
    s.add_argument("--did", required=True)
    s.add_argument("--car", required=True)
    s.set_defaults(fn=cmd_verify)

    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
