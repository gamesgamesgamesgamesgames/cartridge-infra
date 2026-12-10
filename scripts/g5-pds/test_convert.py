# Run from the repo root:
#   python3 -m unittest discover -s scripts/g5-pds -p 'test_*.py'
import contextlib
import datetime as dt
import hashlib
import io
import json
import sqlite3
import http.server
import tempfile
import threading
import unittest
from pathlib import Path

import convert


def cbor(v):
    def head(major, n):
        if n < 24:
            return bytes([major << 5 | n])
        for info, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
            if n < 1 << (8 * size):
                return bytes([major << 5 | info]) + n.to_bytes(size, "big")
    if isinstance(v, convert.Cid):
        raw = b"\x00" + v.raw
        return bytes([0xD8, 42]) + head(2, len(raw)) + raw
    if v is None:
        return b"\xf6"
    if isinstance(v, int):
        return head(0, v)
    if isinstance(v, bytes):
        return head(2, len(v)) + v
    if isinstance(v, str):
        return head(3, len(v.encode())) + v.encode()
    if isinstance(v, list):
        return head(4, len(v)) + b"".join(cbor(x) for x in v)
    return head(5, len(v)) + b"".join(cbor(k) + cbor(x) for k, x in sorted(v.items()))


def varint(n):
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out += bytes([b | 0x80])
        else:
            return out + bytes([b])


def cid_of(block):
    return convert.Cid(b"\x01\x71\x12\x20" + hashlib.sha256(block).digest())


def car(root_block, others=()):
    root = cid_of(root_block)
    header = cbor({"roots": [root], "version": 1})
    out = varint(len(header)) + header
    for block in (*others, root_block):
        c = cid_of(block).raw
        out += varint(len(c) + len(block)) + c + block
    return root, out


class SigV4(unittest.TestCase):
    def test_aws_get_object_example(self):
        h = convert.sigv4(
            "GET", "examplebucket.s3.amazonaws.com", "/test.txt", {"Range": "bytes=0-9"}, convert.EMPTY_SHA256,
            dt.datetime(2013, 5, 24, tzinfo=dt.timezone.utc), "us-east-1",
            "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        )
        self.assertTrue(h["authorization"].endswith(
            "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date,"
            " Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"))

    def test_keys_quote_the_did_colons(self):
        key = convert.dst_key("pds", "did:web:example.com", "bafk")
        self.assertEqual(key, "pds/blob/did:web:example.com/bafk")
        self.assertEqual(convert.s3_quote(f"/b/{key}"), "/b/pds/blob/did%3Aweb%3Aexample.com/bafk")
        self.assertEqual(convert.src_key("did:web:example.com", "bafk"), "blocks/did:web:example.com/bafk")


class ServiceAuth(unittest.TestCase):
    def test_es256k_verifies_and_is_low_s(self):
        try:
            from cryptography.exceptions import InvalidSignature  # noqa: F401
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import ec
            from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        except ImportError:
            self.skipTest("cryptography is not installed")
        secret = bytes(range(1, 33))
        public = ec.derive_private_key(int.from_bytes(secret, "big"), ec.SECP256K1()).public_key()
        for _ in range(5):
            jwt = convert.service_auth(secret, "did:web:a.example", "did:web:b.example", "x.y.z")
            signing_input, sig = jwt.rsplit(".", 1)
            raw = convert.base64.urlsafe_b64decode(sig + "==")
            r, s = int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")
            self.assertLessEqual(s, convert.N // 2)
            public.verify(encode_dss_signature(r, s), signing_input.encode(), ec.ECDSA(hashes.SHA256()))
        payload = json.loads(convert.base64.urlsafe_b64decode(jwt.split(".")[1] + "=="))
        self.assertEqual((payload["iss"], payload["aud"], payload["lxm"]), ("did:web:a.example", "did:web:b.example", "x.y.z"))
        self.assertEqual(payload["exp"] - payload["iat"], 300)

    def test_read_key_takes_raw_or_hex(self):
        with tempfile.TemporaryDirectory() as d:
            raw, hexed = Path(d, "raw"), Path(d, "hex")
            raw.write_bytes(bytes(range(32)))
            hexed.write_text(bytes(range(32)).hex() + "\n")
            self.assertEqual(convert.read_key(raw), bytes(range(32)))
            self.assertEqual(convert.read_key(hexed), bytes(range(32)))


class Car(unittest.TestCase):
    def test_root_commit_and_data(self):
        data = cbor({"e": [], "l": None})
        commit = cbor({"did": "did:web:g.example", "rev": "3abc", "data": cid_of(data), "version": 3, "sig": b"\0" * 64})
        root, raw = car(commit, [data])
        with tempfile.NamedTemporaryFile() as f:
            f.write(raw)
            f.flush()
            c = convert.car_commit(f.name)
        self.assertEqual((c.cid, c.did, c.rev, c.data), (str(root), "did:web:g.example", "3abc", str(cid_of(data))))
        self.assertEqual(convert.commit_of_block_car(raw, str(root)), c)
        self.assertTrue(str(root).startswith("bafyrei"))


class Copy(unittest.TestCase):
    def blobs(self, n):
        return [convert.Blob(f"c{i:03}", "image/png", i, "2026-01-01") for i in range(n)]

    def test_resumes_from_the_last_chunk_and_lists_missing(self):
        with tempfile.TemporaryDirectory() as d:
            state = convert.CopyState(Path(d, "s.json"))
            seen = []

            def copy_one(b):
                seen.append(b.cid)
                if b.cid == "c007":
                    raise KeyboardInterrupt
                return b.cid != "c003"

            missing = io.StringIO()
            with self.assertRaises(KeyboardInterrupt):
                convert.copy_blobs(self.blobs(10), copy_one, state, lambda: state.save("L"), 1, 5, missing,
                                   report=lambda _: None)
            self.assertEqual(convert.CopyState.load(state.path, "L").done, 5)
            self.assertEqual(missing.getvalue(), "c003\n")

            state = convert.CopyState.load(state.path, "L")
            seen.clear()
            convert.copy_blobs(self.blobs(10), lambda b: True, state, lambda: state.save("L"), 2, 5, missing,
                               report=lambda _: None)
            self.assertEqual((state.done, state.missing), (10, 1))
            with self.assertRaises(SystemExit):
                convert.CopyState.load(state.path, "other list")

    def test_retries_then_gives_up(self):
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise convert.Retry("503")
            return True

        convert.time.sleep, sleep = (lambda _: None), convert.time.sleep
        try:
            self.assertTrue(convert.with_retries(flaky))
            with self.assertRaises(SystemExit):
                convert.with_retries(lambda: (_ for _ in ()).throw(convert.Retry("503")), attempts=2)
        finally:
            convert.time.sleep = sleep

    def test_refuses_to_write_the_source_bucket(self):
        with self.assertRaises(SystemExit):
            convert.main(["copy-blobs", "--list", "x", "--did", "d", "--src-bucket", "pds-blobs",
                          "--dst-bucket", "pds-blobs", "--dst-prefix", "p", "--state", "s", "--missing", "m"])


class Xrpc(unittest.TestCase):
    def test_streams_a_file_and_encodes_json(self):
        got = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers["Content-Length"])
                got.append((self.headers["Content-Type"], self.rfile.read(n)))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *_):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        node = convert.Xrpc(f"http://127.0.0.1:{server.server_port}")
        with tempfile.TemporaryDirectory() as d:
            car = Path(d, "repo.car")
            car.write_bytes(b"car bytes")
            with open(car, "rb") as f:
                status, _ = node.call("POST", "com.atproto.repo.importRepo", body=f,
                                      headers={"Content-Type": convert.CAR_MIME, "Content-Length": "9"})
        self.assertEqual(status, 200)
        self.assertEqual(node.json("POST", "x.y", body={"a": 1})[0], 200)
        self.assertEqual(got, [(convert.CAR_MIME, b"car bytes"), ("application/json", b'{"a": 1}')])


