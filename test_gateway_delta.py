"""Real Git fixtures and hostile-container tests; all writes stay in temp dirs.

Run: python -B -m unittest -v test_gateway_delta
"""

import base64
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import random
import shutil
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib

import gateway_delta as g


def sha(data):
    return hashlib.sha256(data).hexdigest()


def varint(value):
    out = bytearray()
    while value > 127:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


class ConsumerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.base = self.root / "base.exe"
        self.pack = self.root / "fixture.ocxpatch"
        self.out = self.root / "output.exe"
        self.base.write_bytes(b"abcdefgh")
        # COPY shifted bytes 'cde', ADD 'xy', COPY repeated 'cde'.
        self.payload = b"\x08\x08\x91\x02\x03\x02xy\x91\x02\x03"
        self.expected = b"cdexycde"
        self.m = dict(schema=g.SCHEMA, version="2.100.10-test", telemetryContract="reported-only-v1",
                      baseSHA256=sha(b"abcdefgh"), targetSHA256=sha(self.expected),
                      baseSize=8, targetSize=8, encoding="git-delta-zlib",
                      payloadSize=len(self.payload), payloadSHA256=sha(self.payload),
                      compressedSize=len(zlib.compress(self.payload)))
        self.write_pack()

    def write_pack(self, payload=None, changes=None, compressed=None, raw_json=None):
        m = copy.deepcopy(self.m)
        if payload is None:
            payload = self.payload
        if compressed is None:
            compressed = zlib.compress(payload)
        m.update(payloadSize=len(payload), payloadSHA256=sha(payload), compressedSize=len(compressed))
        m.update(changes or {})
        raw = json.dumps(m).encode() if raw_json is None else raw_json
        self.pack.write_bytes(g.MAGIC + struct.pack(">I", len(raw)) + raw + compressed)
        return m

    def assert_rejected(self, pattern=None, existing=True):
        if existing:
            self.out.write_bytes(b"preserve existing output")
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        context = self.assertRaisesRegex(g.PatchError, pattern) if pattern else self.assertRaises(g.PatchError)
        with context:
            g.apply_patch(self.base, self.pack, self.out)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir()})

    def test_shift_repeat_and_standard_library_only_consumer(self):
        before = self.base.read_bytes(), self.pack.read_bytes()
        with patch.object(g.subprocess, "run", side_effect=AssertionError("consumer ran process")), \
             patch.object(g.shutil, "which", side_effect=AssertionError("consumer needs Git")):
            self.assertEqual(g.inspect_patch(self.pack), self.m)
            self.assertEqual(g.apply_patch(self.base, self.pack, self.out), self.m)
        self.assertEqual(self.out.read_bytes(), self.expected)
        self.assertEqual(before, (self.base.read_bytes(), self.pack.read_bytes()))

    def test_trusted_digest_binds_inspect_verify_and_apply_to_same_package(self):
        expected = sha(self.pack.read_bytes())
        self.assertEqual(g.package_digest(self.pack), expected)
        before = {p.name:p.read_bytes() for p in self.root.iterdir()}
        with patch.object(g.subprocess, 'run', side_effect=AssertionError('must not execute')):
            self.assertEqual(g.inspect_patch(self.pack, expected_package_sha256=expected), self.m)
            self.assertEqual(g.verify_patch(self.base, self.pack, expected_package_sha256=expected), self.m)
            self.assertEqual(before, {p.name:p.read_bytes() for p in self.root.iterdir()})
            g.apply_patch(self.base, self.pack, self.out, expected_package_sha256=expected)
        self.assertEqual(self.out.read_bytes(), self.expected)

    def test_untrusted_digest_fails_before_inflate_or_output_write(self):
        self.out.write_bytes(b'preserve output')
        before = {p.name:p.read_bytes() for p in self.root.iterdir()}
        for consumer, args in ((g.inspect_patch, (self.pack,)),
                               (g.verify_patch, (self.base,self.pack)),
                               (g.apply_patch, (self.base,self.pack,self.out))):
            with self.subTest(consumer=consumer.__name__), \
                 patch.object(g, '_inflate', side_effect=AssertionError('no untrusted inflation')), \
                 self.assertRaisesRegex(g.PatchError, 'trusted digest'):
                consumer(*args, expected_package_sha256='0'*64)
        self.assertEqual(before, {p.name:p.read_bytes() for p in self.root.iterdir()})

    def test_invalid_expected_digest_is_rejected(self):
        for expected in ('', 'A'*64, '0'*63, 42, True):
            with self.subTest(expected=expected), self.assertRaisesRegex(g.PatchError, 'invalid expected'):
                g.verify_patch(self.base, self.pack, expected_package_sha256=expected)

    def test_verify_catches_copy_target_mismatch_without_creating_output(self):
        self.write_pack(changes={'targetSHA256':'0'*64})
        g.inspect_patch(self.pack)  # Structural validation cannot check COPY bytes.
        before = {p.name:p.read_bytes() for p in self.root.iterdir()}
        with self.assertRaisesRegex(g.PatchError, 'target SHA256'):
            g.verify_patch(self.base, self.pack)
        self.assertEqual(before, {p.name:p.read_bytes() for p in self.root.iterdir()})

    def test_verify_wrong_baseline_and_package_swap_leave_all_files_intact(self):
        expected = g.package_digest(self.pack)
        self.base.write_bytes(b'ABCDEFGH')
        with self.assertRaisesRegex(g.PatchError, 'base SHA256'):
            g.verify_patch(self.base, self.pack, expected_package_sha256=expected)
        self.base.write_bytes(b'abcdefgh')
        self.write_pack(changes={'version':'different'})
        with self.assertRaisesRegex(g.PatchError, 'trusted digest'):
            g.verify_patch(self.base, self.pack, expected_package_sha256=expected)
        self.assertFalse(self.out.exists())

    def test_verify_cli_and_package_fingerprint_limits(self):
        expected = g.package_digest(self.pack)
        output = io.StringIO()
        with patch('sys.stdout', output):
            code = g.main(['verify', str(self.base), str(self.pack), '--expected-package-sha256', expected])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue()), self.m)
        self.assertFalse(self.out.exists())
        with patch.object(g, 'MAX_PACKAGE', 5), self.assertRaises(g.PatchError):
            g.package_digest(self.pack)

    def test_literal_and_empty_output(self):
        for desired in (b"a literal\0target", b""):
            with self.subTest(desired=desired):
                m = self.write_pack(desired, dict(encoding="literal-zlib", targetSize=len(desired), targetSHA256=sha(desired)))
                self.assertEqual(g.inspect_patch(self.pack), m)
                self.assertEqual(g.apply_patch(self.base, self.pack, self.out), m)
                self.assertEqual(self.out.read_bytes(), desired)

    def test_existing_output_atomic_replacement(self):
        self.out.write_bytes(b"old")
        g.apply_patch(self.base, self.pack, self.out)
        self.assertEqual(self.out.read_bytes(), self.expected)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["base.exe", "fixture.ocxpatch", "output.exe"])

    def test_wrong_base_same_size(self):
        self.base.write_bytes(b"ABCDEFGH")
        self.assert_rejected("base SHA256")

    def test_wrong_base_size(self):
        self.base.write_bytes(b"wrong")
        self.assert_rejected("base size")

    def test_bad_target_hash_does_not_leave_temporary_output(self):
        self.write_pack(changes={"targetSHA256": "0" * 64})
        self.assert_rejected("target SHA256", existing=False)
        self.assert_rejected("target SHA256", existing=True)

    def test_bad_payload_hash(self):
        self.write_pack(changes={"payloadSHA256": "0" * 64})
        self.assert_rejected("payload SHA256")

    def test_package_truncation_and_trailing(self):
        valid = self.pack.read_bytes()
        for data in (b"", valid[:4], valid[:len(g.MAGIC) + 2], valid[:-1], valid + b"extra"):
            with self.subTest(length=len(data)):
                self.pack.write_bytes(data)
                self.assert_rejected()

    def test_zlib_corruption_truncation_trailing_and_bomb(self):
        compressed = zlib.compress(self.payload)
        for bad in (b"invalid", compressed[:-1], compressed + b"tail",
                    compressed + zlib.compress(b"second stream"), zlib.compress(b"x" * 1_000_000)):
            with self.subTest(length=len(bad)):
                self.write_pack(compressed=bad)
                self.assert_rejected()

    def test_unknown_schema_version_contract_and_fields(self):
        for change in ({"schema": "future"}, {"telemetryContract": "guessed"},
                       {"encoding": "shell"}, {"version": "../../other"}, {"version": ""},
                       {"version": 1}, {"execute": "anything"}):
            with self.subTest(change=change):
                self.write_pack(changes=change)
                self.assert_rejected()
        for key in self.m:
            m = copy.deepcopy(self.m)
            del m[key]
            self.write_pack(raw_json=json.dumps(m).encode())
            self.assert_rejected()
        raw = self.pack.read_bytes()
        self.pack.write_bytes(b"OCXPATCH\x02" + raw[len(g.MAGIC):])
        self.assert_rejected("container/version")

    def test_manifest_types_hashes_and_limits(self):
        changes = [{key: value} for key in ("baseSize", "targetSize", "payloadSize", "compressedSize")
                   for value in (-1, True, 1.2, "8", 2 ** 63)]
        changes += [{key: value} for key in ("baseSHA256", "targetSHA256", "payloadSHA256")
                    for value in ("f" * 63, "G" * 64, None)]
        for change in changes:
            with self.subTest(change=change):
                self.write_pack(changes=change)
                self.assert_rejected()

    def test_json_duplicates_invalid_utf8_nested_and_header_limits(self):
        valid = json.dumps(self.m).encode()
        for raw in (b"{", b"\xff", b"[]", b"null", b"[" * 1100 + b"]" * 1100,
                    valid[:-1] + b',"baseSize":8}'):
            with self.subTest(length=len(raw)):
                self.write_pack(raw_json=raw)
                self.assert_rejected()
        for size in (0, g.MAX_MANIFEST + 1, 0xffffffff):
            self.pack.write_bytes(g.MAGIC + struct.pack(">I", size))
            self.assert_rejected("manifest size")

    def test_varints_bounds_reserved_trailing_instructions(self):
        cases = {
            "empty": b"", "truncated varint": b"\x80", "overflow": b"\xff" * 5 + b"\x00",
            "32bit overflow": b"\x80\x80\x80\x80\x10",
            "noncanonical": b"\x88\x00\x08", "wrong source": b"\x09\x08",
            "wrong target": b"\x08\x09", "zero opcode": b"\x08\x08\x00",
            "copy truncated": b"\x08\x08\xff", "offset overflow": b"\x08\x08\x9f\xff\xff\xff\xff\x08",
            "copy length": b"\x08\x08\x91\x07\x02", "default length": b"\x08\x08\x80",
            "add truncated": b"\x08\x08\x08short", "output overflow": b"\x08\x08\x09abcdefghi",
            "incomplete": b"\x08\x08\x01a", "trailing": self.payload + b"\x01x",
        }
        for name, payload in cases.items():
            with self.subTest(name=name):
                self.write_pack(payload)
                self.assert_rejected()
                with self.assertRaises(g.PatchError):
                    g.inspect_patch(self.pack)

    def test_implicit_copy_length_65536_and_multibyte_offset(self):
        original = random.Random(5).randbytes(65536 + 256)
        self.base.write_bytes(original)
        payload = varint(len(original)) + varint(65536) + b"\x82\x01"
        self.write_pack(payload, dict(baseSize=len(original), targetSize=65536,
                                     baseSHA256=sha(original), targetSHA256=sha(original[256:])))
        g.apply_patch(self.base, self.pack, self.out)
        self.assertEqual(self.out.read_bytes(), original[256:])

    def test_literal_target_mismatch(self):
        self.write_pack(b"abc", dict(encoding="literal-zlib", targetSize=8))
        self.assert_rejected("literal target")

    def test_operation_and_file_and_package_limits(self):
        for name, value in (("MAX_OPS", 1), ("MAX_FILE", 7), ("MAX_PACKAGE", 5),
                            ("MAX_PAYLOAD", 5), ("MAX_MANIFEST", 5)):
            with self.subTest(name=name), patch.object(g, name, value):
                self.assert_rejected()

    def test_output_cannot_alias_base_or_patch(self):
        before = self.base.read_bytes(), self.pack.read_bytes()
        for out in (self.base, self.pack, self.root / "x" / ".." / "base.exe"):
            with self.subTest(out=out), self.assertRaises(g.PatchError):
                g.apply_patch(self.base, self.pack, out)
        os.link(self.base, self.out)
        with self.assertRaises(g.PatchError):
            g.apply_patch(self.base, self.pack, self.out)
        self.assertEqual(before, (self.base.read_bytes(), self.pack.read_bytes()))

    def test_symlink_output_rejected_when_supported(self):
        try:
            self.out.symlink_to(self.base)
        except OSError as exc:
            self.skipTest("symlinks unavailable: " + str(exc))
        with self.assertRaises(g.PatchError):
            g.apply_patch(self.base, self.pack, self.out)
        self.assertEqual(self.base.read_bytes(), b"abcdefgh")

    def test_io_failure_preserves_output_and_cleans_temporary_file(self):
        for function in ("replace", "fsync"):
            with self.subTest(function=function):
                self.out.write_bytes(b"previous")
                before = {p.name: p.read_bytes() for p in self.root.iterdir()}
                with patch.object(g.os, function, side_effect=OSError("injected failure")), self.assertRaises(OSError):
                    g.apply_patch(self.base, self.pack, self.out)
                self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir()})

    def test_permission_error_is_immediate_even_when_access_says_writable(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    self.out.write_bytes(b"preserve output")
                before = {p.name: p.read_bytes() for p in self.root.iterdir()}
                denied = PermissionError(13, "permission denied", str(self.out.parent))
                with patch.object(g.os, "access", return_value=True) as access, \
                     patch.object(g.os, "open", side_effect=denied) as create, \
                     patch.object(g.tempfile, "mkstemp", side_effect=AssertionError("must not use mkstemp")), \
                     self.assertRaises(PermissionError) as caught:
                    g.apply_patch(self.base, self.pack, self.out)
                self.assertIs(caught.exception, denied)
                create.assert_called_once()
                access.assert_not_called()
                self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir()})

    def test_eight_collisions_stop_without_touching_existing_files(self):
        tokens = [f"collision-{i}" for i in range(8)]
        for token in tokens:
            (self.root / f".{self.out.name}.{token}.tmp").write_bytes(b"belongs to another writer")
        self.out.write_bytes(b"preserve output")
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        with patch.object(g.secrets, "token_hex", side_effect=tokens) as random_name, \
             patch.object(g.os, "open", wraps=os.open) as create, \
             self.assertRaises(FileExistsError):
            g.apply_patch(self.base, self.pack, self.out)
        self.assertEqual(create.call_count, 8)
        self.assertEqual(random_name.call_count, 8)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir()})

    def test_seventh_collision_then_eighth_attempt_succeeds_atomically(self):
        tokens = [f"collision-{i}" for i in range(7)]
        for token in tokens:
            (self.root / f".{self.out.name}.{token}.tmp").write_bytes(b"keep collision file")
        self.out.write_bytes(b"previous")
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        with patch.object(g.secrets, "token_hex", side_effect=tokens + ["available"]), \
             patch.object(g.os, "open", wraps=os.open) as create:
            g.apply_patch(self.base, self.pack, self.out)
        self.assertEqual(create.call_count, 8)
        for call in create.call_args_list:
            self.assertEqual(Path(call.args[0]).parent, self.out.parent)
            self.assertTrue(call.args[1] & os.O_CREAT)
            self.assertTrue(call.args[1] & os.O_EXCL)
            self.assertEqual(call.args[2], 0o600)
        before[self.out.name] = self.expected
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir()})

    def test_permission_error_after_collision_is_not_retried(self):
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        denied = PermissionError(13, "permission denied")
        with patch.object(g.os, "open", side_effect=[FileExistsError(), denied]) as create, \
             self.assertRaises(PermissionError) as caught:
            g.apply_patch(self.base, self.pack, self.out)
        self.assertIs(caught.exception, denied)
        self.assertEqual(create.call_count, 2)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir()})

    def test_fdopen_failure_closes_descriptor_and_removes_owned_temporary_file(self):
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        with patch.object(g.os, "fdopen", side_effect=OSError("injected fdopen failure")) as wrap, \
             self.assertRaisesRegex(OSError, "fdopen failure"):
            g.apply_patch(self.base, self.pack, self.out)
        with self.assertRaises(OSError):
            os.fstat(wrap.call_args.args[0])
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir()})

    def test_base85_invalid_and_overflow(self):
        for line in (b"", b"000000", b"A~~~~~", b"A:::::", b"A00001", b"z00000", b"A000000"):
            with self.subTest(line=line), self.assertRaises(g.PatchError):
                g._decode85(line)

    def test_git_two_blocks_and_no_trailing(self):
        def block(data):
            compressed = zlib.compress(data)
            prefix = bytes([64 + len(compressed)])
            return b"literal " + str(len(data)).encode() + b"\n" + prefix + base64.b85encode(compressed, pad=True) + b"\n\n"
        raw = b"diff header\nGIT binary patch\n" + block(b"target") + block(b"base")
        path = self.root / "git.txt"
        path.write_bytes(raw)
        self.assertEqual(g._git_blocks(path), [("literal-zlib", b"target"), ("literal-zlib", b"base")])
        for bad in (raw + b"extra", raw[:-1], raw.split(b"literal 4")[0], b"bad\n" * 10,
                    raw.replace(b"literal 6", b"literal 9999999999"), raw.replace(b"literal 6", b"delta -1")):
            path.write_bytes(bad)
            with self.assertRaises(g.PatchError):
                g._git_blocks(path)


