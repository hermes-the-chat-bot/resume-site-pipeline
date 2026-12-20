"""Guarded static-site release verifier, installer, recovery and manual undo.

Standard library only. All roots are explicit; there are no default paths,
test-bypass flags or production network calls during tests.
"""
import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import secrets
import stat
import subprocess
from urllib.parse import urlsplit
import sys
import time
from contextlib import contextmanager
from pathlib import Path

BASELINE_FILES = (
    'Cameron-Todd-Fox-Resume.pdf', 'apple-touch-icon.png', 'favicon.svg',
    'index.html', 'og.png', 'robots.txt', 'site.js', 'sitemap.xml', 'theme.js',
)
CANDIDATE_FILES = tuple(sorted(BASELINE_FILES + ('enhancements.js',)))
MAX_FILE_SIZE = 8 * 1024 * 1024
MAX_ARCHIVE_SIZE = 32 * 1024 * 1024
MAX_MANIFEST_SIZE = 256 * 1024
MAX_UPDATER_SIZE = 2 * 1024 * 1024
MAX_EVIDENCE_SIZE = 2 * 1024 * 1024
MAX_FILES = 64
MAX_TAR_MEMBERS = 64
HEX64 = re.compile(r'^[0-9a-f]{64}$')
HEX40 = re.compile(r'^[0-9a-f]{40}$')
SAFE_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$')
SAFE_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$')
TEMP_PREFIX = '.cameron-tmp-'
RELEASE_KEYS = {
    'version', 'files', 'archive_sha256', 'revision',
    'previous_manifest_sha256', 'updater_sha256', 'content_sha256',
    'evidence_sha256', 'sources',
}
BASELINE_KEYS = {'version', 'files', 'archive_sha256'}


class Refused(Exception):
    code = 3


class Drift(ValueError):
    pass


class RecoveryFailed(Exception):
    pass


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode()


def _manifest_digest(manifest):
    return _sha(_canon(manifest))


def _is_hex(value, regex):
    return isinstance(value, str) and regex.fullmatch(value) is not None


def _no_duplicates(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f'duplicate JSON key: {key}')
        out[key] = value
    return out


def _reject_constant(value):
    raise ValueError(f'non-finite JSON number: {value}')


def _load_json(data, label):
    if len(data) > MAX_MANIFEST_SIZE:
        raise ValueError(f'{label} too large')
    try:
        text = data.decode('utf-8')
        obj = json.loads(
            text, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f'{label}: malformed JSON') from exc
    if not isinstance(obj, dict):
        raise ValueError(f'{label}: top level must be an object')
    return obj


def _read_regular(path, limit=MAX_FILE_SIZE):
    path = Path(path)
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ValueError(f'cannot open regular file: {path}') from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ValueError(f'not a standalone regular file: {path}')
        if st.st_size > limit:
            raise ValueError(f'file too large: {path}')
        chunks = []
        remaining = limit + 1
        while True:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
            if remaining <= 0:
                raise ValueError(f'file grew beyond limit: {path}')
        data = b''.join(chunks)
        if len(data) > limit:
            raise ValueError(f'file too large: {path}')
        return data
    finally:
        os.close(fd)


def _validate_files_map(files, expected_names):
    if not isinstance(files, dict) or len(files) > MAX_FILES:
        raise ValueError('files map malformed')
    if set(files) != set(expected_names):
        raise ValueError('files map has missing or unexpected entries')
    for name, info in files.items():
        if not isinstance(name, str) or not SAFE_NAME.fullmatch(name):
            raise ValueError(f'unsafe file name: {name!r}')
        if not isinstance(info, dict) or set(info) != {'size', 'sha256'}:
            raise ValueError(f'file metadata malformed: {name}')
        size = info['size']
        if isinstance(size, bool) or not isinstance(size, int) or not (0 <= size <= MAX_FILE_SIZE):
            raise ValueError(f'file size invalid: {name}')
        if not _is_hex(info['sha256'], HEX64):
            raise ValueError(f'file digest invalid: {name}')


def _validate_manifest(manifest, *, candidate):
    if not isinstance(manifest, dict):
        raise ValueError('manifest must be an object')
    expected_keys = RELEASE_KEYS if candidate else BASELINE_KEYS
    if set(manifest) != expected_keys:
        raise ValueError('manifest fields do not match the sealed schema')
    version = manifest['version']
    if isinstance(version, bool) or not isinstance(version, int):
        raise ValueError('manifest version invalid')
    if candidate:
        if version not in (1, 2):
            raise ValueError('candidate manifest version invalid')
    elif version != 1:
        raise ValueError('baseline manifest version must be 1')
    _validate_files_map(manifest['files'], CANDIDATE_FILES if candidate else BASELINE_FILES)
    if not _is_hex(manifest['archive_sha256'], HEX64):
        raise ValueError('archive_sha256 invalid')
    if candidate:
        if not _is_hex(manifest['revision'], HEX40):
            raise ValueError('revision must be 40 lowercase hex')
        for field in ('previous_manifest_sha256', 'updater_sha256',
                      'content_sha256', 'evidence_sha256'):
            if not _is_hex(manifest[field], HEX64):
                raise ValueError(f'{field} invalid')
        sources = manifest['sources']
        if not isinstance(sources, dict) or set(sources) != {'resume', 'portfolio'}:
            raise ValueError('sources must map resume and portfolio')
        for key, value in sources.items():
            if not _is_hex(value, HEX64):
                raise ValueError(f'source digest invalid: {key}')
    return manifest


