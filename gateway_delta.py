"""Bounded, stdlib-only consumer for .ocxpatch files; no deployment behavior.

Public API: build_patch(base, target, output, version), inspect_patch(path),
verify_patch(base, patch), apply_patch(base, patch, output). All return the same
validated manifest dict. Consumers optionally accept expected_package_sha256
from an independent trusted source; a hash inside the package is not trust.
Only build needs Git. Inputs are read-only snapshots; apply never launches Git
or executes content. Existing output is replaced atomically only after checks.

Wire format: MAGIC, uint32 big-endian JSON length, UTF-8 JSON, one zlib stream.
The stream contains Git pack-delta instructions or literal target bytes. Only
the forward half of Git's binary diff is shipped; build verifies BOTH halves.
Limits are fixed consumer policy, never supplied by an untrusted manifest.
SHA256 establishes byte identity, not publisher authenticity. No executable
permissions, telemetry behavior or release provenance are certified here.
Git format references: https://git-scm.com/docs/gitformat-pack and Git base85.c.
"""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import struct
import subprocess
import tempfile
import zlib


MAGIC = b"OCXPATCH\x01"
SCHEMA = "ocx-git-binary-v1"
TELEMETRY_CONTRACT = "reported-only-v1"
MAX_FILE = 256 * 1024 * 1024
MAX_PAYLOAD = 272 * 1024 * 1024
MAX_PACKAGE = MAX_PAYLOAD + 1024 * 1024
MAX_MANIFEST = 4096
MAX_OPS = 4_000_000
MAX_GIT_TEXT = MAX_PACKAGE * 3
CHUNK = 1024 * 1024
_FIELDS = {
    "schema", "version", "telemetryContract", "baseSHA256", "targetSHA256",
    "baseSize", "targetSize", "encoding", "payloadSize", "payloadSHA256",
    "compressedSize",
}


class PatchError(ValueError):
    """Invalid, incompatible, oversized or corrupt patch/input."""


def _require(condition, message):
    if not condition:
        raise PatchError(message)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _integer(value, maximum, name):
    _require(type(value) is int and 0 <= value <= maximum, name + " limit/type")


def _version(value):
    _require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", value),
             "invalid version")


def _manifest_check(m):
    _require(type(m) is dict and set(m) == _FIELDS, "unknown/missing manifest fields")
    _require(m["schema"] == SCHEMA, "unknown schema")
    _require(m["telemetryContract"] == TELEMETRY_CONTRACT, "unknown telemetryContract")
    _version(m["version"])
    _require(m["encoding"] in ("git-delta-zlib", "literal-zlib"), "unknown encoding")
    for key in ("baseSize", "targetSize"):
        _integer(m[key], MAX_FILE, key)
    _integer(m["payloadSize"], MAX_PAYLOAD, "payloadSize")
    _integer(m["compressedSize"], MAX_PAYLOAD, "compressedSize")
    for key in ("baseSHA256", "targetSHA256", "payloadSHA256"):
        _require(isinstance(m[key], str) and re.fullmatch("[0-9a-f]{64}", m[key]),
                 "invalid " + key)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def _read_regular(path, limit):
    with open(path, "rb") as f:
        s = os.fstat(f.fileno())
        _require(stat.S_ISREG(s.st_mode), "input is not a regular file")
        _require(s.st_size <= limit, "input size limit")
        data = f.read(limit + 1)
        _require(len(data) == s.st_size and len(data) <= limit, "input changed/size limit")
        return data


def _safe_output(output, inputs, package=False):
    p = Path(output)
    if package:
        _require(p.suffix.lower() == ".ocxpatch", "patch output must end in .ocxpatch")
    _require(not p.is_symlink(), "output must not be a symlink")
    if p.exists():
        _require(p.is_file(), "output is not a regular file")
    for source in inputs:
        _require(p.resolve() != Path(source).resolve(), "output aliases an input")
        if p.exists():
            _require(not os.path.samefile(p, source), "output aliases an input")
    return p


