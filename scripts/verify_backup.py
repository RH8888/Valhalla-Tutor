"""Validate a PostgreSQL backup and stage only its expected regular files."""

import gzip
import hashlib
import shutil
import sys
import tarfile
from pathlib import Path, PurePosixPath


def verify_bundle(bundle: Path, destination: Path) -> None:
    required = {"db.dump", "uploads.tar.gz", "metadata.txt"}
    expected = required | {"SHA256SUMS"}
    destination.mkdir(mode=0o700)
    with tarfile.open(bundle, "r:gz") as archive:
        for member in archive:
            if member.isdir() and member.name == ".":
                continue
            name = member.name.removeprefix("./")
            if name not in expected or not member.isfile():
                raise ValueError("Unexpected or duplicate archive member")
            expected.remove(name)
            with archive.extractfile(member) as source, (destination / name).open("xb") as target:
                shutil.copyfileobj(source, target)
    if expected:
        raise ValueError("Incomplete bundle")

    with (destination / "SHA256SUMS").open(encoding="ascii") as manifest:
        for line in manifest:
            digest, name = line.split()
            required.remove(name)
            with (destination / name).open("rb") as source:
                if digest != hashlib.file_digest(source, "sha256").hexdigest():
                    raise ValueError("Checksum mismatch")
    if required:
        raise ValueError("Incomplete checksum manifest")

    uploads = destination / "uploads.tar.gz"
    entries = {}
    with gzip.open(uploads, "rb") as stream, tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            path = PurePosixPath(member.name)
            if (
                not path.parts or path.parts[0] != "uploads" or ".." in path.parts
                or path in entries or not (member.isfile() or member.isdir())
            ):
                raise ValueError("Invalid upload entry")
            entries[path] = member.isdir()
        # Tar iteration ends at the tar end marker. Read through the gzip trailer.
        while stream.read(1024 * 1024):
            pass
    if not entries.get(PurePosixPath("uploads")):
        raise ValueError("Missing uploads directory")
    for path in entries:
        if any(entries.get(parent) is False for parent in path.parents):
            raise ValueError("Upload file used as a directory")


if __name__ == "__main__":
    try:
        verify_bundle(Path(sys.argv[1]), Path(sys.argv[2]))
    except (OSError, EOFError, tarfile.TarError, KeyError, ValueError):
        sys.exit("Backup validation failed. Check the bundle contents, checksums and uploads archive.")