def _parse_octal(field, label):
    raw = field.rstrip(b'\x00 ').lstrip(b' ')
    if not raw or any(c not in b'01234567' for c in raw):
        raise ValueError(f'tar {label} field invalid')
    return int(raw, 8)


def _parse_tar(data, manifest):
    """Validate a plain Python USTAR archive of flat regular files."""
    if len(data) > MAX_ARCHIVE_SIZE:
        raise ValueError('archive too large')
    if len(data) < 1024 or len(data) % 512:
        raise ValueError('archive is not a whole number of 512-byte blocks')
    zero = b'\x00' * 512
    offset = 0
    entries = {}
    names = []
    while offset < len(data):
        block = data[offset:offset + 512]
        if block == zero:
            remaining = data[offset:]
            if len(remaining) < 1024 or any(remaining):
                raise ValueError('tar terminator or trailing bytes invalid')
            offset = len(data)
            break
        if len(block) != 512:
            raise ValueError('truncated tar header')
        # checksum
        stored = _parse_octal(block[148:156], 'checksum')
        unsigned = sum(block[:148]) + 8 * 32 + sum(block[156:])
        if stored != unsigned:
            raise ValueError('tar header checksum mismatch')
        name_field = block[:100]
        name_bytes = name_field.split(b'\x00', 1)[0]
        try:
            name = name_bytes.decode('ascii')
        except UnicodeDecodeError as exc:
            raise ValueError('tar name must be ASCII') from exc
        if not name or not SAFE_NAME.fullmatch(name):
            raise ValueError(f'unsafe or non-flat tar entry: {name!r}')
        if (block[257:263] != b'ustar\x00' or block[263:265] != b'00'):
            raise ValueError('archive is not USTAR format')
        if block[156:157] != b'0':
            raise ValueError(f'tar entry is not a regular file: {name}')
        if _parse_octal(block[100:108], 'mode') != 0o644:
            raise ValueError(f'tar entry mode is not 644: {name}')
        if _parse_octal(block[108:116], 'uid') != 0:
            raise ValueError(f'tar entry uid is not 0: {name}')
        if _parse_octal(block[116:124], 'gid') != 0:
            raise ValueError(f'tar entry gid is not 0: {name}')
        if _parse_octal(block[136:148], 'mtime') != 0:
            raise ValueError(f'tar entry mtime is not 0: {name}')
        size = _parse_octal(block[124:136], 'size')
        if size > MAX_FILE_SIZE:
            raise ValueError(f'tar entry too large: {name}')
        if any(block[157:257]) or any(block[345:500]):
            raise ValueError(f'tar link or prefix fields not empty: {name}')
        if any(block[265:297]) or any(block[297:329]):
            raise ValueError(f'tar uname/gname not empty: {name}')
        for field, label in ((block[329:337], 'devmajor'), (block[337:345], 'devminor')):
            if field.strip(b'\x00 ') and _parse_octal(field, label) != 0:
                raise ValueError(f'tar {label} not zero: {name}')
        if name in entries:
            raise ValueError(f'duplicate tar entry: {name}')
        if names and name <= names[-1]:
            raise ValueError('tar entries are not strictly sorted by name')
        if name not in manifest['files']:
            raise ValueError(f'tar entry not listed in manifest: {name}')
        expected = manifest['files'][name]
        if expected['size'] != size:
            raise ValueError(f'tar entry size differs from manifest: {name}')
        start = offset + 512
        padded = ((size + 511) // 512) * 512
        if start + padded > len(data):
            raise ValueError(f'truncated tar entry: {name}')
        payload = data[start:start + size]
        if any(data[start + size:start + padded]):
            raise ValueError(f'non-zero tar padding: {name}')
        if _sha(payload) != expected['sha256']:
            raise ValueError(f'tar entry digest differs from manifest: {name}')
        entries[name] = payload
        names.append(name)
        offset = start + padded
    if offset != len(data):
        raise ValueError('archive missing terminator')
    if tuple(names) != tuple(sorted(manifest['files'])):
        raise ValueError('archive entries do not match manifest file set')
    return entries


def verify_bundle(bundle: Path, digest: str):
    """Verify a sealed bundle directory and return its validated bytes.

    Raises ValueError (or OSError) on any invalid, missing or mismatched input.
    """
    if not _is_hex(digest, HEX64):
        raise ValueError('release digest must be 64 lowercase hex')
    bundle = Path(bundle)
    if not bundle.exists() or bundle.is_symlink() or not bundle.is_dir():
        raise ValueError('bundle must be an existing non-symlink directory')
    allowed_top = {'release.json', 'previous.json', 'update.py', 'site.tar',
                   'public', 'evidence.json'}
    present = {p.name for p in bundle.iterdir()}
    if not {'release.json', 'previous.json', 'update.py', 'site.tar'} <= present:
        raise ValueError('bundle is missing required files')
    if not present <= allowed_top:
        raise ValueError('bundle contains unexpected entries')

    release_bytes = _read_regular(bundle / 'release.json', MAX_MANIFEST_SIZE)
    if _sha(release_bytes) != digest:
        raise ValueError('release.json digest does not match supplied digest')
    manifest = _validate_manifest(
        _load_json(release_bytes, 'release.json'), candidate=True
    )

    previous_bytes = _read_regular(bundle / 'previous.json', MAX_MANIFEST_SIZE)
    if _sha(previous_bytes) != manifest['previous_manifest_sha256']:
        raise ValueError('previous.json digest mismatch')
    previous = _validate_manifest(
        _load_json(previous_bytes, 'previous.json'), candidate=False
    )

    updater_bytes = _read_regular(bundle / 'update.py', MAX_UPDATER_SIZE)
    if _sha(updater_bytes) != manifest['updater_sha256']:
        raise ValueError('update.py digest mismatch')

    archive_bytes = _read_regular(bundle / 'site.tar', MAX_ARCHIVE_SIZE)
    if _sha(archive_bytes) != manifest['archive_sha256']:
        raise ValueError('site.tar digest mismatch')
    files = _parse_tar(archive_bytes, manifest)

    ev_path = bundle / 'evidence.json'
    if ev_path.exists() or ev_path.is_symlink():
        ev_bytes = _read_regular(ev_path, MAX_EVIDENCE_SIZE)
        if _sha(ev_bytes) != manifest['evidence_sha256']:
            raise ValueError('evidence.json digest mismatch')
    pub = bundle / 'public'
    if pub.exists() or pub.is_symlink():
        if pub.is_symlink() or not pub.is_dir():
            raise ValueError('public must be a non-symlink directory')
        pub_names = {p.name for p in pub.iterdir()}
        if pub_names != set(files):
            raise ValueError('public directory does not match archive file set')
        for name, expected_bytes in files.items():
            actual = _read_regular(pub / name, MAX_FILE_SIZE)
            if actual != expected_bytes:
                raise ValueError(f'public/{name} differs from archive bytes')
    return {
        'manifest': manifest,
        'previous': previous,
        'release_bytes': release_bytes,
        'previous_bytes': previous_bytes,
        'updater_bytes': updater_bytes,
        'archive_bytes': archive_bytes,
        'files': files,
    }


# --------------------------------------------------------------------------
# Filesystem primitives

def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_new_file(path, data, mode):
    path = Path(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags, mode)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError('short write')
            view = view[written:]
        os.fchmod(fd, mode)
        os.fsync(fd)
    finally:
        os.close(fd)


def _lexists(path):
    return os.path.lexists(path)


def _resolve_abs(path, label):
    p = Path(path)
    if not os.path.isabs(str(p)):
        raise Refused(f'{label} path must be absolute')
    if p != p.resolve(strict=False):
        raise Refused(f'{label} must not contain links or parent segments')
    return p


def _overlaps(a, b):
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def _validate_layout(site, stage, backup, pending, lock, bundle):
    site_r = _resolve_abs(site, 'site')
    stage_r = _resolve_abs(stage, 'stage')
    backup_r = _resolve_abs(backup, 'backup')
    pending_r = _resolve_abs(pending, 'pending')
    lock_r = _resolve_abs(lock, 'lock')
    paths = [site_r, stage_r, backup_r, pending_r, lock_r, _resolve_abs(bundle, 'bundle')]
    for i, a in enumerate(paths):
        for b in paths[i + 1:]:
            if _overlaps(a, b):
                raise Refused(f'paths must be disjoint: {a} and {b}')

    if _lexists(site_r):
        st = os.lstat(site_r)
        if not stat.S_ISDIR(st.st_mode):
            raise Refused('site must be a real directory')
    else:
        raise Refused('site directory missing')

    for label, root in (('stage', stage_r), ('backup', backup_r)):
        if _lexists(root):
            st = os.lstat(root)
            if not stat.S_ISDIR(st.st_mode):
                raise Refused(f'{label} must be a real directory')
        else:
            try:
                os.mkdir(root, 0o700)
                _fsync_dir(root.parent)
            except OSError as exc:
                raise Refused(f'cannot create {label} directory') from exc

    if os.stat(site_r).st_dev != os.stat(stage_r).st_dev:
        raise Refused('stage and site must be on the same filesystem')

    if _lexists(pending_r):
        st = os.lstat(pending_r)
        if not stat.S_ISREG(st.st_mode):
            raise Refused('pending must be a regular file path')
    if not pending_r.parent.is_dir() or pending_r.parent.is_symlink():
        raise Refused('pending parent must be a real directory')
    if not lock_r.parent.is_dir() or lock_r.parent.is_symlink():
        raise Refused('lock parent must be a real directory')
    return site_r, stage_r, backup_r, pending_r, lock_r


@contextmanager
def _locked(lock_path):
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise Refused('cannot open lock file') from exc
    try:
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise Refused('invalid lock')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise Refused('another update is running') from exc
        try:
            yield fd
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                pass
    finally:
        os.close(fd)


def _scan_site_exact(site, manifest):
    """Return contents map if site contains exactly the manifest's regular files."""
    site = Path(site)
    if site.is_symlink() or not site.is_dir():
        raise Drift('site is not a real directory')
    contents = {}
    for entry in site.iterdir():
        if entry.name not in manifest['files']:
            raise Drift(f'unexpected live entry: {entry.name}')
        try:
            st = os.lstat(entry)
        except OSError as exc:
            raise Drift(f'cannot stat live entry: {entry.name}') from exc
        if not stat.S_ISREG(st.st_mode):
            raise Drift(f'non-regular live entry: {entry.name}')
        data = _read_regular(entry, MAX_FILE_SIZE)
        info = manifest['files'][entry.name]
        if len(data) != info['size'] or _sha(data) != info['sha256']:
            raise Drift(f'live bytes differ from manifest: {entry.name}')
        contents[entry.name] = data
    if set(contents) != set(manifest['files']):
        raise Drift('live site is missing files')
    return contents


def _scan_site_allowed(site, old_manifest, new_manifest):
    """Validate site only contains old/new bytes in legal presence states."""
    site = Path(site)
    if site.is_symlink() or not site.is_dir():
        raise Drift('site is not a real directory')
    old_files = old_manifest['files']
    new_files = new_manifest['files']
    all_names = set(old_files) | set(new_files)
    actual = {}
    for entry in site.iterdir():
        name = entry.name
        if name not in all_names:
            raise Drift(f'unknown live entry: {name}')
        st = os.lstat(entry)
        if not stat.S_ISREG(st.st_mode):
            raise Drift(f'non-regular live entry: {name}')
        data = _read_regular(entry, MAX_FILE_SIZE)
        digest = _sha(data)
        allowed = set()
        if name in old_files:
            allowed.add(old_files[name]['sha256'])
        if name in new_files:
            allowed.add(new_files[name]['sha256'])
        if digest not in allowed:
            raise Drift(f'live bytes are neither old nor new: {name}')
        actual[name] = data
    for name in set(old_files) & set(new_files):
        if name not in actual:
            raise Drift(f'required live file missing: {name}')
    return actual


def _replace_atomic(site, stage, name, data):
    tmp = Path(stage) / (TEMP_PREFIX + secrets.token_hex(8))
    try:
        _write_new_file(tmp, data, 0o644)
        os.replace(tmp, Path(site) / name)
        _fsync_dir(site)
        _fsync_dir(stage)
    finally:
        if _lexists(tmp):
            try:
                os.unlink(tmp)
                _fsync_dir(stage)
            except OSError:
                pass


def _apply_manifest(site, stage, current_manifest, target_manifest, target_contents):
    site = Path(site)
    order = sorted(n for n in target_manifest['files'] if n != 'index.html')
    if 'index.html' in target_manifest['files']:
        order.append('index.html')
    for name in order:
        data = target_contents[name]
        path = site / name
        if _lexists(path):
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode):
                raise Drift(f'cannot replace non-regular live entry: {name}')
            existing = _read_regular(path, MAX_FILE_SIZE)
            if existing == data:
                continue
            if _sha(existing) != current_manifest['files'].get(name, {}).get('sha256'):
                raise Drift('unrelated drift before replacement')
        elif name in current_manifest['files']:
            raise Drift('required file disappeared')
        _replace_atomic(site, stage, name, data)
    # Remove files known to the current manifest but absent from target only
    # when their bytes still match the current manifest.
    for name in sorted(set(current_manifest['files']) - set(target_manifest['files'])):
        path = site / name
        if not _lexists(path):
            continue
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            raise Drift(f'cannot remove non-regular live entry: {name}')
        data = _read_regular(path, MAX_FILE_SIZE)
        if _sha(data) != current_manifest['files'][name]['sha256']:
            raise Drift(f'refusing to remove drifted file: {name}')
        os.unlink(path)
        _fsync_dir(site)


