"""Validate a PostgreSQL backup and stage only its expected regular files."""

import gzip
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from typing import Iterable, List, Optional, Set

UPLOAD_REFERENCE_COLUMNS: dict[str, tuple[str, ...]] = {
    "messages": ("attachment_path",),
    "student_exam_results": ("report_card_file_path",),
    "historical_exam_results": ("report_card_file_path",),
    "practice_exam_booklets": ("pdf_file_path",),
    "practice_exams": ("solution_pdf_path",),
}

_COPY_HEADER_RE = re.compile(
    r'^COPY\s+(?:"?([A-Za-z_][A-Za-z0-9_]*)"?\.)?"?([A-Za-z_][A-Za-z0-9_]*)"?\s*\(([^)]+)\)\s+FROM\s+stdin;\s*$',
    re.IGNORECASE,
)


def _unescape_copy_field(raw: str) -> Optional[str]:
    if raw == r"\N":
        return None
    out: List[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == "\\":
                out.append("\\")
                i += 2
                continue
            if nxt == "t":
                out.append("\t")
                i += 2
                continue
            if nxt == "n":
                out.append("\n")
                i += 2
                continue
            if nxt == "r":
                out.append("\r")
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def extract_referenced_upload_paths_from_sql(sql_stream: Iterable[str]) -> Set[str]:
    """Extract normalized upload-relative file paths from pg_restore --data-only SQL COPY blocks."""
    referenced: Set[str] = set()
    active_col_indices: Optional[List[int]] = None

    for raw_line in sql_stream:
        line = raw_line.rstrip("\r\n")
        if active_col_indices is None:
            match = _COPY_HEADER_RE.match(line)
            if not match:
                continue
            schema = (match.group(1) or "public").strip().lower()
            table = match.group(2).strip().lower()
            if schema != "public" or table not in UPLOAD_REFERENCE_COLUMNS:
                continue
            cols = [c.strip().strip('"').lower() for c in match.group(3).split(",")]
            wanted = set(UPLOAD_REFERENCE_COLUMNS[table])
            indices = [idx for idx, col in enumerate(cols) if col in wanted]
            if indices:
                active_col_indices = indices
            continue

        if line == r"\.":
            active_col_indices = None
            continue

        fields = line.split("\t")
        for idx in active_col_indices:
            if idx < len(fields):
                val = _unescape_copy_field(fields[idx])
                if val:
                    rel = val.strip().replace("\\", "/").lstrip("/")
                    if rel:
                        referenced.add(rel)

    return referenced


def extract_referenced_upload_paths_from_dump(
    dump_path: Path,
    *,
    pg_restore_bin: Optional[str] = None,
) -> Set[str]:
    """Stream COPY data from a custom-format pg_dump file and return referenced upload paths."""
    resolved_bin = pg_restore_bin or shutil.which("pg_restore")
    if not resolved_bin:
        root = Path(__file__).resolve().parents[1]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from app.core.db_runtime import select_pg_tool_for_server

        resolved_bin, _, err = select_pg_tool_for_server("pg_restore", None)
        if err or not resolved_bin:
            raise RuntimeError(err or "pg_restore client tool is required.")

    proc = subprocess.Popen(
        [resolved_bin, "--data-only", "--file=-", str(dump_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.stdout is not None and proc.stderr is not None
    try:
        referenced = extract_referenced_upload_paths_from_sql(proc.stdout)
    finally:
        stderr_out = proc.stderr.read()
        rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"pg_restore --data-only failed (exit {rc}): {stderr_out.strip()}")
    return referenced


def check_upload_paths_in_archive(uploads_tar_path: Path, referenced_paths: Iterable[str]) -> List[str]:
    """Return sorted relative paths referenced by DB rows that are missing from uploads.tar.gz."""
    archived_files: Set[str] = set()
    with tarfile.open(uploads_tar_path, "r:gz") as archive:
        for member in archive:
            if member.isfile():
                archived_files.add(member.name.removeprefix("./"))
    missing: List[str] = []
    for raw_rel in sorted({p.strip().replace("\\", "/").lstrip("/") for p in referenced_paths if p and p.strip()}):
        expected_member = raw_rel if raw_rel.startswith("uploads/") else f"uploads/{raw_rel}"
        if expected_member not in archived_files:
            missing.append(raw_rel)
    return missing


def verify_dump_uploads_consistency(
    dump_path: Path,
    uploads_tar_path: Path,
    *,
    pg_restore_bin: Optional[str] = None,
) -> List[str]:
    """Verify every upload path referenced in `db.dump` is stored as a regular file in `uploads.tar.gz`."""
    referenced = extract_referenced_upload_paths_from_dump(dump_path, pg_restore_bin=pg_restore_bin)
    return check_upload_paths_in_archive(uploads_tar_path, referenced)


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
    if len(sys.argv) >= 2 and sys.argv[1] == "--extract-paths-sql-stdin":
        for rel_path in sorted(extract_referenced_upload_paths_from_sql(sys.stdin)):
            print(rel_path)
    elif len(sys.argv) >= 2 and sys.argv[1] == "--extract-paths-stdin":
        fd, tmp_name = tempfile.mkstemp(prefix="valhalla_verify_", suffix=".dump")
        tmp_dump = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as dst:
                shutil.copyfileobj(sys.stdin.buffer, dst)
            for rel_path in sorted(extract_referenced_upload_paths_from_dump(tmp_dump)):
                print(rel_path)
        finally:
            if tmp_dump.exists():
                try:
                    tmp_dump.unlink()
                except OSError:
                    pass
    elif len(sys.argv) >= 4 and sys.argv[1] == "--check-paths":
        uploads_archive = Path(sys.argv[2])
        refs_file = Path(sys.argv[3])
        refs = [line.strip() for line in refs_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        missing_files = check_upload_paths_in_archive(uploads_archive, refs)
        if missing_files:
            print(
                f"Backup consistency check failed: {len(missing_files)} referenced upload file(s) missing from archive: "
                + ", ".join(missing_files[:10]),
                file=sys.stderr,
            )
            sys.exit(2)
    elif len(sys.argv) >= 4 and sys.argv[1] == "--check-consistency":
        dump_arg = Path(sys.argv[2])
        uploads_arg = Path(sys.argv[3])
        pg_bin_arg = sys.argv[4] if len(sys.argv) >= 5 else None
        missing_files = verify_dump_uploads_consistency(dump_arg, uploads_arg, pg_restore_bin=pg_bin_arg)
        if missing_files:
            print(
                f"Backup consistency check failed: {len(missing_files)} referenced upload file(s) missing from archive: "
                + ", ".join(missing_files[:10]),
                file=sys.stderr,
            )
            sys.exit(2)
    else:
        try:
            verify_bundle(Path(sys.argv[1]), Path(sys.argv[2]))
        except (OSError, EOFError, tarfile.TarError, KeyError, ValueError):
            sys.exit("Backup validation failed. Check the bundle contents, checksums and uploads archive.")