def _atomic_write(output, inputs, writer, package=False):
    p = _safe_output(output, inputs, package)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    # On Windows mkstemp may retry PermissionError when os.access reports a
    # protected directory writable. Retry only real name collisions, at most
    # eight attempts; permission and other I/O errors propagate immediately.
    for attempt in range(8):
        name = p.parent / ("." + p.name + "." + secrets.token_hex(16) + ".tmp")
        try:
            fd = os.open(name, flags, 0o600)
        except FileExistsError:
            if attempt == 7:
                raise
        else:
            break
    try:
        try:
            stream = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with stream as f:
            writer(f)
            f.flush()
            os.fsync(f.fileno())
        # Recheck aliases just before replacement; replacement never opens base
        # for writing. Caller must own the output directory (no hostile racers).
        _safe_output(p, inputs, package)
        os.replace(name, p)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _inflate(compressed, expected):
    _integer(expected, MAX_PAYLOAD, "inflated size")
    _require(len(compressed) <= MAX_PAYLOAD, "compressed size limit")
    d = zlib.decompressobj()
    try:
        data = d.decompress(compressed, expected + 1)
    except zlib.error as exc:
        raise PatchError("invalid zlib stream") from exc
    _require(len(data) == expected, "inflated size mismatch/limit")
    _require(d.eof and not d.unused_data and not d.unconsumed_tail,
             "truncated/trailing zlib stream")
    return data


def _varint(data, pos):
    value = 0
    for i in range(5):
        _require(pos < len(data), "truncated varint")
        b = data[pos]
        pos += 1
        _require(i != 4 or b <= 15, "varint overflow")
        value |= (b & 127) << (i * 7)
        if not b & 128:
            _require(i == 0 or b != 0, "noncanonical varint")
            return value, pos
    raise PatchError("varint overflow")


def _operations(data, base_size, target_size):
    """Yield (copy-offset or None, length, literal-position); validate all bounds."""
    source, pos = _varint(data, 0)
    target, pos = _varint(data, pos)
    _require(source == base_size and target == target_size, "delta size mismatch")
    produced = count = 0
    while pos < len(data):
        _require(produced < target_size, "trailing delta instructions")
        count += 1
        _require(count <= MAX_OPS, "operation limit")
        op = data[pos]
        pos += 1
        _require(op != 0, "reserved delta opcode")
        if op & 128:
            offset = length = 0
            for bit in range(7):
                if op & (1 << bit):
                    _require(pos < len(data), "truncated copy instruction")
                    if bit < 4:
                        offset |= data[pos] << (8 * bit)
                    else:
                        length |= data[pos] << (8 * (bit - 4))
                    pos += 1
            length = length or 65536
            _require(offset <= base_size and length <= base_size - offset,
                     "copy offset/length outside base")
            literal_pos = 0
        else:
            offset, length, literal_pos = None, op, pos
            _require(length <= len(data) - pos, "truncated add instruction")
            pos += length
        _require(length <= target_size - produced, "output size overflow")
        produced += length
        yield offset, length, literal_pos
    _require(produced == target_size, "incomplete delta output")


def _pieces(kind, data, base, base_size, target_size):
    if kind == "literal-zlib":
        _require(len(data) == target_size, "literal size mismatch")
        for pos in range(0, len(data), CHUNK):
            yield memoryview(data)[pos:pos + CHUNK]
    else:
        for offset, length, pos in _operations(data, base_size, target_size):
            view = memoryview(data)[pos:pos + length] if offset is None else memoryview(base)[offset:offset + length]
            for start in range(0, length, CHUNK):
                yield view[start:start + CHUNK]


def _verify_reconstruction(kind, data, base, target_size, expected_sha, sink=None):
    digest = hashlib.sha256()
    for piece in _pieces(kind, data, base, len(base), target_size):
        digest.update(piece)
        if sink is not None:
            sink.write(piece)
    _require(digest.hexdigest() == expected_sha, "target SHA256 mismatch")


def _load_patch(path, expected_package_sha256=None):
    if expected_package_sha256 is not None:
        _require(isinstance(expected_package_sha256, str)
                 and re.fullmatch('[0-9a-f]{64}', expected_package_sha256),
                 'invalid expected package SHA256')
    with open(path, "rb") as f:
        s = os.fstat(f.fileno())
        _require(stat.S_ISREG(s.st_mode) and s.st_size <= MAX_PACKAGE, "package size/type limit")
        _require(f.read(len(MAGIC)) == MAGIC, "unknown container/version")
        header = f.read(4)
        _require(len(header) == 4, "truncated container header")
        size = struct.unpack(">I", header)[0]
        _require(0 < size <= MAX_MANIFEST, "manifest size limit")
        raw = f.read(size)
        _require(len(raw) == size, "truncated manifest")
        try:
            m = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
        except (UnicodeError, ValueError, RecursionError) as exc:
            raise PatchError("invalid manifest JSON: " + str(exc)) from exc
        _manifest_check(m)
        _require(s.st_size == len(MAGIC) + 4 + size + m["compressedSize"],
                 "package length mismatch/trailing data")
        compressed = f.read(m["compressedSize"] + 1)
        _require(len(compressed) == m["compressedSize"], "compressed size mismatch")
    if expected_package_sha256 is not None:
        # Hash the very snapshot being decoded, not a separate pathname read.
        package_hash = hashlib.sha256(MAGIC + header + raw)
        package_hash.update(compressed)
        _require(package_hash.hexdigest() == expected_package_sha256,
                 'package SHA256 does not match trusted digest')
    data = _inflate(compressed, m["payloadSize"])
    _require(_sha(data) == m["payloadSHA256"], "payload SHA256 mismatch")
    if m["encoding"] == "literal-zlib":
        _require(len(data) == m["targetSize"] and _sha(data) == m["targetSHA256"],
                 "literal target mismatch")
    else:
        for _ in _operations(data, m["baseSize"], m["targetSize"]):
            pass
    return m, data