def _stage_files(stage, files):
    stage = Path(stage)
    created = []
    try:
        for name in sorted(files):
            path = stage / name
            _write_new_file(path, files[name], 0o644)
            created.append(path)
        _fsync_dir(stage)
    except BaseException:
        for path in created:
            try:
                os.unlink(path)
            except OSError:
                pass
        raise


def _cleanup_stage(stage, allowed_hashes):
    """Remove only files we staged (known names/temp prefix, known bytes)."""
    stage = Path(stage)
    unknown = []
    for entry in list(stage.iterdir()):
        try:
            st = os.lstat(entry)
            if not stat.S_ISREG(st.st_mode):
                unknown.append(entry)
                continue
            data = _read_regular(entry, MAX_FILE_SIZE)
            digest = _sha(data)
            known_name = entry.name in BASELINE_FILES or entry.name in CANDIDATE_FILES
            if entry.name.startswith(TEMP_PREFIX) or known_name:
                if digest in allowed_hashes:
                    os.unlink(entry)
                    continue
            unknown.append(entry)
        except (OSError, ValueError):
            unknown.append(entry)
    _fsync_dir(stage)
    return unknown


def _hashes_of(*manifests):
    out = set()
    for manifest in manifests:
        for info in manifest['files'].values():
            out.add(info['sha256'])
    return out


