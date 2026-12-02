"""Password-protected, compressed backups of the whole household database.

The backup password is never stored. It is stretched with scrypt into an X25519 key pair and
only the public half is kept, so the server (including the nightly job) can encrypt backups
but nothing on it can open them; restoring needs the password again.

File layout (``.hfbackup``):

    one line of JSON (the header, not secret): format, version, kdf salt and cost, the
        password's public key, a one-off ephemeral public key, created time
    then chunks: 4-byte big-endian length + ChaCha20-Poly1305 ciphertext

The chunk key comes from X25519(ephemeral, password key) through HKDF-SHA256. Each chunk's
nonce is its counter plus a "last chunk" flag and the header is authenticated with every
chunk, so a changed header, reordered chunks or a cut-off file are all rejected.

The plaintext is gzip-compressed JSON lines: a meta line, then for each table a line naming
its columns followed by one line per row (bytes as {"$b": base64}).
"""
import base64
import gzip
import hashlib
import io
import json
import os
import struct
from datetime import datetime, timezone

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

FORMAT = "household-finance-backup"
VERSION = 1
CHUNK = 1 << 20
SCRYPT_N = 1 << 17  # about 128 MB and half a second: slow to guess, fine to type once
MAX_SCRYPT_N = 1 << 20
MIN_PASSWORD = 12
SUFFIX = ".hfbackup"


class BackupError(ValueError):
    pass


def _b64(raw):
    return base64.b64encode(raw).decode()


def _unb64(text):
    return base64.b64decode(text.encode(), validate=True)


def _raw_public(key):
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _derive(password, salt, n, r, p):
    if not (2 <= n <= MAX_SCRYPT_N and n & (n - 1) == 0 and 1 <= r <= 16 and 1 <= p <= 4):
        raise BackupError("This backup file has invalid settings.")
    seed = Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(password.encode())
    return X25519PrivateKey.from_private_bytes(seed)


def fingerprint(public_b64):
    return hashlib.sha256(_unb64(public_b64)).hexdigest()[:12]


def new_key(password, n=SCRYPT_N):
    """What to store for a new backup password: salt, cost and public key (never the password)."""
    if len(password) < MIN_PASSWORD:
        raise BackupError(f"Use at least {MIN_PASSWORD} characters. A short phrase of four or five words works well.")
    salt = os.urandom(16)
    public = _b64(_raw_public(_derive(password, salt, n, 8, 1).public_key()))
    return dict(salt=_b64(salt), n=n, r=8, p=1, public=public, fingerprint=fingerprint(public))


def check_password(key, password):
    private = _derive(password, _unb64(key["salt"]), key["n"], key["r"], key["p"])
    return _b64(_raw_public(private.public_key())) == key["public"]


def _chunk_key(shared, ephemeral, public):
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=ephemeral + public,
                info=b"household-finance-backup v1").derive(shared)


def _nonce(counter, last):
    return struct.pack(">Q", counter).rjust(11, b"\0") + (b"\1" if last else b"\0")


def encrypt(plain, out, key):
    """Encrypt the binary file-like ``plain`` into ``out`` for the stored public ``key``."""
    public = _unb64(key["public"])
    ephemeral = X25519PrivateKey.generate()
    eph_public = _raw_public(ephemeral.public_key())
    header = json.dumps(dict(format=FORMAT, version=VERSION,
                             kdf=dict(name="scrypt", salt=key["salt"], n=key["n"], r=key["r"], p=key["p"]),
                             key=key["public"], ephemeral=_b64(eph_public),
                             created=datetime.now(timezone.utc).isoformat(timespec="seconds")),
                        separators=(",", ":")).encode() + b"\n"
    aead = ChaCha20Poly1305(_chunk_key(ephemeral.exchange(X25519PublicKey.from_public_bytes(public)), eph_public, public))
    out.write(header)
    counter, block = 0, plain.read(CHUNK)
    while True:
        following = plain.read(CHUNK)
        sealed = aead.encrypt(_nonce(counter, not following), block, header)
        out.write(struct.pack(">I", len(sealed)) + sealed)
        if not following:
            return
        counter, block = counter + 1, following


