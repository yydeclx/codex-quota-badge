"""Build the small Mac release from the tested, sanitized portable staging tree."""
from pathlib import Path
import stat
import sys
import zipfile

ROOT = Path(__file__).resolve().parent
if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(ROOT))

from mac_setup import MAC_TESTS, PROGRAM, validate_files
from version import PLUGIN_VERSION


def package(stage, archive):
    validate_files(stage)
    validate_files(ROOT, MAC_TESTS)
    if archive.name != f"codex-quota-badge-{PLUGIN_VERSION}-macos.zip":
        raise ValueError("Mac package version mismatch")
    with zipfile.ZipFile(archive, "x") as bundle:
        for name in PROGRAM + ("sidebar-config.json",) + MAC_TESTS:
            source = (ROOT if name in MAC_TESTS else stage) / name
            item = zipfile.ZipInfo(archive.stem+"/"+name)
            item.create_system = 3
            item.external_attr = (stat.S_IFREG | (0o755 if name.endswith(".sh") else 0o644)) << 16
            bundle.writestr(item, source.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
    with zipfile.ZipFile(archive) as bundle:
        if bundle.testzip() is not None:
            raise ValueError("Broken macOS release archive")


if __name__ == "__main__":
    package(Path(sys.argv[1]), Path(sys.argv[2]))