def _write_pending(pending, record):
    pending = Path(pending)
    raw = json.dumps(record, sort_keys=True, indent=2).encode() + b'\n'
    tmp = pending.parent / (pending.name + '.tmp-' + secrets.token_hex(6))
    try:
        _write_new_file(tmp, raw, 0o600)
        os.replace(tmp, pending)
        _fsync_dir(pending.parent)
    finally:
        if _lexists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _read_pending(pending):
    try:
        raw = _read_regular(pending, MAX_MANIFEST_SIZE)
    except ValueError as exc:
        raise RecoveryFailed('pending record unreadable') from exc
    try:
        record = _load_json(raw, 'pending')
    except ValueError as exc:
        raise RecoveryFailed('pending record malformed') from exc
    expected = {
        'version', 'operation', 'old_manifest', 'new_manifest',
        'old_manifest_digest', 'new_manifest_digest', 'new_release_sha256',
        'backup_id', 'backup_index_sha256', 'allowed_presence',
    }
    if set(record) != expected or record.get('version') != 1:
        raise RecoveryFailed('pending record schema invalid')
    if record.get('operation') not in ('install', 'undo'):
        raise RecoveryFailed('pending operation invalid')
    try:
        old = _validate_manifest(record['old_manifest'], candidate='revision' in record['old_manifest'])
        new = _validate_manifest(record['new_manifest'], candidate='revision' in record['new_manifest'])
    except (ValueError, TypeError) as exc:
        raise RecoveryFailed('pending manifest invalid') from exc
    if record['old_manifest_digest'] != _manifest_digest(old):
        raise RecoveryFailed('pending old manifest digest mismatch')
    if record['new_manifest_digest'] != _manifest_digest(new):
        raise RecoveryFailed('pending new manifest digest mismatch')
    if not _is_hex(record['new_release_sha256'], HEX64):
        raise RecoveryFailed('pending release digest invalid')
    if not isinstance(record['backup_id'], str) or not SAFE_ID.fullmatch(record['backup_id']):
        raise RecoveryFailed('pending backup id invalid')
    if not _is_hex(record['backup_index_sha256'], HEX64):
        raise RecoveryFailed('pending backup digest invalid')
    if record['allowed_presence'] != _allowed_presence(old, new):
        raise RecoveryFailed('pending allowed presence set invalid')
    return record