def read_header(stream):
    line = stream.readline(4096)
    try:
        header = json.loads(line)
        if header.get("format") != FORMAT:
            raise ValueError
    except ValueError:
        raise BackupError("That isn't a Household Finance backup file.") from None
    if header.get("version") != VERSION:
        raise BackupError("This backup was made by a newer version of the app. Update the app first.")
    return header, line


def decrypt(stream, password, out):
    """Decrypt a backup into ``out``. Raises BackupError for a wrong password or a damaged file."""
    header, raw_header = read_header(stream)
    kdf = header["kdf"]
    try:
        private = _derive(password, _unb64(kdf["salt"]), int(kdf["n"]), int(kdf["r"]), int(kdf["p"]))
        public, eph_public = _unb64(header["key"]), _unb64(header["ephemeral"])
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, BackupError):
            raise
        raise BackupError("This backup file is damaged.") from None
    if _raw_public(private.public_key()) != public:
        raise BackupError("That password doesn't open this backup. It needs the backup password that was set "
                          "when the backup was made.")
    aead = ChaCha20Poly1305(_chunk_key(private.exchange(X25519PublicKey.from_public_bytes(eph_public)), eph_public, public))
    counter = 0
    while True:
        size = stream.read(4)
        if len(size) != 4:
            raise BackupError("This backup file is incomplete (it may have been cut off while copying).")
        (length,) = struct.unpack(">I", size)
        sealed = stream.read(length)
        if length > CHUNK + 16 or len(sealed) != length:
            raise BackupError("This backup file is incomplete (it may have been cut off while copying).")
        for last in (False, True):
            try:
                out.write(aead.decrypt(_nonce(counter, last), sealed, raw_header))
                break
            except InvalidTag:
                continue
        else:
            raise BackupError("This backup file is damaged or was changed.")
        if last:
            if stream.read(1):
                raise BackupError("This backup file has extra data after the end.")
            return header
        counter += 1


# ---------------------------------------------------------------------------- contents
def _encode(value):
    if isinstance(value, memoryview):
        value = value.tobytes()
    if isinstance(value, (bytes, bytearray)):
        return {"$b": _b64(bytes(value))}
    return value


def _decode(value):
    if isinstance(value, dict) and set(value) == {"$b"}:
        return _unb64(value["$b"])
    return value


def write_contents(out, tables, meta):
    """``tables`` yields (name, columns, rows). Writes gzip JSON lines and returns row counts."""
    counts = {}
    with gzip.GzipFile(fileobj=out, mode="wb", compresslevel=6, mtime=0) as packed:
        text = io.TextIOWrapper(packed, encoding="utf-8")
        text.write(json.dumps(dict(meta, app=FORMAT)) + "\n")
        for name, columns, rows in tables:
            text.write(json.dumps({"table": name, "columns": columns}) + "\n")
            count = 0
            for row in rows:
                text.write(json.dumps([_encode(v) for v in row], separators=(",", ":")) + "\n")
                count += 1
            counts[name] = count
        text.flush()
        text.detach()
    return counts


def read_contents(stream):
    """Yield ("meta", dict) first, then (table, columns, rows-list) for each table."""
    try:
        with gzip.GzipFile(fileobj=stream, mode="rb") as packed:
            lines = io.TextIOWrapper(packed, encoding="utf-8")
            meta = json.loads(lines.readline())
            if meta.get("app") != FORMAT:
                raise BackupError("That backup's contents aren't from Household Finance.")
            yield "meta", meta
            table, columns, rows = None, None, []
            for line in lines:
                item = json.loads(line)
                if isinstance(item, dict):
                    if table:
                        yield table, columns, rows
                    table, columns, rows = item["table"], item["columns"], []
                else:
                    rows.append([_decode(v) for v in item])
            if table:
                yield table, columns, rows
    except (OSError, EOFError, ValueError, KeyError) as exc:
        if isinstance(exc, BackupError):
            raise
        raise BackupError("That backup's contents couldn't be read.") from None