class OldHost(unittest.TestCase):
    def test_reads_blobs_prefs_and_account_read_only(self):
        with tempfile.TemporaryDirectory() as d:
            store, accounts = Path(d, "store.sqlite"), Path(d, "account.sqlite")
            with contextlib.closing(sqlite3.connect(store)) as db, db:
                db.execute("CREATE TABLE blob (cid, mimeType, size, tempKey, createdAt, takedownRef)")
                db.executemany("INSERT INTO blob VALUES (?,?,?,?,?,?)", [
                    ("b2", "image/png", 2, None, "2026-02-01", None),
                    ("b1", "image/jpeg", 1, None, "2026-01-01", None),
                    ("b3", "image/png", 3, "tmp", "2026-03-01", None),
                    ("b4", "image/png", 4, None, "2026-03-01", "takedown"),
                ])
                db.execute("CREATE TABLE account_pref (id INTEGER PRIMARY KEY, name, valueJson)")
                db.execute("INSERT INTO account_pref (name, valueJson) VALUES ('p', ?)", (json.dumps({"$type": "p"}),))
            with contextlib.closing(sqlite3.connect(accounts)) as db, db:
                db.execute("CREATE TABLE actor (did, handle)")
                db.execute("CREATE TABLE account (did, email)")
                db.execute("INSERT INTO actor VALUES ('did:web:g', 'g.example')")
                db.execute("INSERT INTO account VALUES ('did:web:g', 'ops@g.example')")
            self.assertEqual([b.cid for b in convert.blob_rows(store)], ["b1", "b2"])
            self.assertEqual([b.cid for b in convert.blob_rows(store, "2026-02-01")], ["b2"])
            self.assertEqual(convert.prefs(store), [{"$type": "p"}])
            self.assertEqual(convert.account(accounts, "did:web:g"), {"handle": "g.example", "email": "ops@g.example"})
            with self.assertRaises(sqlite3.OperationalError), convert.readonly_db(store) as db:
                db.execute("DELETE FROM blob")
            out = io.StringIO()
            convert.write_blob_list(convert.blob_rows(store), out)
            listed = Path(d, "list.tsv")
            listed.write_text(out.getvalue())
            self.assertEqual(convert.read_blob_list(listed)[0], convert.Blob("b1", "image/jpeg", 1, "2026-01-01"))


if __name__ == "__main__":
    unittest.main()