def _allowed_presence(old_manifest, new_manifest):
    out = {}
    old_files = old_manifest['files']
    new_files = new_manifest['files']
    for name in sorted(set(old_files) | set(new_files)):
        digests = set()
        if name in old_files:
            digests.add(old_files[name]['sha256'])
        if name in new_files:
            digests.add(new_files[name]['sha256'])
        out[name] = sorted(digests)
    return out


def _pending_record(operation, old_manifest, new_manifest, backup_id,
                    backup_index_sha256, release_digest):
    return {
        'version': 1,
        'operation': operation,
        'old_manifest': old_manifest,
        'new_manifest': new_manifest,
        'old_manifest_digest': _manifest_digest(old_manifest),
        'new_manifest_digest': _manifest_digest(new_manifest),
        'new_release_sha256': release_digest,
        'backup_id': backup_id,
        'backup_index_sha256': backup_index_sha256,
        'allowed_presence': _allowed_presence(old_manifest, new_manifest),
    }


def _create_backup(backup_root, manifest, contents):
    backup_root = Path(backup_root)
    backup_id = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + secrets.token_hex(4)
    target = backup_root / backup_id
    try:
        os.mkdir(target, 0o700)
    except OSError as exc:
        raise Refused('cannot create backup snapshot') from exc
    try:
        for name in sorted(manifest['files']):
            data = contents[name]
            info = manifest['files'][name]
            if len(data) != info['size'] or _sha(data) != info['sha256']:
                raise Refused(f'backup source bytes mismatch: {name}')
            path = target / name
            _write_new_file(path, data, 0o600)
        index = {
            'version': 1,
            'manifest': manifest,
            'manifest_digest': _manifest_digest(manifest),
        }
        raw = json.dumps(index, sort_keys=True, indent=2).encode() + b'\n'
        _write_new_file(target / 'backup.json', raw, 0o600)
        _fsync_dir(target)
        _fsync_dir(backup_root)
        index_sha = _sha(raw)
        # verify the complete backup before any live mutation
        _verify_backup(backup_root, backup_id, manifest, index_sha)
        return backup_id, index_sha
    except BaseException:
        shutil_cleanup(target)
        raise