@unittest.skipUnless(shutil.which("git"), "Git needed only for build integration tests")
class BuildTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.base, self.target = self.root / "original.exe", self.root / "candidate.exe"
        self.pack, self.out = self.root / "fixture.ocxpatch", self.root / "rebuilt.exe"

    def roundtrip(self, original, desired):
        self.base.write_bytes(original)
        self.target.write_bytes(desired)
        m = g.build_patch(self.base, self.target, self.pack, "2.100.10-fixture")
        self.assertEqual(g.inspect_patch(self.pack), m)
        self.assertEqual(g.apply_patch(self.base, self.pack, self.out), m)
        self.assertEqual(self.out.read_bytes(), desired)
        self.assertEqual(self.base.read_bytes(), original)
        self.assertEqual(self.target.read_bytes(), desired)
        return m

    def test_real_git_shift_repeat_has_small_delta(self):
        original = random.Random(42).randbytes(160000)
        desired = b"new-prefix\0" + original[50000:] + original[:50000] + original[2000:12000]
        m = self.roundtrip(original, desired)
        self.assertEqual(m["encoding"], "git-delta-zlib")
        self.assertLess(self.pack.stat().st_size, len(desired) // 100)
        self.assertEqual(m["telemetryContract"], "reported-only-v1")

    def test_real_git_literals_and_empty_transitions(self):
        for original, desired in ((b"abc", b"xyz"), (b"", b"abc\0"), (b"abc\0", b"")):
            with self.subTest(original=original, desired=desired):
                self.assertEqual(self.roundtrip(original, desired)["encoding"], "literal-zlib")

    def test_identical_and_empty_inputs(self):
        for original in (b"", b"a", random.Random(9).randbytes(200000)):
            with self.subTest(length=len(original)):
                m = self.roundtrip(original, original)
                self.assertEqual(m["encoding"], "git-delta-zlib")
                self.assertLess(self.pack.stat().st_size, 1024)

    def test_actual_reverse_direction(self):
        original = random.Random(11).randbytes(50000)
        desired = b"front\0" + original[200:] + b"end"
        self.roundtrip(original, desired)
        reverse = self.root / "reverse.ocxpatch"
        g.build_patch(self.target, self.base, reverse, "2.100.10-rollback")
        g.apply_patch(self.target, reverse, self.out)
        self.assertEqual(self.out.read_bytes(), original)

    def test_build_rejects_invalid_reverse_before_publishing(self):
        self.base.write_bytes(b"abc")
        self.target.write_bytes(b"xyz")
        with patch.object(g, "_git_blocks", return_value=[("literal-zlib", b"xyz"), ("literal-zlib", b"BAD")]), \
             self.assertRaisesRegex(g.PatchError, "target SHA256"):
            g.build_patch(self.base, self.target, self.pack, "2.100.10")
        self.assertFalse(self.pack.exists())

    def test_build_preserves_inputs_alias_and_suffix_guard(self):
        self.base.write_bytes(b"abc")
        self.target.write_bytes(b"xyz")
        for output in (self.base, self.target, self.root / "wrong.zip"):
            with self.subTest(output=output), self.assertRaises(g.PatchError):
                g.build_patch(self.base, self.target, output, "2.100.10")
        alias = self.root / "alias.ocxpatch"
        os.link(self.base, alias)
        with self.assertRaises(g.PatchError):
            g.build_patch(self.base, self.target, alias, "2.100.10")
        self.assertEqual(self.base.read_bytes(), b"abc")
        self.assertEqual(self.target.read_bytes(), b"xyz")

    def test_git_failure_and_timeout_leave_old_pack(self):
        self.base.write_bytes(b"abc")
        self.target.write_bytes(b"xyz")
        self.pack.write_bytes(b"keep existing pack")
        for failure in (OSError("missing git"), g.subprocess.TimeoutExpired("git", 180)):
            with patch.object(g.subprocess, "run", side_effect=failure), self.assertRaises(g.PatchError):
                g.build_patch(self.base, self.target, self.pack, "2.100.10")
            self.assertEqual(self.pack.read_bytes(), b"keep existing pack")


if __name__ == "__main__":
    unittest.main()