def inspect_patch(path, *, expected_package_sha256=None):
    """Validate container, payload and instructions; return manifest.

    COPY target SHA256 is checked by apply_patch, which has the base bytes.
    No paths or commands in the package are used; no filesystem writes occur.
    """
    return _load_patch(path, expected_package_sha256)[0]


def package_digest(path):
    """Bounded container fingerprint, without decompressing untrusted payloads."""
    return _sha(_read_regular(path, MAX_PACKAGE))


def verify_patch(base, patch, *, expected_package_sha256=None):
    """Read-only full reconstruction check; never write or execute a candidate.

    This verifies bytes, not upstream provenance or the telemetry contract's
    semantics. Maintainers must audit/test those before approving a new digest.
    """
    m, data = _load_patch(patch, expected_package_sha256)
    original = _read_regular(base, MAX_FILE)
    _require(len(original) == m['baseSize'], 'base size mismatch')
    _require(_sha(original) == m['baseSHA256'], 'base SHA256 mismatch')
    _verify_reconstruction(m['encoding'], data, original, m['targetSize'], m['targetSHA256'])
    return m


def apply_patch(base, patch, output, *, expected_package_sha256=None):
    """Rebuild only output, preserving base/patch and old output on any error."""
    _safe_output(output, (base, patch))
    m, data = _load_patch(patch, expected_package_sha256)
    original = _read_regular(base, MAX_FILE)
    _require(len(original) == m["baseSize"], "base size mismatch")
    _require(_sha(original) == m["baseSHA256"], "base SHA256 mismatch")

    def write(f):
        _verify_reconstruction(m["encoding"], data, original, m["targetSize"], m["targetSHA256"], f)

    _atomic_write(output, (base, patch), write)
    return m