def shutil_cleanup(path):
    """Remove a snapshot directory we just created (never a pre-existing root)."""
    path = Path(path)
    if not path.exists():
        return
    for entry in path.iterdir():
        try:
            if entry.is_file() and not entry.is_symlink():
                entry.unlink()
        except OSError:
            pass
    try:
        path.rmdir()
    except OSError:
        pass


def _verify_backup(backup_root, backup_id, expected_manifest, expected_index_sha=None):
    if not SAFE_ID.fullmatch(backup_id):
        raise RecoveryFailed('unsafe backup id')
    root = Path(backup_root) / backup_id
    if root.is_symlink() or not root.is_dir():
        raise RecoveryFailed('backup snapshot missing')
    names = {p.name for p in root.iterdir()}
    expected_names = set(expected_manifest['files']) | {'backup.json'}
    if names != expected_names:
        raise RecoveryFailed('backup snapshot file set mismatch')
    try:
        raw_index = _read_regular(root / 'backup.json', MAX_MANIFEST_SIZE)
    except ValueError as exc:
        raise RecoveryFailed('backup index unreadable') from exc
    if expected_index_sha is not None and _sha(raw_index) != expected_index_sha:
        raise RecoveryFailed('backup index digest mismatch')
    try:
        index = _load_json(raw_index, 'backup.json')
    except ValueError as exc:
        raise RecoveryFailed('backup index malformed') from exc
    if set(index) != {'version', 'manifest', 'manifest_digest'} or index.get('version') != 1:
        raise RecoveryFailed('backup index schema invalid')
    try:
        stored_manifest = _validate_manifest(
            index['manifest'], candidate='revision' in index['manifest']
        )
    except (ValueError, TypeError) as exc:
        raise RecoveryFailed('backup manifest invalid') from exc
    if stored_manifest != expected_manifest:
        raise RecoveryFailed('backup manifest differs from expected manifest')
    if index['manifest_digest'] != _manifest_digest(expected_manifest):
        raise RecoveryFailed('backup manifest digest mismatch')
    contents = {}
    for name, info in expected_manifest['files'].items():
        path = root / name
        try:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode):
                raise RecoveryFailed(f'backup entry not regular: {name}')
            data = _read_regular(path, MAX_FILE_SIZE)
        except (OSError, ValueError) as exc:
            raise RecoveryFailed(f'backup file unreadable: {name}') from exc
        if len(data) != info['size'] or _sha(data) != info['sha256']:
            raise RecoveryFailed(f'backup bytes corrupt: {name}')
        contents[name] = data
    return contents


def _find_backup(backup_root, manifest):
    root = Path(backup_root)
    candidates = []
    for child in sorted(root.iterdir()):
        if not SAFE_ID.fullmatch(child.name):
            continue
        if child.is_symlink() or not child.is_dir():
            continue
        index_path = child / 'backup.json'
        if not _lexists(index_path):
            continue
        try:
            index = _load_json(_read_regular(index_path, MAX_MANIFEST_SIZE), 'backup.json')
        except (ValueError, OSError):
            continue
        if isinstance(index, dict) and index.get('manifest') == manifest:
            candidates.append(child.name)
    if len(candidates) != 1:
        raise Refused('expected exactly one retained backup for previous manifest')
    return _verify_backup(backup_root, candidates[0], manifest)


def _verifier_check(verifier, manifest, contents):
    try:
        verifier.verify(manifest, contents)
        verifier.verify_health()
    except Exception as exc:
        raise RecoveryFailed(f'served verification failed: {exc}') from exc


def _clear_pending(pending):
    pending = Path(pending)
    if _lexists(pending):
        st = os.lstat(pending)
        if not stat.S_ISREG(st.st_mode):
            raise RecoveryFailed('pending path is not a regular file')
        os.unlink(pending)
    _fsync_dir(pending.parent)


