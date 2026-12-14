"""Archive contract (§1.9) — POSIX pax, exact grammar, no floats.

CREATE: per entry, a narrowly-defined PAX metadata record carrying ONLY
``mtime`` (signed-total ns encoding) and ``size``, bound to exactly one
following payload record.

VALIDATE (safe extraction order, applied before ANY extraction):
  1. archive sha256 == receipt hash
  2. grammar first: permitted physical records are payload records and
     per-entry PAX records with ONLY mtime/size keys, each bound to exactly
     one following payload entry; PROHIBITED: global PAX headers, any other
     PAX key (path/linkpath/type/unknown), unbound PAX records
  3. reject resolved entries with absolute path, '..' component, empty or
     NUL-containing name, duplicate/colliding normalized path, symlink or
     hardlink type, device/FIFO/socket special type
  4. member equality against the frozen manifest (paths, types, modes,
     sha256+sizes, mtime_ns)
  5. extract ONLY into a newly created isolated staging root
  6. directory mtimes restored explicitly AFTER member extraction, in
     dependency order (deepest first)
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path, PurePosixPath

_ASCII_INT = re.compile(r"^[0-9]+$")

from tools.skill_migration.paxtime import decode_mtime_ns, encode_mtime_ns

_BLOCK = 512
# typeflags: '0'/'\0' regular, '5' dir, 'x' pax per-entry, 'g' pax global
_SPECIAL_TYPEFLAGS = {"1", "2", "3", "4", "6", "7", "h"}  # hardlink/symlink/dev/fifo/cont/linkhdr


class ArchiveGrammarError(ValueError):
    """The archive violates the §1.9 grammar — refuse before extraction."""


class ArchiveMemberError(ValueError):
    """A resolved entry violates the member-equality or path rules."""


# ---------------------------------------------------------------- raw reading

def _parse_pax_record(payload: bytes) -> tuple[str, str]:
    """Parse ONE pax record ``<len> key=value\\n``. Returns (key, value)."""
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ArchiveGrammarError(f"pax record not utf-8: {e}") from e
    if not text.endswith("\n"):
        raise ArchiveGrammarError("pax record missing trailing newline")
    body = text[:-1]
    # strip the length prefix: digits, then exactly one space
    i = 0
    while i < len(body) and body[i] in "0123456789":
        i += 1
    if i == 0 or i >= len(body) or body[i] != " ":
        raise ArchiveGrammarError(f"pax record missing length prefix: {body[:40]!r}")
    stated_len = int(body[:i])
    if stated_len != len(payload):
        raise ArchiveGrammarError(
            f"pax length prefix {stated_len} != record size {len(payload)}"
        )
    body = body[i + 1 :]
    if "=" not in body:
        raise ArchiveGrammarError(f"pax record missing '=': {body!r}")
    key, _, value = body.partition("=")
    if not key or "\x00" in key or "\x00" in value:
        raise ArchiveGrammarError("NUL in pax key/value")
    return key, value


def _read_header(fd: int, offset: int) -> tuple[bytes, dict]:
    os.lseek(fd, offset, os.SEEK_SET)
    header = os.read(fd, _BLOCK)
    if len(header) != _BLOCK:
        raise ArchiveGrammarError(f"truncated header at offset {offset}")
    if header == b"\x00" * _BLOCK:
        return header, {"typeflag": "\x00", "end": True}
    # checksum: sum of bytes with chksum field as spaces
    stored = header[148:156].decode("ascii", "replace").strip().strip("\x00").strip()
    try:
        stored_val = int(stored, 8) if stored and all(c in "01234567" for c in stored) else -1
    except ValueError:
        stored_val = -1
    signed = header[:148] + b" " * 8 + header[156:]
    unsigned = sum(signed)
    signed_sum = sum((b - 256 if b > 127 else b) for b in signed)
    if stored_val not in (unsigned, signed_sum):
        raise ArchiveGrammarError(f"header checksum mismatch at {offset}")
    _OCT_DIGITS = "01234567"

    def _oct(field: bytes) -> int | None:
        raw = field.decode("ascii", "replace").strip().strip("\x00").strip()
        if not raw:
            return None
        if any(c not in _OCT_DIGITS for c in raw):
            return None  # 0o7 / +5 / 1_0 / unicode digits are not octal
        return int(raw, 8)

    name = header[0:100].decode("utf-8", "replace").rstrip("\x00")
    prefix = header[345:500].decode("utf-8", "replace").rstrip("\x00")
    info = {
        "name": name,
        "prefix": prefix,
        "mode": _oct(header[100:108]),
        "uid": _oct(header[108:116]),
        "gid": _oct(header[116:124]),
        "size": _oct(header[124:136]),
        "mtime_s": _oct(header[136:148]),
        "typeflag": chr(header[156:157][0]) if header[156:157] else "0",
        "linkname": header[157:257].decode("utf-8", "replace").rstrip("\x00"),
        "end": False,
    }
    if prefix and info["typeflag"] in ("0", "\x00", "5"):
        info["name"] = f"{prefix}/{name}"
    return header, info


def _read_data(fd: int, offset: int, size: int) -> bytes:
    os.lseek(fd, offset, os.SEEK_SET)
    chunks = []
    remaining = size
    while remaining > 0:
        chunk = os.read(fd, min(1 << 20, remaining))
        if not chunk:
            raise ArchiveGrammarError("truncated data block")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def scan_archive(path: str | Path) -> list[dict]:
    """Raw scan enforcing the STRICT grammar; returns resolved logical entries.

    Each entry: {name, type, mode, size, sha256, mtime_ns, data (bytes)}.
    No extraction happens here; nothing is written.
    """
    entries: list[dict] = []
    fd = os.open(str(path), os.O_RDONLY)
    try:
        offset = 0
        pending_pax: dict[str, str] | None = None
        saw_end = False
        while True:
            _header_blk, info = _read_header(fd, offset)
            offset += _BLOCK
            if info.get("end"):
                # end-of-archive is TWO zero blocks; anything non-zero after
                # the first is trailing damage — refuse
                second, _ = _read_header(fd, offset)
                if second != b"\x00" * _BLOCK:
                    raise ArchiveGrammarError("missing second end-of-archive block")
                while True:
                    rest = os.read(fd, _BLOCK)
                    if not rest:
                        break  # clean EOF
                    if rest.strip(b"\x00"):
                        raise ArchiveGrammarError(
                            "non-zero bytes after end-of-archive"
                        )
                saw_end = True
                break
            tf = info["typeflag"]
            if tf == "g":
                raise ArchiveGrammarError("global PAX header is prohibited")
            if tf == "x":
                size = info["size"]
                payload = _read_data(fd, offset, size)
                offset += (size + _BLOCK - 1) // _BLOCK * _BLOCK
                key, value = _parse_pax_record(payload)
                if key not in ("mtime", "size"):
                    raise ArchiveGrammarError(
                        f"pax key {key!r} is prohibited (only mtime/size)"
                    )
                if pending_pax is not None and key in pending_pax:
                    raise ArchiveGrammarError(f"duplicate pax key {key!r}")
                pending_pax = dict(pending_pax or {})
                pending_pax[key] = value
                continue
            # payload record — must be file or dir
            if tf not in ("0", "\x00", "5"):
                if tf in _SPECIAL_TYPEFLAGS:
                    raise ArchiveMemberError(f"special/link typeflag {tf!r} refused")
                raise ArchiveGrammarError(f"unexpected typeflag {tf!r}")
            if info["mode"] is None or info["size"] is None:
                raise ArchiveGrammarError(
                    f"unparseable header field(s) at offset {offset - _BLOCK}: "
                    f"mode={info['mode']!r} size={info['size']!r}"
                )
            if pending_pax is None:
                raise ArchiveGrammarError("payload record without bound pax record")
            for required in ("mtime", "size"):
                if required not in pending_pax:
                    raise ArchiveGrammarError(
                        f"payload missing {required} pax record"
                    )
            size = info["size"]
            if not _ASCII_INT.fullmatch(pending_pax["size"]):
                raise ArchiveGrammarError(f"non-canonical pax size: {pending_pax['size']!r}")
            pax_size = int(pending_pax["size"], 10)
            if pax_size != size:
                raise ArchiveGrammarError(
                    f"pax size {pax_size} != header size {size}"
                )
            mtime_ns = decode_mtime_ns(pending_pax["mtime"])
            name = info["name"]
            if not name or "\x00" in name:
                raise ArchiveMemberError("empty or NUL-containing name")
            # component-wise check (substring checks would false-positive
            # on legitimate names like 'v1./notes.md'); a single trailing
            # slash is the ustar DIRECTORY convention, not an empty component
            check_name = name.removesuffix("/")
            comps = check_name.split("/")
            if any(c in ("..", ".") for c in comps) or "" in comps:
                raise ArchiveMemberError(
                    f"'.'/'..'/empty path components refused: {name}"
                )
            pure = PurePosixPath(name)
            if pure.is_absolute() or name.startswith("/"):
                raise ArchiveMemberError(f"absolute path refused: {name}")
            normalized = pure.as_posix()
            if tf == "5":
                data = b""
                if not normalized.endswith("/"):
                    normalized += "/"
                if size != 0:
                    raise ArchiveGrammarError("directory payload with size != 0")
            else:
                data = _read_data(fd, offset, size)
                offset += (size + _BLOCK - 1) // _BLOCK * _BLOCK
                # check the RAW name (PurePosixPath.as_posix() strips a
                # trailing slash, so `normalized` could never end in one)
                if name.endswith("/"):
                    raise ArchiveMemberError(f"file entry with trailing slash: {name}")
            entries.append(
                {
                    "name": normalized,
                    "type": "dir" if tf == "5" else "file",
                    "mode": info["mode"],
                    "size": size,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "mtime_ns": mtime_ns,
                    "data": data,
                }
            )
            pending_pax = None
        if not saw_end:
            raise ArchiveGrammarError("missing end-of-archive marker")
        if pending_pax is not None:
            raise ArchiveGrammarError("trailing pax record without payload")
        # duplicate/colliding normalized paths
        seen: set[str] = set()
        for e in entries:
            key = e["name"].rstrip("/")
            if key in seen:
                raise ArchiveMemberError(f"duplicate/colliding path: {e['name']}")
            seen.add(key)
        return entries
    finally:
        os.close(fd)


# ---------------------------------------------------------------- raw writing

def _pad(n: int) -> int:
    return (-n) % _BLOCK


def _header(name: str, mode: int, size: int, typeflag: str, mtime_s: int) -> bytes:
    if "/" in name and typeflag == "5" and not name.endswith("/"):
        raise ValueError("dir names in tar carry trailing slash")
    prefix = b""
    n_bytes = name.encode("utf-8")
    if len(n_bytes) > 100:
        pure = PurePosixPath(name)
        parts = pure.parts
        # split into prefix (<=155 BYTES) + name (<=100 BYTES) — BOTH stay
        # BYTES (decoding them back to str would break the slice arithmetic)
        for i in range(len(parts) - 1, 0, -1):
            cand_prefix = "/".join(parts[:i]).encode("utf-8")
            cand_name = "/".join(parts[i:]).encode("utf-8")
            if len(cand_prefix) <= 155 and len(cand_name) <= 100:
                prefix, n_bytes = cand_prefix, cand_name
                break
        else:
            raise ValueError(f"name too long for ustar: {name}")
    if len(n_bytes) > 100:
        raise ValueError(f"name field too long: {name}")
    h = bytearray(_BLOCK)
    # BYTE-length-correct slice assignment (char len would RESIZE the
    # bytearray and misalign every later block — non-ASCII names)
    h[0 : len(n_bytes)] = n_bytes
    h[100:107] = f"{mode:07o}".encode()
    h[108:115] = f"{0:07o}".encode()
    h[116:123] = f"{0:07o}".encode()
    h[124:135] = f"{size:011o}".encode()
    h[136:147] = f"{max(mtime_s, 0):011o}".encode()
    h[156:157] = typeflag.encode()
    h[257:262] = b"ustar"
    h[263:265] = b"00"
    if prefix:
        h[345 : 345 + len(prefix)] = prefix
    chksum = sum(h[:148]) + 8 * 0x20 + sum(h[156:])
    h[148:155] = f"{chksum:06o}\x00".encode()
    return bytes(h)


def _pax_record(key: str, value: str) -> bytes:
    # "len key=value\n" where len counts the whole record incl. itself
    payload = f" {key}={value}\n".encode()
    total = len(payload)
    while True:
        cand = len(str(total).encode()) + len(payload)
        if cand == total:
            break
        total = cand
    return str(total).encode() + payload


def create_archive(manifest: dict, tree_root: str | Path, dest: str | Path) -> Path:
    """Write the §1.9-conformant archive for ``manifest`` from ``tree_root``.

    Each entry gets ONE pax record with exactly the keys mtime (signed-total
    ns) and size. Returns dest.
    """
    tree = Path(tree_root)
    destp = Path(dest)
    destp.parent.mkdir(parents=True, exist_ok=True)
    # write to a TEMP file, fsync, then atomic replace: a crash mid-write
    # must never leave a partial .tar at the final name (an unreceipted
    # archive is non-authoritative and a rerun may replace it)
    tmp_path = destp.parent / f".tmp-{destp.name}-{os.urandom(4).hex()}"
    out_fd = os.open(str(tmp_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    out = os.fdopen(out_fd, "wb")
    with out:
        for rel in sorted(manifest["entries"]):
            e = manifest["entries"][rel]
            if e["type"] == "dir":
                name = rel if rel.endswith("/") else rel + "/"
                data = b""
                mode = int(e["mode"], 8)
                mtime_ns = e["mtime_ns"]
                size = 0
            else:
                name = rel
                fp = tree / rel
                fd = os.open(str(fp), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                try:
                    data = b""
                    chunks = []
                    while True:
                        chunk = os.read(fd, 1 << 20)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    data = b"".join(chunks)
                finally:
                    os.close(fd)
                if len(data) != e["size"]:
                    raise RuntimeError(f"tree changed under archive creation: {rel}")
                if hashlib.sha256(data).hexdigest() != e["sha256"]:
                    raise RuntimeError(f"tree changed under archive creation: {rel}")
                mode = int(e["mode"], 8)
                mtime_ns = e["mtime_ns"]
                size = len(data)
            mtime_s = mtime_ns // 1_000_000_000 if mtime_ns >= 0 else -((-mtime_ns + 999_999_999) // 1_000_000_000)
            # the grammar's per-entry PAX records carrying ONLY mtime/size,
            # each bound to exactly one following payload entry: one record
            # per key, each with its own ustar 'x' header, immediately before
            # the payload.
            for key, value in (
                ("mtime", encode_mtime_ns(mtime_ns)),
                ("size", str(size)),
            ):
                rec = _pax_record(key, value)
                out.write(_header(f"PaxHeader/{key}", 0o644, len(rec), "x", 0))
                out.write(rec)
                out.write(b"\x00" * _pad(len(rec)))
            out.write(_header(name, mode, size, "5" if e["type"] == "dir" else "0", mtime_s))
            if data:
                out.write(data)
                out.write(b"\x00" * _pad(len(data)))
        out.write(b"\x00" * (_BLOCK * 2))
        out.flush()
        # sync the WRITING fd BEFORE close (stronger than re-opening
        # read-only and syncing a fresh descriptor — mirrors
        # durability.durable_write_bytes)
        import fcntl as _fcntl

        if hasattr(_fcntl, "F_FULLFSYNC"):
            _fcntl.fcntl(out.fileno(), _fcntl.F_FULLFSYNC)
        else:
            os.fsync(out.fileno())
    os.replace(tmp_path, destp)
    return destp


def file_sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------------- extraction

def extract_to_staging(entries: list[dict], staging_root: str | Path) -> Path:
    """Extract validated entries into a NEWLY created isolated staging root.

    Containment: every resolved path stays under the staging root (no
    symlink members exist by grammar). Directory mtimes are restored AFTER
    all members exist, deepest-first (dependency order).
    """
    staging = Path(staging_root)
    if staging.exists():
        raise FileExistsError(f"staging root must be newly created: {staging}")
    staging.mkdir(parents=True)
    resolved = staging.resolve()
    for e in sorted(entries, key=lambda x: x["name"]):
        target = (staging / e["name"]).resolve()
        if resolved not in target.parents and target != resolved:
            raise ArchiveMemberError(f"extraction escapes staging root: {e['name']}")
        if e["type"] == "dir":
            (staging / e["name"]).mkdir(parents=True, exist_ok=True)
        else:
            parent = (staging / e["name"]).parent
            parent.mkdir(parents=True, exist_ok=True)
            fp = staging / e["name"]
            fd = os.open(str(fp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, e["mode"])
            try:
                offset = 0
                mv = memoryview(e["data"])
                while offset < len(e["data"]):
                    offset += os.write(fd, mv[offset:])  # no short-write truncation
            finally:
                os.close(fd)
            os.chmod(fp, e["mode"])
            os.utime(fp, ns=(e["mtime_ns"], e["mtime_ns"]))
    # directory MODES and mtimes deepest-first, AFTER all content writes
    # (a read-only dir mode applied early would block its own children)
    for e in sorted(
        (x for x in entries if x["type"] == "dir"),
        key=lambda x: x["name"],
        reverse=True,
    ):
        target = staging / e["name"]
        os.chmod(target, e["mode"])
        os.utime(target, ns=(e["mtime_ns"], e["mtime_ns"]))
    return staging


def verify_members(entries: list[dict], manifest: dict) -> list[str]:
    """Member equality: resolved logical set vs frozen manifest, one-to-one."""
    diffs: list[str] = []
    want = dict(manifest["entries"])
    got: dict[str, dict] = {}
    for e in entries:
        # tar dir names carry a trailing slash; the manifest does not
        key = e["name"].rstrip("/")
        w = want.get(key)
        g = {
            "type": e["type"],
            "mode": oct(e["mode"]),
            "size": e["size"],
            "sha256": e["sha256"],
            "mtime_ns": e["mtime_ns"],
        }
        got[key] = g
        if w is None:
            diffs.append(f"archive extra entry: {key}")
            continue
        if w["type"] != g["type"]:
            diffs.append(f"{key}: type {w['type']} != {g['type']}")
        if int(w["mode"], 8) != e["mode"]:
            diffs.append(f"{key}: mode {w['mode']} != {g['mode']}")
        if w["type"] == "file":
            if w["size"] != g["size"]:
                diffs.append(f"{key}: size {w['size']} != {g['size']}")
            if w["sha256"] != g["sha256"]:
                diffs.append(f"{key}: sha256 mismatch")
        if w["mtime_ns"] != g["mtime_ns"]:
            diffs.append(f"{key}: mtime_ns {w['mtime_ns']} != {g['mtime_ns']}")
    for key in sorted(set(want) - set(got)):
        diffs.append(f"archive missing entry: {key}")
    return diffs


def _mode_str(m: int) -> str:
    return oct(stat.S_IMODE(m))