def _decode85(line):
    _require(2 <= len(line) <= 66, "base85 line length")
    c = line[0]
    size = c - 65 + 1 if 65 <= c <= 90 else c - 97 + 27 if 97 <= c <= 122 else 0
    _require(1 <= size <= 52 and len(line) == 1 + ((size + 3) // 4) * 5,
             "base85 prefix/length")
    try:
        raw = base64.b85decode(line[1:])
    except ValueError as exc:
        raise PatchError("invalid base85/overflow") from exc
    _require(not any(raw[size:]), "nonzero base85 padding")
    return raw[:size]


def _git_blocks(path):
    """Read exactly forward then reverse, never treat the reverse as the target."""
    _require(Path(path).stat().st_size <= MAX_GIT_TEXT, "Git output size limit")
    blocks = []
    with open(path, "rb") as f:
        for _ in range(8):
            line = f.readline(4097)
            _require(len(line) <= 4096, "Git header limit")
            if line == b"GIT binary patch\n":
                break
        else:
            raise PatchError("missing Git binary patch")
        for _ in range(2):
            header = f.readline(81)
            match = re.fullmatch(rb"(delta|literal) ([0-9]{1,10})\n", header)
            _require(match is not None, "invalid Git block header")
            expected = int(match[2])
            _integer(expected, MAX_PAYLOAD, "Git block size")
            compressed = bytearray()
            while True:
                line = f.readline(69)
                if line == b"\n":
                    break
                _require(line.endswith(b"\n"), "truncated Git block")
                chunk = _decode85(line[:-1])
                _require(len(compressed) + len(chunk) <= MAX_PAYLOAD, "Git compressed limit")
                compressed.extend(chunk)
            data = _inflate(compressed, expected)
            kind = "git-delta-zlib" if match[1] == b"delta" else "literal-zlib"
            blocks.append((kind, data))
        _require(not f.read(1), "trailing Git patch data")
    return blocks


def build_patch(base, target, output, version):
    """Development-only Git diff in an isolated temporary directory.

    A literal is supported when Git chooses it (or inputs are identical).
    Requires a trusted Git executable on PATH; never runs any shell commands.
    """
    _version(version)
    _safe_output(output, (base, target), package=True)
    original = _read_regular(base, MAX_FILE)
    desired = _read_regular(target, MAX_FILE)
    base_sha, target_sha = _sha(original), _sha(desired)
    if original == desired:
        # Identity needs no Git special case parsing; a tiny COPY stream suffices.
        def varint(value):
            result = bytearray()
            while value >= 128:
                result.append((value & 127) | 128)
                value >>= 7
            result.append(value)
            return result
        body = varint(len(original)) + varint(len(desired))
        for offset in range(0, len(original), 65536):
            length = min(65536, len(original) - offset)
            op, args = 128, bytearray()
            for bit in range(7):
                value = (offset >> (8 * bit)) & 255 if bit < 4 else (length >> (8 * (bit - 4))) & 255
                if value:
                    op |= 1 << bit
                    args.append(value)
            body.append(op)
            body.extend(args)
        kind, data = "git-delta-zlib", bytes(body)
    else:
        git = shutil.which("git")
        _require(git is not None, "build requires Git on PATH")
        with tempfile.TemporaryDirectory(prefix="ocx-delta-build-") as directory:
            root = Path(directory)
            (root / "base.bin").write_bytes(original)
            (root / "target.bin").write_bytes(desired)
            attrs = root / "binary-attributes"
            attrs.write_text("* -diff\n", encoding="ascii")
            env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
            env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_ATTR_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
            command = [git, "--no-pager", "-c", "core.attributesFile=" + str(attrs),
                       "-c", "core.autocrlf=false", "diff", "--no-index", "--binary",
                       "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color",
                       "--", "base.bin", "target.bin"]
            with (root / "diff.bin").open("wb") as stdout, (root / "stderr").open("wb") as stderr:
                try:
                    result = subprocess.run(command, cwd=root, env=env, stdout=stdout,
                                            stderr=stderr, timeout=180, check=False)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise PatchError("Git build failed/timed out") from exc
            _require(result.returncode == 1, "Git diff failed: exit " + str(result.returncode))
            forward, reverse = _git_blocks(root / "diff.bin")
            kind, data = forward
            _verify_reconstruction(reverse[0], reverse[1], desired, len(original), base_sha)
    _verify_reconstruction(kind, data, original, len(desired), target_sha)
    compressed = zlib.compress(data, 9)
    m = dict(schema=SCHEMA, version=version, telemetryContract=TELEMETRY_CONTRACT,
             baseSHA256=base_sha, targetSHA256=target_sha, baseSize=len(original),
             targetSize=len(desired), encoding=kind, payloadSize=len(data),
             payloadSHA256=_sha(data), compressedSize=len(compressed))
    _manifest_check(m)
    header = json.dumps(m, sort_keys=True, separators=(",", ":")).encode("utf-8")
    _require(len(header) <= MAX_MANIFEST, "manifest size limit")
    _require(len(MAGIC) + 4 + len(header) + len(compressed) <= MAX_PACKAGE, "package size limit")

    def write(f):
        f.write(MAGIC)
        f.write(struct.pack(">I", len(header)))
        f.write(header)
        f.write(compressed)

    _atomic_write(output, (base, target), write, package=True)
    return m


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build")
    for arg in ("base", "target", "output", "version"):
        build.add_argument(arg)
    apply = commands.add_parser("apply")
    for arg in ("base", "patch", "output"):
        apply.add_argument(arg)
    commands.add_parser("inspect").add_argument("path")
    verify = commands.add_parser('verify', help='verify reconstruction without writing or running files')
    verify.add_argument('base')
    verify.add_argument('patch')
    for consumer in (apply, verify, commands.choices['inspect']):
        consumer.add_argument('--expected-package-sha256', help='digest from an independently trusted source')
    args = vars(parser.parse_args(argv))
    command = args.pop("command")
    try:
        m = {"build": build_patch, "apply": apply_patch, "inspect": inspect_patch,
             'verify': verify_patch}[command](**args)
    except (PatchError, OSError) as exc:
        parser.exit(1, "gateway_delta: " + str(exc) + "\n")
    print(json.dumps(m, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
