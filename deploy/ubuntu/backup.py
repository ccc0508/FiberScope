"""Local protected backup of the experiment DB, QA stores, PDFs and service settings."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile

from filelock import FileLock

DATA = Path('/var/lib/fiberscope/rag-data')
SETTINGS = Path('/etc/fiberscope')
BACKUPS = Path('/var/backups/fiberscope')
SQLITE_SUFFIXES = {'.sqlite3', '.sqlite', '.db'}
O_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
O_BINARY = getattr(os, 'O_BINARY', 0)


def _ensure_not_symlink(path: Path, label: str = 'path'):
    if path.is_symlink():
        raise RuntimeError(f'Unexpected symlink in {label}: {path}')


def _ensure_ancestors_not_symlink(path: Path, root: Path, label: str):
    current = path
    while True:
        _ensure_not_symlink(current, label)
        if current == root:
            break
        parent = current.parent
        if parent == current:
            break
        current = parent


def walk_regular_tree(root: Path, *, label: str):
    """Walk root without following symlinks; reject any symlinked dir or file."""
    _ensure_not_symlink(root, label)
    root_stat = os.lstat(root)
    if not stat.S_ISDIR(root_stat.st_mode):
        raise RuntimeError(f'Expected directory for {label}: {root}')
    dirs = []
    files = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        dirnames.sort()
        filenames.sort()
        for name in dirnames:
            entry = current / name
            st = os.lstat(entry)
            if stat.S_ISLNK(st.st_mode):
                raise RuntimeError(f'Unexpected symlink in {label}: {entry}')
            if not stat.S_ISDIR(st.st_mode):
                raise RuntimeError(f'Unexpected non-directory in {label}: {entry}')
            dirs.append(entry)
        for name in filenames:
            entry = current / name
            st = os.lstat(entry)
            if stat.S_ISLNK(st.st_mode):
                raise RuntimeError(f'Unexpected symlink in {label}: {entry}')
            if not stat.S_ISREG(st.st_mode):
                raise RuntimeError(f'Unexpected non-regular file in {label}: {entry}')
            files.append(entry)
    return dirs, files


# Discover new history, trace and versioned index databases as well.
def sqlite_files(data_dir=None):
    root = Path(data_dir) if data_dir is not None else DATA
    _, files = walk_regular_tree(root, label='rag-data')
    return sorted(p.relative_to(root).as_posix() for p in files if p.suffix in SQLITE_SUFFIXES)


def copy_regular_file(source: Path, destination: Path, *, root: Path | None = None, label: str = 'backup source'):
    if root is not None:
        _ensure_ancestors_not_symlink(source, root, label)
    else:
        _ensure_not_symlink(source, label)
    fd = os.open(source, os.O_RDONLY | O_NOFOLLOW | O_BINARY)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError(f'Unexpected non-regular file in {label}: {source}')
        destination.parent.mkdir(parents=True, exist_ok=True)
        with os.fdopen(fd, 'rb') as src_handle:
            fd = -1
            with destination.open('wb') as dst_handle:
                shutil.copyfileobj(src_handle, dst_handle)
        try:
            os.utime(destination, ns=(st.st_atime_ns, st.st_mtime_ns))
        except OSError:
            pass
    finally:
        if fd >= 0:
            os.close(fd)


def _privileged_drop_kwargs(pw):
    """Build native kernel privilege-drop kwargs (setgroups/setgid/setuid) without PAM/runuser."""
    env = {
        key: value for key, value in os.environ.items()
        if key in {'PATH', 'LANG', 'LC_ALL', 'LC_CTYPE', 'TZ', 'TMPDIR'}
    }
    env.setdefault('PATH', '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin')
    env['HOME'] = pw.pw_dir
    env['USER'] = pw.pw_name
    env['LOGNAME'] = pw.pw_name
    extra_groups = os.getgrouplist(pw.pw_name, pw.pw_gid) if hasattr(os, 'getgrouplist') else []
    return dict(
        user=pw.pw_uid,
        group=pw.pw_gid,
        extra_groups=extra_groups,
        cwd='/',
        env=env,
    )


def backup_sqlite_file(source: Path, destination: Path, *, data_dir: Path):
    _ensure_ancestors_not_symlink(source, data_dir, 'rag-data')
    fd = os.open(source, os.O_RDONLY | O_NOFOLLOW | O_BINARY)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError(f'Unexpected non-regular SQLite file: {source}')
    finally:
        os.close(fd)
    resolved_root = data_dir.resolve()
    resolved_source = source.resolve()
    if not resolved_source.is_relative_to(resolved_root):
        raise RuntimeError(f'SQLite path escapes data root: {source}')
    destination.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(resolved_source.as_uri() + '?mode=ro', uri=True, timeout=30)) as original:
        original.execute('PRAGMA busy_timeout=30000')
        with closing(sqlite3.connect(destination, timeout=30)) as target:
            original.backup(target)
            if target.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise RuntimeError(f'SQLite backup integrity failed: {source.name}')


def _sync_lock_ownership(lock_path: Path, dir_stat):
    """Ensure .import.lock is not left owned by root:root 0600 inside a non-root data dir."""
    if os.name != 'posix' or os.geteuid() != 0 or dir_stat.st_uid == 0:
        return
    if not lock_path.exists() and not lock_path.is_symlink():
        return
    _ensure_not_symlink(lock_path, 'rag-data')
    fd = os.open(lock_path, os.O_RDONLY | O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError(f'Unexpected non-regular lock file: {lock_path}')
        if st.st_nlink != 1:
            raise RuntimeError(f'Unexpected hardlinked lock file: {lock_path}')
        if st.st_uid == 0:
            os.fchown(fd, dir_stat.st_uid, dir_stat.st_gid)
            os.fchmod(fd, 0o640)
    finally:
        os.close(fd)


@contextmanager
def acquire_import_lock(data_dir: Path):
    _ensure_not_symlink(data_dir, 'rag-data')
    dir_stat = os.lstat(data_dir)
    if not stat.S_ISDIR(dir_stat.st_mode):
        raise RuntimeError(f'Expected directory for rag-data: {data_dir}')
    lock_path = data_dir / '.import.lock'
    _ensure_not_symlink(lock_path, 'rag-data')
    flags = os.O_CREAT | os.O_RDWR | O_NOFOLLOW | O_BINARY
    fd = os.open(lock_path, flags, 0o640)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError(f'Unexpected non-regular lock file: {lock_path}')
        if os.name == 'posix' and os.geteuid() == 0 and dir_stat.st_uid != 0 and st.st_uid == 0:
            if st.st_nlink != 1:
                raise RuntimeError(f'Unexpected hardlinked lock file: {lock_path}')
            os.fchown(fd, dir_stat.st_uid, dir_stat.st_gid)
            os.fchmod(fd, 0o640)
    finally:
        os.close(fd)
    with FileLock(str(lock_path), timeout=30):
        yield


def stage_rag_data_stream(data_dir: Path, output_stream):
    with acquire_import_lock(data_dir):
        with tempfile.TemporaryDirectory(prefix='fiberscope-rag-') as temporary:
            target_root = Path(temporary) / 'rag-data'
            target_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            dirs, files = walk_regular_tree(data_dir, label='rag-data')
            for directory in dirs:
                (target_root / directory.relative_to(data_dir)).mkdir(parents=True, exist_ok=True)
            databases = set(sqlite_files(data_dir))
            for source in files:
                relative = source.relative_to(data_dir)
                if relative.as_posix() in databases or source.name.endswith(('-wal', '-shm', '.lock')):
                    continue
                copy_regular_file(source, target_root / relative, root=data_dir, label='rag-data')
            for relative in sorted(databases):
                backup_sqlite_file(data_dir / relative, target_root / relative, data_dir=data_dir)
            with tarfile.open(fileobj=output_stream, mode='w|') as archive:
                archive.add(target_root, arcname='rag-data')


def collect_rag_data_tar(data_dir: Path, tar_path: Path):
    _ensure_not_symlink(data_dir, 'rag-data')
    dir_stat = os.lstat(data_dir)
    if not stat.S_ISDIR(dir_stat.st_mode):
        raise RuntimeError(f'Expected directory for rag-data: {data_dir}')
    if os.name == 'posix' and os.geteuid() == 0 and dir_stat.st_uid != 0:
        import pwd

        pw = pwd.getpwuid(dir_stat.st_uid)
        _sync_lock_ownership(data_dir / '.import.lock', dir_stat)
        with tar_path.open('wb') as handle:
            result = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), '--stage-rag-data', str(data_dir)],
                stdout=handle,
                stderr=subprocess.PIPE,
                **_privileged_drop_kwargs(pw),
            )
        if result.returncode:
            stderr = (result.stderr or b'').decode('utf-8', errors='replace').strip()
            if stderr:
                sys.stderr.write(f'rag-data staging stderr:\n{stderr}\n')
                sys.stderr.flush()
            excerpt = stderr[:4000]
            suffix = f': {excerpt}' if excerpt else ''
            raise RuntimeError(f'RAG data backup failed (exit {result.returncode}){suffix}')
        return
    with tar_path.open('wb') as handle:
        stage_rag_data_stream(data_dir, handle)


def copy_validated_tar_members(source_tar: Path, destination_archive: tarfile.TarFile, *, expected_prefix: str):
    with tarfile.open(source_tar, 'r:') as source_archive:
        for member in source_archive.getmembers():
            raw_name = member.name
            if raw_name.startswith('/') or '\\' in raw_name or '..' in Path(raw_name).parts:
                raise RuntimeError(f'Unexpected archive member path: {raw_name}')
            normalized = raw_name
            while normalized.startswith('./'):
                normalized = normalized[2:]
            parts = Path(normalized).parts
            if not parts or parts[0] != expected_prefix or '..' in parts:
                raise RuntimeError(f'Unexpected archive member path: {raw_name}')
            if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                raise RuntimeError(f'Unexpected archive member type: {member.name}')
            if member.isfile():
                extracted = source_archive.extractfile(member)
                if extracted is None:
                    raise RuntimeError(f'Unable to read archive member: {member.name}')
                with closing(extracted):
                    destination_archive.addfile(member, extracted)
            else:
                destination_archive.addfile(member)


def copy_settings_tree(settings_dir: Path, destination: Path):
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    dirs, files = walk_regular_tree(settings_dir, label='settings')
    for directory in dirs:
        (destination / directory.relative_to(settings_dir)).mkdir(parents=True, exist_ok=True)
    for source in files:
        copy_regular_file(source, destination / source.relative_to(settings_dir), root=settings_dir, label='settings')


def run_pg_command(arguments, destination: Path):
    drop_kwargs = {}
    if os.name == 'posix' and os.geteuid() == 0:
        import pwd

        drop_kwargs = _privileged_drop_kwargs(pwd.getpwnam('postgres'))
    with destination.open('xb') as handle:
        result = subprocess.run(
            arguments,
            stdout=handle,
            stderr=subprocess.PIPE,
            **drop_kwargs,
        )
    if result.returncode:
        stderr = (result.stderr or b'').decode('utf-8', errors='replace').strip()
        if stderr:
            sys.stderr.write(f'{arguments[0]} stderr:\n{stderr}\n')
            sys.stderr.flush()
        excerpt = stderr[:4000]
        suffix = f': {excerpt}' if excerpt else ''
        raise RuntimeError(f'Database backup failed ({arguments[0]} exited {result.returncode}){suffix}')


def sha(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 2 and args[0] == '--stage-rag-data':
        os.umask(0o027)
        stage_rag_data_stream(Path(args[1]), sys.stdout.buffer)
        return
    if args:
        raise SystemExit(f'Unsupported arguments: {args}')

    os.umask(0o077)
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    output = BACKUPS / stamp
    staging = Path(tempfile.mkdtemp(prefix=f'.tmp-{stamp}-', dir=BACKUPS))
    try:
        try:
            os.chmod(staging, 0o700)
        except OSError:
            pass
        for arguments, name in [(['pg_dump', '-Fc', 'plant_fiber_db'], 'database.dump'),
                                (['pg_dumpall', '--roles-only'], 'roles.sql')]:
            run_pg_command(arguments, staging / name)
        with tempfile.TemporaryDirectory(prefix='staging-', dir=staging) as temporary:
            working = Path(temporary)
            rag_tar = working / 'rag-data.tar'
            collect_rag_data_tar(DATA, rag_tar)
            settings_copy = working / 'settings'
            copy_settings_tree(SETTINGS, settings_copy)
            with tarfile.open(staging / 'records-and-settings.tar.gz', 'w:gz') as archive:
                copy_validated_tar_members(rag_tar, archive, expected_prefix='rag-data')
                archive.add(settings_copy, arcname='settings')
        manifest = {
            'created_at': datetime.now(timezone.utc).isoformat(),
            'scope': 'PostgreSQL, roles, SQLite stores, PDFs, vectors, checkpoints and private service settings',
            'files': {p.name: sha(p) for p in sorted(staging.iterdir()) if p.is_file()},
        }
        (staging / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
        if output.exists() or output.is_symlink():
            raise FileExistsError(f'Backup target already exists: {output}')
        os.rename(staging, output)
        staging = None
    finally:
        if staging is not None and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    # Prune only complete snapshots created by this tool, within the fixed backup root.
    completed = sorted(p for p in BACKUPS.iterdir() if p.is_dir() and not p.is_symlink() and len(p.name) == 16
                       and p.name.endswith('Z') and (p / 'manifest.json').is_file())
    for old in completed[:-14]:
        if old.resolve().parent != BACKUPS.resolve():
            raise RuntimeError('Backup path escapes root')
        shutil.rmtree(old)
    print(json.dumps({'backup': str(output), 'checksums': 'saved', 'retention': 14}))


if __name__ == '__main__':
    main()
