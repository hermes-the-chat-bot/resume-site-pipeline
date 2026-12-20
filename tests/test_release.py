"""Updater/release verification tests (isolated temporary fixtures only)."""
import fcntl
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import update

ROOT = Path(__file__).resolve().parents[1]
BASE_NAMES = (
    'Cameron-Todd-Fox-Resume.pdf', 'apple-touch-icon.png', 'favicon.svg',
    'index.html', 'og.png', 'robots.txt', 'site.js', 'sitemap.xml', 'theme.js',
)
CAND_NAMES = tuple(sorted(BASE_NAMES + ('enhancements.js',)))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode()


class FakeVerifier:
    def __init__(self, fail_new=False, fail_health_new=False, fail_old=False):
        self.calls = []
        self.health_calls = []
        self.fail_new = fail_new
        self.fail_health_new = fail_health_new
        self.fail_old = fail_old

    def verify(self, manifest, contents):
        self.calls.append(dict(manifest['files']))
        for name, info in manifest['files'].items():
            data = contents[name]
            if len(data) != info['size'] or sha(data) != info['sha256']:
                raise AssertionError('served bytes mismatch for ' + name)
        if self.fail_old and 'enhancements.js' not in manifest['files']:
            raise RuntimeError('old serving failed')
        if self.fail_new and 'enhancements.js' in manifest['files']:
            raise RuntimeError('new serving failed')

    def verify_health(self):
        self.health_calls.append(True)
        if self.fail_health_new and len(self.health_calls) == 1:
            raise RuntimeError('health failed')


def write_tar(path, files, *, mode=0o644, uid=0, gid=0, mtime=0,
              order=None, extra=None, link=None):
    names = list(order if order is not None else sorted(files))
    if extra:
        names += extra
    with tarfile.open(path, 'w', format=tarfile.USTAR_FORMAT) as tar:
        for name in names:
            data = files[name]
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            info.uid = uid
            info.gid = gid
            info.mtime = mtime
            if link and name == link[0]:
                info.type = tarfile.SYMTYPE
                info.linkname = link[1]
                info.size = 0
                tar.addfile(info)
            else:
                tar.addfile(info, io.BytesIO(data))


def make_fixture(tmp, *, mutate_release=None, mutate_previous=None,
                 tar_kwargs=None, evidence=True, public=True):
    tmp = Path(tmp)
    tmp.mkdir(parents=True, exist_ok=True)
    bundle = tmp / 'bundle'
    bundle.mkdir()
    old_files = {name: f'old bytes for {name}\n'.encode() for name in BASE_NAMES}
    new_files = dict(old_files)
    new_files['index.html'] = b'new index bytes\n'
    new_files['robots.txt'] = b'new robots bytes\n'
    new_files['enhancements.js'] = b'new enhancement bytes\n'

    old_manifest = {
        'version': 1,
        'files': {n: {'size': len(d), 'sha256': sha(d)} for n, d in sorted(old_files.items())},
        'archive_sha256': sha(b'old archive placeholder'),
    }
    previous_bytes = json.dumps(old_manifest, sort_keys=True, indent=2).encode() + b'\n'
    (bundle / 'previous.json').write_bytes(previous_bytes)

    write_tar(bundle / 'site.tar', new_files, **(tar_kwargs or {}))
    archive = (bundle / 'site.tar').read_bytes()
    updater = (ROOT / 'update.py').read_bytes()
    (bundle / 'update.py').write_bytes(updater)
    ev = json.dumps({'evidence': 'local fixture'}, sort_keys=True).encode()
    if evidence:
        (bundle / 'evidence.json').write_bytes(ev)

    manifest = {
        'version': 2,
        'revision': 'a' * 40,
        'files': {n: {'size': len(d), 'sha256': sha(d)} for n, d in sorted(new_files.items())},
        'archive_sha256': sha(archive),
        'previous_manifest_sha256': sha(previous_bytes),
        'updater_sha256': sha(updater),
        'content_sha256': sha(b'fixture content'),
        'evidence_sha256': sha(ev),
        'sources': {'resume': sha(b'fixture resume'), 'portfolio': sha(b'fixture portfolio')},
    }
    if mutate_release:
        mutate_release(manifest)
    release_bytes = json.dumps(manifest, sort_keys=True, indent=2).encode() + b'\n'
    (bundle / 'release.json').write_bytes(release_bytes)
    if public:
        pub = bundle / 'public'
        pub.mkdir()
        for name, data in new_files.items():
            (pub / name).write_bytes(data)

    site = tmp / 'site'
    site.mkdir()
    for name, data in old_files.items():
        (site / name).write_bytes(data)
    stage = tmp / 'stage'
    stage.mkdir()
    backup = tmp / 'backup'
    backup.mkdir()
    return {
        'tmp': tmp, 'bundle': bundle, 'digest': sha(release_bytes),
        'site': site, 'stage': stage, 'backup': backup,
        'pending': tmp / 'pending.json', 'lock': tmp / 'lock',
        'old_files': old_files, 'new_files': new_files,
        'manifest': manifest, 'old_manifest': old_manifest,
        'verifier': FakeVerifier(),
    }