def _restore_old_locked(site, stage, backup_root, pending, record, verifier):
    """Restore pending.old_manifest from verified backup; clear only after verify."""
    old_manifest = record['old_manifest']
    new_manifest = record['new_manifest']
    try:
        backup_contents = _verify_backup(
            backup_root, record['backup_id'], old_manifest,
            record['backup_index_sha256'],
        )
        _scan_site_allowed(site, old_manifest, new_manifest)
        _apply_manifest(site, stage, new_manifest, old_manifest, backup_contents)
        restored = _scan_site_exact(site, old_manifest)
        if restored != backup_contents:
            raise RecoveryFailed('restored bytes differ from backup')
        _verifier_check(verifier, old_manifest, restored)
        _clear_pending(pending)
        _cleanup_stage(stage, _hashes_of(old_manifest, new_manifest))
        return True
    except (RecoveryFailed, Drift, OSError, ValueError, Refused):
        return False


def _prepare_stage(stage, old_manifest, new_manifest):
    leftovers = _cleanup_stage(stage, _hashes_of(old_manifest, new_manifest))
    if leftovers:
        raise Refused('stage contains unknown entries')


# --------------------------------------------------------------------------
# Public operations

def install(bundle, digest, *, site, stage, backup, pending, lock, verifier):
    try:
        site, stage, backup, pending, lock = _validate_layout(
            site, stage, backup, pending, lock, bundle
        )
        with _locked(lock):
            if _lexists(pending):
                return 7
            try:
                data = verify_bundle(bundle, digest)
            except (ValueError, OSError):
                return 3
            old_manifest = data['previous']
            new_manifest = data['manifest']
            new_files = data['files']
            try:
                old_contents = _scan_site_exact(site, old_manifest)
                _prepare_stage(stage, old_manifest, new_manifest)
                _stage_files(stage, new_files)
                backup_id, backup_index = _create_backup(
                    backup, old_manifest, old_contents
                )
                record = _pending_record(
                    'install', old_manifest, new_manifest, backup_id,
                    backup_index, digest,
                )
                _write_pending(pending, record)
            except (Drift, Refused, ValueError, OSError, RecoveryFailed):
                return 3
            try:
                _apply_manifest(site, stage, old_manifest, new_manifest, new_files)
                served = _scan_site_exact(site, new_manifest)
                _verifier_check(verifier, new_manifest, served)
            except BaseException as exc:
                if not isinstance(exc, Exception):
                    raise
                ok = _restore_old_locked(
                    site, stage, backup, pending, record, verifier
                )
                return 5 if ok else 6
            _clear_pending(pending)
            _cleanup_stage(stage, _hashes_of(old_manifest, new_manifest))
            return 0
    except Refused as exc:
        return exc.code
    except RecoveryFailed:
        return 6


def recover(bundle, digest, *, site, stage, backup, pending, lock, verifier):
    try:
        site, stage, backup, pending, lock = _validate_layout(
            site, stage, backup, pending, lock, bundle
        )
        with _locked(lock):
            if not _lexists(pending):
                return 3
            record = _read_pending(pending)
            try:
                data = verify_bundle(bundle, digest)
            except (ValueError, OSError):
                return 3
            prev = data['previous']
            new = data['manifest']
            if record['new_release_sha256'] != digest:
                return 3
            if record['operation'] == 'install':
                if record['old_manifest'] != prev or record['new_manifest'] != new:
                    return 3
            else:
                if record['old_manifest'] != new or record['new_manifest'] != prev:
                    return 3
            # cleanup known staged leftovers; ignore unknown until restore fails
            _cleanup_stage(stage, _hashes_of(record['old_manifest'], record['new_manifest']))
            ok = _restore_old_locked(
                site, stage, backup, pending, record, verifier
            )
            return 5 if ok else 6
    except Refused as exc:
        return exc.code
    except RecoveryFailed:
        return 6


def undo(bundle, digest, *, site, stage, backup, pending, lock, verifier):
    try:
        site, stage, backup, pending, lock = _validate_layout(
            site, stage, backup, pending, lock, bundle
        )
        with _locked(lock):
            if _lexists(pending):
                return 7
            try:
                data = verify_bundle(bundle, digest)
            except (ValueError, OSError):
                return 3
            current_manifest = data['manifest']
            previous_manifest = data['previous']
            try:
                live = _scan_site_exact(site, current_manifest)
            except (Drift, ValueError, OSError):
                return 3
            try:
                previous_files = _find_backup(backup, previous_manifest)
                _prepare_stage(stage, current_manifest, previous_manifest)
                _stage_files(stage, previous_files)
                backup_id, backup_index = _create_backup(
                    backup, current_manifest, live
                )
                record = _pending_record(
                    'undo', current_manifest, previous_manifest, backup_id,
                    backup_index, digest,
                )
                _write_pending(pending, record)
            except (Refused, ValueError, OSError, RecoveryFailed):
                return 3
            try:
                _apply_manifest(
                    site, stage, current_manifest, previous_manifest, previous_files
                )
                restored = _scan_site_exact(site, previous_manifest)
                _verifier_check(verifier, previous_manifest, restored)
            except BaseException as exc:
                if not isinstance(exc, Exception):
                    raise
                ok = _restore_old_locked(
                    site, stage, backup, pending, record, verifier
                )
                return 5 if ok else 6
            _clear_pending(pending)
            _cleanup_stage(
                stage, _hashes_of(current_manifest, previous_manifest)
            )
            return 0
    except Refused as exc:
        return exc.code
    except RecoveryFailed:
        return 6