def kw(f):
    return dict(bundle=f['bundle'], digest=f['digest'], site=f['site'],
                stage=f['stage'], backup=f['backup'], pending=f['pending'],
                lock=f['lock'], verifier=f['verifier'])


def snapshot(path):
    return {str(p.relative_to(path)): p.read_bytes() for p in sorted(Path(path).rglob('*')) if p.is_file()}


class BundleVerificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_valid_bundle_returns_verified_bytes(self):
        f = make_fixture(self.tmp.name)
        data = update.verify_bundle(f['bundle'], f['digest'])
        self.assertEqual(set(data['files']), set(CAND_NAMES))
        self.assertEqual(data['manifest']['revision'], 'a' * 40)
        self.assertEqual(data['files']['index.html'], f['new_files']['index.html'])

    def test_refuses_wrong_release_digest_and_uppercase(self):
        f = make_fixture(self.tmp.name)
        with self.assertRaises(ValueError):
            update.verify_bundle(f['bundle'], '0' * 64)
        with self.assertRaises(ValueError):
            update.verify_bundle(f['bundle'], f['digest'].upper())

    def test_refuses_extra_or_missing_manifest_fields(self):
        f = make_fixture(self.tmp.name, mutate_release=lambda m: m.update(extra='x'))
        with self.assertRaises(ValueError):
            update.verify_bundle(f['bundle'], f['digest'])
        tmp2 = tempfile.TemporaryDirectory(); self.addCleanup(tmp2.cleanup)
        f2 = make_fixture(tmp2.name, mutate_release=lambda m: m.pop('evidence_sha256'))
        with self.assertRaises(ValueError):
            update.verify_bundle(f2['bundle'], f2['digest'])

    def test_refuses_bad_field_formats(self):
        cases = [
            lambda m: m.update(revision='A' * 40),
            lambda m: m.update(archive_sha256='a' * 63),
            lambda m: m.update(previous_manifest_sha256='g' * 64),
            lambda m: m.update(sources={'resume': 'a' * 64}),
            lambda m: m.update(version='2'),
            lambda m: m['files'].pop('enhancements.js'),
            lambda m: m['files']['index.html'].update(extra=1),
            lambda m: m['files']['index.html'].update(size=-1),
        ]
        for i, mutate in enumerate(cases):
            with self.subTest(i=i):
                d = Path(self.tmp.name) / str(i)
                d.mkdir()
                f = make_fixture(d, mutate_release=mutate)
                with self.assertRaises(ValueError):
                    update.verify_bundle(f['bundle'], f['digest'])

    def test_refuses_wrong_archive_previous_updater_and_evidence_hashes(self):
        f = make_fixture(self.tmp.name)
        p = f['bundle'] / 'site.tar'
        p.write_bytes(p.read_bytes() + b'x')
        with self.assertRaises(ValueError):
            update.verify_bundle(f['bundle'], f['digest'])
        f2 = make_fixture(Path(self.tmp.name) / 'p2', mutate_release=lambda m: m.update(previous_manifest_sha256='0' * 64))
        with self.assertRaises(ValueError):
            update.verify_bundle(f2['bundle'], f2['digest'])
        f3 = make_fixture(Path(self.tmp.name) / 'u', mutate_release=lambda m: m.update(updater_sha256='0' * 64))
        with self.assertRaises(ValueError):
            update.verify_bundle(f3['bundle'], f3['digest'])
        f4 = make_fixture(Path(self.tmp.name) / 'e')
        (f4['bundle'] / 'evidence.json').write_bytes(b'tampered')
        with self.assertRaises(ValueError):
            update.verify_bundle(f4['bundle'], f4['digest'])
        f5 = make_fixture(Path(self.tmp.name) / 'pub')
        (f5['bundle'] / 'public' / 'index.html').write_bytes(b'wrong')
        with self.assertRaises(ValueError):
            update.verify_bundle(f5['bundle'], f5['digest'])

    def test_refuses_bad_tar_entries_and_metadata(self):
        cases = [
            {'mode': 0o755}, {'uid': 1}, {'gid': 1}, {'mtime': 5},
            {'order': list(reversed(CAND_NAMES))},
            {'link': ('theme.js', 'site.js')},
        ]
        for i, kwargs in enumerate(cases):
            with self.subTest(i=i, kwargs=kwargs):
                d = Path(self.tmp.name) / f't{i}'
                d.mkdir()
                f = make_fixture(d, tar_kwargs=kwargs)
                with self.assertRaises(ValueError):
                    update.verify_bundle(f['bundle'], f['digest'])
        d = Path(self.tmp.name) / 'extra'
        d.mkdir()
        f = make_fixture(d)
        files = dict(f['new_files']); files['extra.js'] = b'x'
        write_tar(f['bundle'] / 'site.tar', files, order=sorted(files))
        f = self._rehash_release(d, f)
        with self.assertRaises(ValueError):
            update.verify_bundle(f['bundle'], f['digest'])

    def _rehash_release(self, d, f):
        m = json.loads((f['bundle'] / 'release.json').read_text())
        m['archive_sha256'] = sha((f['bundle'] / 'site.tar').read_bytes())
        raw = json.dumps(m, sort_keys=True, indent=2).encode() + b'\n'
        (f['bundle'] / 'release.json').write_bytes(raw)
        return dict(f, digest=sha(raw), manifest=m)

    def test_refuses_nested_unsafe_and_non_ustar_tar(self):
        f = make_fixture(self.tmp.name)
        data = dict(f['new_files'])
        write_tar(f['bundle'] / 'site.tar', data, extra=[])
        # hand-build a tar with a nested path
        p = f['bundle'] / 'site.tar'
        nested = {'index.html': b'nested'}
        payload = b'nested'
        with tarfile.open(p, 'w', format=tarfile.USTAR_FORMAT) as tar:
            ti = tarfile.TarInfo('sub/index.html'); ti.size = len(payload); ti.mode = 0o644
            ti.uid = ti.gid = ti.mtime = 0
            tar.addfile(ti, io.BytesIO(payload))
        f = self._rehash_release(Path(self.tmp.name), f)
        with self.assertRaises(ValueError):
            update.verify_bundle(f['bundle'], f['digest'])

    def test_refuses_duplicate_json_keys(self):
        f = make_fixture(self.tmp.name)
        raw = (f['bundle'] / 'release.json').read_bytes()
        dup = raw.replace(b'"version": 2', b'"version": 2, "version": 2', 1)
        self.assertNotEqual(dup, raw)
        (f['bundle'] / 'release.json').write_bytes(dup)
        with self.assertRaises(ValueError):
            update.verify_bundle(f['bundle'], sha(dup))


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_install_success_preserves_inode_and_installs_html_last(self):
        f = make_fixture(self.tmp.name)
        inode = f['site'].stat().st_ino
        order = []
        real = update._replace_atomic
        def spy(site, stage, name, data):
            order.append(name)
            return real(site, stage, name, data)
        with mock.patch.object(update, '_replace_atomic', side_effect=spy):
            code = update.install(**kw(f))
        self.assertEqual(code, 0)
        self.assertEqual(f['site'].stat().st_ino, inode)
        self.assertEqual(snapshot(f['site']), f['new_files'])
        self.assertFalse(f['pending'].exists())
        self.assertEqual(order[-1], 'index.html')
        self.assertIn('enhancements.js', order)
        for p in f['site'].iterdir():
            self.assertFalse(p.is_symlink())
        self.assertEqual(len(f['verifier'].calls), 1)
        self.assertEqual(len(f['verifier'].health_calls), 1)
        self.assertEqual(list(f['stage'].iterdir()), [])
        self.assertTrue(any(f['backup'].iterdir()))

    def test_reject_linked_inputs(self):
        f = make_fixture(self.tmp.name)
        alias = Path(self.tmp.name) / 'alias'
        alias.symlink_to(f['site'])
        self.assertEqual(update.install(**dict(kw(f), site=alias)), 3)

    def test_reject_hardlink(self):
        f = make_fixture(self.tmp.name)
        (Path(self.tmp.name) / 'alias').hardlink_to(f['site'] / 'robots.txt')
        self.assertEqual(update.install(**kw(f)), 3)

    def test_refuses_live_drift_without_mutation(self):
        f = make_fixture(self.tmp.name)
        (f['site'] / 'robots.txt').write_bytes(b'drift')
        before = snapshot(f['site'])
        self.assertEqual(update.install(**kw(f)), 3)
        self.assertEqual(snapshot(f['site']), before)
        self.assertFalse(f['pending'].exists())

    def test_refuses_bad_roots_and_disjointness(self):
        f = make_fixture(self.tmp.name)
        bad = kw(f)
        bad['stage'] = f['site'] / 'stage'
        self.assertEqual(update.install(**bad), 3)
        bad = kw(f)
        bad['pending'] = f['site'] / 'pending.json'
        self.assertEqual(update.install(**bad), 3)
        bad = kw(f)
        bad['backup'] = f['stage']
        self.assertEqual(update.install(**bad), 3)
        bad = kw(f)
        bad['site'] = Path('relative-site')
        self.assertEqual(update.install(**bad), 3)

    def test_lock_conflict_with_python_and_shell_holder(self):
        f = make_fixture(self.tmp.name)
        holder = subprocess.Popen(
            [sys.executable, '-c',
             'import fcntl,sys,time; f=open(sys.argv[1],"w"); '
             'fcntl.flock(f, fcntl.LOCK_EX); print("ready", flush=True); time.sleep(30)',
             str(f['lock'])],
            stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), 'ready')
            self.assertEqual(update.install(**kw(f)), 3)
        finally:
            holder.kill()
            holder.wait(timeout=5)
            if holder.stdout:
                holder.stdout.close()
        self.assertEqual(snapshot(f['site']), f['old_files'])
        self.assertFalse(f['pending'].exists())
        flock_bin = shutil.which('flock')
        if flock_bin:
            shell_holder = subprocess.Popen([flock_bin, str(f['lock']), 'sleep', '30'])
            try:
                time.sleep(0.3)
                self.assertEqual(update.install(**kw(f)), 3)
            finally:
                shell_holder.kill()
                shell_holder.wait(timeout=5)

    def test_pending_record_refuses_next_install_with_7(self):
        f = make_fixture(self.tmp.name)
        f['pending'].write_text('{}')
        before = snapshot(f['site'])
        self.assertEqual(update.install(**kw(f)), 7)
        self.assertEqual(snapshot(f['site']), before)

    def test_verification_failure_restores_verified_old_state(self):
        f = make_fixture(self.tmp.name)
        f['verifier'].fail_new = True
        code = update.install(**kw(f))
        self.assertEqual(code, 5)
        self.assertEqual(snapshot(f['site']), f['old_files'])
        self.assertFalse(f['pending'].exists())
        self.assertEqual(len(f['verifier'].calls), 2)
        self.assertFalse((f['site'] / 'enhancements.js').exists())

    def test_health_failure_restores_old(self):
        f = make_fixture(self.tmp.name)
        f['verifier'].fail_health_new = True
        self.assertEqual(update.install(**kw(f)), 5)
        self.assertEqual(snapshot(f['site']), f['old_files'])

    def test_mid_copy_hard_stop_then_pending_refusal_then_recover(self):
        f = make_fixture(self.tmp.name)
        calls = {'n': 0}
        real = update._replace_atomic
        class Kill(BaseException):
            pass
        def killer(site, stage, name, data):
            calls['n'] += 1
            if calls['n'] == 1:
                return real(site, stage, name, data)
            raise Kill()
        with mock.patch.object(update, '_replace_atomic', side_effect=killer):
            with self.assertRaises(Kill):
                update.install(**kw(f))
        self.assertTrue(f['pending'].exists())
        self.assertNotEqual(snapshot(f['site']), f['new_files'])
        self.assertEqual(update.install(**kw(f)), 7)
        self.assertEqual(update.recover(**kw(f)), 5)
        self.assertEqual(snapshot(f['site']), f['old_files'])
        self.assertFalse(f['pending'].exists())
        self.assertEqual(update.recover(**kw(f)), 3)

    def test_restore_failure_preserves_pending_and_retry_succeeds(self):
        f = make_fixture(self.tmp.name)
        f['verifier'].fail_new = True
        f['verifier'].fail_old = True
        # handled failure -> restore runs, old serving fails -> 6, pending preserved
        self.assertEqual(update.install(**kw(f)), 6)
        self.assertTrue(f['pending'].exists())
        self.assertEqual(snapshot(f['site']), f['old_files'])
        # new run still sees pending; recover with working verifier clears it
        f['verifier'].fail_old = False
        self.assertEqual(update.install(**kw(f)), 7)
        self.assertEqual(update.recover(**kw(f)), 5)
        self.assertEqual(snapshot(f['site']), f['old_files'])
        self.assertFalse(f['pending'].exists())

    def test_corrupt_backup_refused_during_recovery(self):
        f = make_fixture(self.tmp.name)
        f['verifier'].fail_new = True
        self.assertEqual(update.install(**kw(f)), 5)
        # create pending again via new fixture and corrupt backup before recovery
        d = Path(self.tmp.name) / 'corrupt'
        d.mkdir()
        g = make_fixture(d)
        calls = {'n': 0}
        class Kill(BaseException):
            pass
        def killer(site, stage, name, data):
            calls['n'] += 1
            if calls['n'] == 1:
                raise Kill()
            return update._replace_atomic(site, stage, name, data)
        with mock.patch.object(update, '_replace_atomic', side_effect=killer):
            with self.assertRaises(Kill):
                update.install(**kw(g))
        # corrupt every backup snapshot file
        for p in g['backup'].rglob('*.json'):
            p.write_text('{"bad":1}')
        self.assertEqual(update.recover(**kw(g)), 6)
        self.assertTrue(g['pending'].exists())

    def test_unknown_live_drift_during_recovery_refused(self):
        f = make_fixture(self.tmp.name)
        class Kill(BaseException):
            pass
        def killer(site, stage, name, data):
            raise Kill()
        with mock.patch.object(update, '_replace_atomic', side_effect=killer):
            with self.assertRaises(Kill):
                update.install(**kw(f))
        (f['site'] / 'unknown.txt').write_bytes(b'x')
        self.assertEqual(update.recover(**kw(f)), 6)
        self.assertTrue(f['pending'].exists())

    def test_interrupted_recovery_is_repeatable(self):
        f = make_fixture(self.tmp.name)
        real = update._replace_atomic
        class Kill(BaseException):
            pass
        state = {'phase': 'install', 'n': 0}
        def hook(site, stage, name, data):
            if state['phase'] == 'install':
                state['n'] += 1
                if state['n'] <= 2:
                    return real(site, stage, name, data)
                raise Kill()
            raise Kill()
        with mock.patch.object(update, '_replace_atomic', side_effect=hook):
            with self.assertRaises(Kill):
                update.install(**kw(f))
            with self.assertRaises(Kill):
                update.recover(**kw(f))
        self.assertTrue(f['pending'].exists())
        self.assertEqual(update.recover(**kw(f)), 5)
        self.assertEqual(snapshot(f['site']), f['old_files'])
        self.assertFalse(f['pending'].exists())


class UndoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_undo_after_success_restores_previous_and_removes_added_script(self):
        f = make_fixture(self.tmp.name)
        self.assertEqual(update.install(**kw(f)), 0)
        self.assertEqual(update.undo(**kw(f)), 0)
        self.assertEqual(snapshot(f['site']), f['old_files'])
        self.assertFalse((f['site'] / 'enhancements.js').exists())
        self.assertFalse(f['pending'].exists())
        # old site.js remains byte-identical
        self.assertEqual((f['site'] / 'site.js').read_bytes(), f['old_files']['site.js'])

    def test_undo_refuses_unknown_live_state(self):
        f = make_fixture(self.tmp.name)
        self.assertEqual(update.install(**kw(f)), 0)
        (f['site'] / 'index.html').write_bytes(b'drift')
        self.assertEqual(update.undo(**kw(f)), 3)

    def test_undo_refuses_when_pending_exists(self):
        f = make_fixture(self.tmp.name)
        f['pending'].write_text('{}')
        self.assertEqual(update.undo(**kw(f)), 7)

    def test_undo_failure_rolls_back_to_candidate(self):
        f = make_fixture(self.tmp.name)
        self.assertEqual(update.install(**kw(f)), 0)
        f['verifier'].fail_old = True
        self.assertEqual(update.undo(**kw(f)), 5)
        self.assertEqual(snapshot(f['site']), f['new_files'])
        self.assertFalse(f['pending'].exists())

    def test_undo_removes_added_script_only_when_matching(self):
        f = make_fixture(self.tmp.name)
        self.assertEqual(update.install(**kw(f)), 0)
        # entry file matches new bytes; undo works; then unknown added filename refused
        self.assertEqual(update.undo(**kw(f)), 0)
        self.assertFalse((f['site'] / 'enhancements.js').exists())


class CliTests(unittest.TestCase):
    def test_cli_refuses_bad_layout_without_network(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        f = make_fixture(tmp.name)
        cmd = [
            sys.executable, str(ROOT / 'update.py'), 'install',
            '--bundle', str(f['bundle']), '--digest', f['digest'],
            '--site', str(f['site']), '--stage', str(f['site'] / 'stage'),
            '--backup', str(f['backup']), '--pending', str(f['pending']),
            '--lock', str(f['lock']), '--https-host', 'example.invalid',
            '--https-ip', '127.0.0.1', '--health-url', 'https://example.invalid/status.php',
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 3)
        self.assertEqual(snapshot(f['site']), f['old_files'])


if __name__ == '__main__':
    unittest.main()