# --------------------------------------------------------------------------
# Bounded HTTPS verifier for the CLI (not exercised against a network in tests)

class HttpsVerifier:
    def __init__(self, host, ip, health_url, timeout=10, curl='/usr/bin/curl'):
        if not isinstance(host, str) or not re.fullmatch(r'[A-Za-z0-9.-]+', host):
            raise ValueError('invalid HTTPS host')
        ipaddress.ip_address(ip)
        if not isinstance(health_url, str) or not health_url.startswith('https://'):
            raise ValueError('health URL must be https')
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not (1 <= timeout <= 60):
            raise ValueError('timeout must be 1..60 seconds')
        self.host = host
        self.ip = ip
        self.health_url = health_url
        self.timeout = timeout
        self.curl = curl

    def _fetch(self, url, max_size):
        cmd = [
            self.curl, '-q', '--noproxy', '*', '--silent', '--show-error', '--max-time', str(self.timeout),
            '--proto', '=https', '--tlsv1.2', '--max-redirs', '0',
            '--resolve', f'{self.host}:443:{self.ip}',
            '--resolve', f'{urlsplit(self.health_url).hostname}:443:{self.ip}',
            '--max-filesize', str(max_size + 1),
            '--write-out', '%{stderr}__META__%{http_code} %{redirect_url}',
            url,
        ]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, timeout=self.timeout + 5
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f'HTTPS fetch failed: {url}') from exc
        stderr = proc.stderr.decode('utf-8', errors='replace')
        matches = re.findall(r'__META__(\d{3}) (\S*)', stderr)
        if proc.returncode != 0 or not matches:
            raise RuntimeError(f'HTTPS status failure for {url}')
        status, redirect = matches[-1]
        if status != '200' or redirect:
            raise RuntimeError(f'unexpected HTTPS status/redirect for {url}')
        body = proc.stdout
        if len(body) > max_size:
            raise RuntimeError(f'HTTPS body too large for {url}')
        return body

    def verify(self, manifest, contents):
        for name, info in manifest['files'].items():
            url = (
                f'https://{self.host}/' if name == 'index.html'
                else f'https://{self.host}/{name}'
            )
            body = self._fetch(url, info['size'])
            if body != contents[name] or _sha(body) != info['sha256']:
                raise RuntimeError(f'served bytes differ for {name}')

    def verify_health(self):
        body = self._fetch(self.health_url, 65536)
        try:
            status = json.loads(body.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError('health response is not JSON') from exc
        if not isinstance(status, dict) or status.get('installed') is not True \
                or status.get('maintenance') is not False or status.get('needsDbUpgrade') is not False:
            raise RuntimeError('health check did not report a healthy app')


def _build_parser():
    parser = argparse.ArgumentParser(
        prog='update.py',
        description='Verify, install, recover or undo a sealed static-site release.',
    )
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('install', 'recover', 'undo'):
        p = sub.add_parser(name)
        p.add_argument('--bundle', required=True)
        p.add_argument('--digest', required=True)
        p.add_argument('--site', required=True)
        p.add_argument('--stage', required=True)
        p.add_argument('--backup', required=True)
        p.add_argument('--pending', required=True)
        p.add_argument('--lock', required=True)
        p.add_argument('--https-host', required=True)
        p.add_argument('--https-ip', required=True)
        p.add_argument('--health-url', required=True)
    return parser


PRODUCTION = {
    'https_host': 'www.example.com',
    'https_ip': '192.0.2.10',  # RFC 5737 documentation address
    'health_url': 'https://app.example.com/status.php',
    'site': '/srv/www/site',
    'pending': '/srv/www/.site-update-pending.json',
    'lock': '/srv/www/.site-update.lock',
}


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    # The CLI only runs against the pinned production layout (example values here;
    # the deployed copy pins the real host, origin and paths).
    if (any(getattr(args, key) != value for key, value in PRODUCTION.items())
            or Path(__file__).resolve() != Path(args.bundle) / 'update.py'):
        return 3
    verifier = HttpsVerifier(args.https_host, args.https_ip, args.health_url)
    fn = {'install': install, 'recover': recover, 'undo': undo}[args.command]
    return fn(
        Path(args.bundle), args.digest,
        site=Path(args.site), stage=Path(args.stage), backup=Path(args.backup),
        pending=Path(args.pending), lock=Path(args.lock), verifier=verifier,
    )


if __name__ == '__main__':
    sys.exit(main())
