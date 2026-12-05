"""A journaled copy / verify / switch / explicit-release transaction."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
from itertools import islice
import os
from pathlib import Path
import shutil
import stat
import sys
import time
import uuid

from . import windows as win

REPARSE = 0x400
JUNCTION = 0xA0000003
SYMLINK = 0xA000000C
AF_UNIX = 0x80000023
CODEX_RUNTIME_SOCKETS = {
    Path('app-server-daemon') / 'daemon-updater.sock',
    Path('app-server-control') / 'app-server-control.sock',
}


class MigrationError(RuntimeError):
    pass


class MigrationPaused(MigrationError):
    pass


def full(path):
    value = os.path.abspath(os.path.expandvars(os.path.expanduser(str(path))))
    return win.long_path(value)


def inside(path, parent):
    try:
        return os.path.commonpath([str(full(path)), str(full(parent))]).lower() == str(full(parent)).lower()
    except ValueError:
        return False


def exists(path):
    return os.path.lexists(win.extended(path))


def attrs(path):
    return os.lstat(win.extended(path))


def is_link(path):
    return bool(attrs(path).st_file_attributes & REPARSE)


def identity(path):
    s = attrs(path)
    return [s.st_dev, s.st_ino]


def atomic_json(path, value):
    path = Path(path)
    temp = path.with_suffix('.tmp')
    with temp.open('w', encoding='utf-8') as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def digest(path):
    h = hashlib.sha256()
    with open(win.extended(path), 'rb') as f:
        for block in iter(lambda: f.read(4 * 1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def snapshot(root, hashes=True, progress=lambda message: None):
    """Enumerate links as entries, never as trees; fail on inaccessible data."""
    root = full(root)
    if is_link(root):
        raise MigrationError('Root is already a link; inspect its real location first.')
    result = {}
    base = Path(win.extended(root))

    def entries():
        stack = [base]
        while stack:
            with os.scandir(stack.pop()) as directory:
                for entry in directory:
                    path = Path(entry.path)
                    info = os.lstat(path)
                    if stat.S_ISDIR(info.st_mode) and not info.st_file_attributes & REPARSE:
                        stack.append(path)
                    yield path, str(path.relative_to(base)), info

    def inspect(entry):
        path, rel, info = entry
        attributes = info.st_file_attributes
        if attributes & REPARSE:
            tag = info.st_reparse_tag
            if tag == AF_UNIX and Path(rel) in CODEX_RUNTIME_SOCKETS and info.st_size == 0:
                return rel, {'kind': 'socket', 'identity': [info.st_dev, info.st_ino]}
            if tag not in (JUNCTION, SYMLINK):
                raise MigrationError('Unsupported reparse point (cloud placeholder or mount): ' + rel)
            target = os.readlink(path)
            if tag == SYMLINK and not os.path.isabs(target):
                resolved = (root / rel).parent / target
                if not inside(resolved, root):
                    raise MigrationError('Relative link escapes source; relocate it manually: ' + rel)
            return rel, {'kind': 'link', 'tag': tag, 'target': target, 'directory': bool(attributes & 0x10)}
        if stat.S_ISDIR(info.st_mode):
            if win.streams(path):
                raise MigrationError('Directory has named streams; not supported: ' + rel)
            return rel, {'kind': 'dir'}
        if not stat.S_ISREG(info.st_mode):
            raise MigrationError('Unsupported filesystem entry: ' + rel)
        if attributes & 0x4000:
            raise MigrationError('EFS-encrypted files are not supported: ' + rel)
        item = {'kind': 'file', 'size': info.st_size, 'mtime_ns': info.st_mtime_ns,
                'readonly': bool(attributes & 1), 'streams': {}}
        if hashes:
            item['sha256'] = digest(path)
        for name, size in win.streams(path):
            item['streams'][name] = {'size': size}
            if hashes:
                item['streams'][name]['sha256'] = digest(str(path) + name)
        after = os.stat(path, follow_symlinks=False)
        if (after.st_size, after.st_mtime_ns, after.st_ino) != (info.st_size, info.st_mtime_ns, info.st_ino):
            raise MigrationError('File changed while reading: ' + rel)
        return rel, item

    with ThreadPoolExecutor(max_workers=8) as pool:
        pending = entries()
        while batch := list(islice(pending, 256)):
            result.update(pool.map(inspect, batch))
            progress(('Verified' if hashes else 'Scanned') + ' {:,} entries…'.format(len(result)))
    if win.streams(root):
        raise MigrationError('Root directory has named streams; not supported.')
    return result


def content(manifest):
    # Timestamps are used for source stability, not as a substitute for hashes.
    return {p: {k: v for k, v in item.items() if k not in ('mtime_ns', 'readonly')}
            for p, item in manifest.items()}


def destination_content(manifest):
    return {path: item for path, item in content(manifest).items() if item['kind'] != 'socket'}


def summary(manifest):
    files = [x for x in manifest.values() if x['kind'] == 'file']
    return {'files': len(files), 'links': sum(x['kind'] == 'link' for x in manifest.values()),
            'bytes': sum(x['size'] + sum(s['size'] for s in x['streams'].values()) for x in files)}


def no_link_ancestors(path):
    for p in [full(path)] + list(full(path).parents):
        if exists(p) and is_link(p):
            raise MigrationError('Path crosses an existing link; use its physical location: ' + str(p))


def requires_app_exit(source):
    parts = {p.lower() for p in full(source).parts}
    configured = os.environ.get('CODEX_HOME')
    return bool(parts & {'.codex', 'chatgpt', 'codex', 'codexdata', 'codex-runtimes'}) or bool(
        configured and inside(source, configured))


def desktop_data_roots():
    return (
        ('Codex', full(os.environ.get('CODEX_HOME') or Path.home() / '.codex')),
        ('T3 Code', Path.home() / '.t3'),
    )


def check_apps(source):
    t3_root = desktop_data_roots()[1][1]
    if inside(source, t3_root) or '.t3' in {part.lower() for part in full(source).parts}:
        running = win.t3_processes()
        if running:
            raise MigrationError('Close T3 Code, stop local T3 servers, and run this tool independently. Running: ' +
                                 ', '.join('{} ({})'.format(p['name'], p['pid']) for p in running))
    if requires_app_exit(source):
        running = win.app_processes()
        if running:
            raise MigrationError('Close ChatGPT/Codex and run this tool independently. Running: ' +
                                 ', '.join('{} ({})'.format(p['name'], p['pid']) for p in running))


def validate_paths(source, destination, state_dir):
    source, destination = full(source), full(destination)
    if not exists(source) or not Path(win.extended(source)).is_dir():
        raise MigrationError('Source folder does not exist.')
    no_link_ancestors(source)
    no_link_ancestors(destination)
    if exists(destination):
        raise MigrationError('Destination must be a NEW folder. Existing data will not be overwritten.')
    if not destination.parent.is_dir():
        raise MigrationError('Create/select an existing destination parent folder first.')
    if inside(source, destination) or inside(destination, source):
        raise MigrationError('Source and destination must not overlap.')
    sv, dv = win.volume(source), win.volume(destination)
    if any(v['filesystem'] != 'NTFS' or not v['fixed'] for v in (sv, dv)):
        raise MigrationError('Both locations must be on fixed local NTFS volumes.')
    # Same-volume moves are useful in tests but not advertised as freeing a drive.
    forbidden = [Path(source.anchor), Path.home(), full(os.environ.get('WINDIR', r'C:\Windows')),
                 full(os.environ.get('ProgramFiles', r'C:\Program Files')),
                 full(os.environ.get('ProgramData', r'C:\ProgramData'))]
    for p in forbidden:
        if source == p or destination == p or inside(p, source):
            raise MigrationError('Refusing a drive root, user root, or system ancestor.')
    for name in ('WINDIR', 'ProgramFiles', 'ProgramFiles(x86)', 'ProgramData'):
        if os.environ.get(name) and (inside(source, os.environ[name]) or inside(destination, os.environ[name])):
            raise MigrationError('System/application installation directories are not supported.')
    for protected in (full(state_dir), Path.cwd(), full(sys.executable), full(__file__)):
        if inside(protected, source) or inside(protected, destination):
            raise MigrationError('Tool, working directory, or journal is inside the selected tree.')
    check_apps(source)
    return source, destination


class Engine:
    def __init__(self, state_dir=None, progress=None, paused=None):
        self.state_dir = full(state_dir or Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'CodexRelocate' / 'jobs')
        self.state_dir.mkdir(parents=True, exist_ok=True)
        no_link_ancestors(self.state_dir)
        self.progress = progress or (lambda message: None)
        self.paused = paused or (lambda: False)

    def checkpoint(self):
        if self.paused():
            raise MigrationPaused('Paused safely. Use Resume for a saved move or Release space for paused cleanup.')

    def report(self, message):
        self.checkpoint()
        self.progress(message)

    @contextmanager
    def locked(self):
        import msvcrt
        with (self.state_dir / '.lock').open('a+b') as f:
            if os.fstat(f.fileno()).st_size == 0:
                f.write(b'0')
                f.flush()
            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise MigrationError('Another migration is running.') from exc
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)

    def load(self, job_id, include_manifest=True):
        if len(job_id) != 32 or any(c not in '0123456789abcdef' for c in job_id):
            raise MigrationError('Invalid job ID.')
        j = json.loads((self.state_dir / (job_id + '.json')).read_text(encoding='utf-8'))
        if include_manifest:
            generation = j.get('manifest_generation')
            if generation is not None and (not isinstance(generation, str) or len(generation) != 32 or
                                              any(c not in '0123456789abcdef' for c in generation)):
                raise MigrationError('Invalid manifest generation.')
            name = self._manifest_name(job_id, generation)
            j['manifest'] = json.loads((self.state_dir / name).read_text(encoding='utf-8'))
        if j['id'] != job_id or j['schema'] != 1:
            raise MigrationError('Unknown journal schema.')
        s, d, b = (full(j[k]) for k in ('source', 'destination', 'backup'))
        if b != s.with_name(s.name + '.relocate-' + job_id) or inside(s, d) or inside(d, s):
            raise MigrationError('Invalid journal paths.')
        return j

    @staticmethod
    def _manifest_name(job_id, generation):
        return job_id + (('-' + generation) if generation else '') + '.manifest'

    def save(self, job, phase=None):
        if phase:
            job['phase'] = phase
        job['updated_at'] = time.strftime('%Y-%m-%dT%H:%M:%S')
        manifest_path = self.state_dir / self._manifest_name(job['id'], job.get('manifest_generation'))
        if not manifest_path.exists():
            atomic_json(manifest_path, job['manifest'])
        atomic_json(self.state_dir / (job['id'] + '.json'), {k: v for k, v in job.items() if k != 'manifest'})

    def jobs(self):
        return sorted([self.load(p.stem, include_manifest=False) for p in self.state_dir.glob('*.json')],
                      key=lambda x: x['updated_at'], reverse=True)

    def migrate_desktop_data(self, parent):
        parent = full(parent)
        (_, codex), (_, t3) = desktop_data_roots()
        paths = ((codex, parent / 'Codex'), (t3, parent / 'T3'))
        if any(inside(left, right) or inside(right, left)
               for left in paths[0] for right in paths[1]):
            raise MigrationError('Codex and T3 migration paths overlap.')
        pending, already_moved = [], []
        with self.locked():
            for source, destination in paths:
                if exists(source) and is_link(source) and exists(destination):
                    no_link_ancestors(destination)
                    if source.resolve() == destination.resolve():
                        already_moved.append(str(source))
                        continue
                pending.append(validate_paths(source, destination, self.state_dir))
            jobs = []
            for source, destination in pending:
                self.progress('Moving {} → {}'.format(source, destination))
                job = self._migrate(source, destination)
                jobs.append({'id': job['id'], 'source': job['source'],
                             'destination': job['destination'], 'phase': job['phase']})
            return {'migrations': jobs, 'already_moved': already_moved}

    def migrate(self, source, destination):
        with self.locked():
            source, destination = validate_paths(source, destination, self.state_dir)
            return self._migrate(source, destination)

    def _migrate(self, source, destination):
        self.report('Hashing source (including named streams)…')
        manifest = snapshot(source, progress=self.report)
        size = summary(manifest)['bytes']
        if shutil.disk_usage(destination.parent).free < size + max(64 * 1024 * 1024, size // 100):
            raise MigrationError('Not enough destination space (includes a safety margin).')
        job_id = uuid.uuid4().hex
        job = {'schema': 1, 'id': job_id, 'source': str(source), 'destination': str(destination),
               'backup': str(source.with_name(source.name + '.relocate-' + job_id)),
               'source_identity': identity(source), 'manifest': manifest, 'summary': summary(manifest),
               'free_before': shutil.disk_usage(source.anchor).free}
        self.save(job, 'planned')
        return self._resume(job)

    def resume(self, job_id):
        with self.locked():
            job = self.load(job_id)
            if job['phase'] == 'copying':
                source = Path(job['source'])
                check_apps(source)
                self._assert_directory(source, job['source_identity'])
                self.report('Checking the source before resuming…')
                current = snapshot(source, progress=self.report)
                if current != job['manifest']:
                    self.report('The source changed. Matching staged files will be reused.')
                    return self._refresh(job, current)
            return self._resume(job)

    def refresh(self, job_id):
        with self.locked():
            return self._refresh(self.load(job_id))

    def _refresh(self, job, current=None):
        # The source has never switched in this phase. Reconcile only the
        # destination owned by this journal, keeping every mismatched entry.
        job_id = job['id']
        source, dest, backup = (Path(job[key]) for key in ('source', 'destination', 'backup'))
        if job['phase'] not in ('copying', 'switch_pending') or exists(backup):
            raise MigrationError('Only a copy that has never switched can be refreshed.')
        check_apps(source)
        self._assert_directory(source, job['source_identity'])
        self._assert_directory(dest, job['destination_identity'])
        self._recover_partial(job, dest)
        stage = dest / ('.relocate-copy-' + job_id)
        if exists(stage):
            self._stage(job, dest)
            os.rmdir(win.extended(stage))
            job.pop('copy_stage_identity', None)

        if current is None:
            self.report('Hashing the current source…')
            current = snapshot(source, progress=self.report)
        self.report('Checking which staged files can be reused…')
        staged = snapshot(dest, progress=self.report)
        expected = destination_content(current)
        changed = content(staged)
        conflicts = set()
        for rel, item in changed.items():
            if expected.get(rel) != item:
                conflicts.add(Path(rel))
        top_conflicts = sorted(path for path in conflicts if not any(
            parent in conflicts for parent in path.parents))
        # A retry interrupted while moving staged conflicts must resume
        # through copying, even if this job was previously ready to switch.
        if job['phase'] == 'switch_pending':
            self.save(job, 'copying')
        if top_conflicts:
            self.checkpoint()
            kept = dest.parent / ('.relocate-refresh-kept-' + uuid.uuid4().hex)
            os.mkdir(win.extended(kept))
            win.copy_acl(dest, kept)
            self.progress('Preserving conflicting staged entries at ' + str(kept))
            for rel in top_conflicts:
                self.checkpoint()
                target = kept / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                os.rename(win.extended(dest / rel), win.extended(target))

        previous_generation = job.get('manifest_generation')
        job['manifest_generation'] = uuid.uuid4().hex
        job['manifest'] = current
        job['summary'] = summary(current)
        self.save(job)
        # The journal now points at the new manifest. An interruption
        # before that atomic update leaves the original manifest usable.
        old_manifest = self.state_dir / self._manifest_name(job_id, previous_generation)
        old_manifest.unlink(missing_ok=True)
        return self._resume(job, repair=False)

    def _assert_directory(self, path, expected):
        no_link_ancestors(path)
        if not exists(path) or is_link(path) or identity(path) != expected:
            raise MigrationError('Directory identity changed; original data retained: ' + str(path))

    def _resume(self, job, repair=True):
        s, d, b = (full(job[k]) for k in ('source', 'destination', 'backup'))
        check_apps(s)
        if job['phase'] in ('migrated', 'released', 'rolled_back', 'releasing'):
            return job
        if job['phase'] == 'rollback_pending':
            return self._rollback(job)
        if job['phase'] == 'planned':
            self._assert_directory(s, job['source_identity'])
            if exists(d):
                raise MigrationError('Destination appeared after planning; no data overwritten.')
            os.mkdir(win.extended(d))
            job['destination_identity'] = identity(d)
            self.save(job, 'copying')
        self._assert_directory(d, job['destination_identity'])
        verified = False
        if job['phase'] == 'copying':
            self._assert_directory(s, job['source_identity'])
            win.copy_acl(s, d)
            self._recover_partial(job, d)  # Backward compatibility with older jobs.
            self._copy_tree(job, s, d)
            self.progress('Verifying source and destination SHA-256…')
            current = snapshot(s, progress=self.report)
            if current != job['manifest']:
                if repair:
                    self.report('Source changed during copy. Reusing the files that still match.')
                    return self._refresh(job, current)
                raise MigrationError('Source kept changing after retry. Close apps writing to the source, then Resume.')
            if content(snapshot(d, progress=self.report)) != destination_content(job['manifest']):
                raise MigrationError('Destination verification failed; no switch performed.')
            self.save(job, 'switch_pending')
            verified = True
        if job['phase'] == 'switch_pending':
            self.checkpoint()
            check_apps(s)
            # Re-verify on every attempt, including after an interrupted switch.
            original = b if exists(b) else s
            self._assert_directory(original, job['source_identity'])
            if not verified:
                current = snapshot(original, progress=self.report)
                if content(current) != content(job['manifest']):
                    if repair and original == s:
                        self.report('Source changed before switch. Reusing the files that still match.')
                        return self._refresh(job, current)
                    raise MigrationError('Original changed before switch.')
                if content(snapshot(d, progress=self.report)) != destination_content(job['manifest']):
                    raise MigrationError('Destination changed before switch.')
            self._switch(job, s, d, b, 'migrated')
        return job

    def _switch(self, job, s, d, b, phase):
        if not exists(b):
            try:
                os.rename(win.extended(s), win.extended(b))
            except OSError as exc:
                raise MigrationError('Cannot rename source. Run Diagnose to identify open handles; '
                                     'do not assume administrator rights fix it. ' + str(exc)) from exc
        if not exists(s):
            try:
                win.make_junction(s, d)
            except BaseException:
                if not exists(s):
                    os.rename(win.extended(b), win.extended(s))
                raise
        if not is_link(s) or not os.path.samefile(win.extended(s), win.extended(d)):
            raise MigrationError('Source entry is not the expected junction; original retained at ' + str(b))
        self._write_probe(s, d)
        self.save(job, phase)
        self.progress('Switched. Original retained at ' + job['backup'] if phase == 'fast_migrated'
                      else 'Switched. Original retained. Choose Release space after checking your files.')

    def fast_finish(self, job_id):
        # Restricted to an existing, journal-owned T3 destination. Never
        # purge extras or auto-delete the C: backup in metadata-only mode.
        with self.locked():
            job = self.load(job_id)
            source, dest, backup = (Path(job[key]) for key in ('source', 'destination', 'backup'))
            if source != desktop_data_roots()[1][1]:
                raise MigrationError('Fast finish is available for the T3 data folder.')
            if job['phase'] == 'fast_migrated':
                self._check_switched(job)
                return job
            if job['phase'] not in ('copying', 'switch_pending', 'fast_switch_pending'):
                raise MigrationError('Select an existing T3 copy waiting to finish.')
            check_apps(source)
            original = backup if exists(backup) else source
            if original == backup and job['phase'] != 'fast_switch_pending':
                raise MigrationError('A previous switch needs standard Resume.')
            self._assert_directory(original, job['source_identity'])
            self._assert_directory(dest, job['destination_identity'])
            if original == backup and exists(source) and (
                    not is_link(source) or not os.path.samefile(win.extended(source), win.extended(dest))):
                raise MigrationError('The original path is occupied unexpectedly.')
            self._recover_partial(job, dest)
            stage = dest / ('.relocate-copy-' + job_id)
            if exists(stage):
                self._stage(job, dest)
                os.rmdir(win.extended(stage))
                job.pop('copy_stage_identity', None)

            self.report('Checking remaining differences by size and timestamp…')
            status = win.robocopy_delta(original, dest, list_only=True)
            if status & 6:
                raise MigrationError('Extra or mismatched staged entries are preserved. Use Refresh and resume.')
            if status & 1:
                self.report('Copying only remaining differences with Robocopy…')
                win.robocopy_delta(original, dest)
            self.report('Checking that no differences remain…')
            if win.robocopy_delta(original, dest, list_only=True) != 0:
                raise MigrationError('The folders continued changing. Fast finish can be retried.')

            self.checkpoint()
            check_apps(source)
            self.save(job, 'fast_switch_pending')
            self._switch(job, source, dest, backup, 'fast_migrated')
            return job

    def _stage(self, job, destination):
        # The protected destination DACL is in place before the workspace is
        # created. Record directory ownership once, before writing any data.
        stage = destination / ('.relocate-copy-' + job['id'])
        if stage.name in job['manifest']:
            raise MigrationError('Source contains the reserved copy workspace name.')
        if not exists(stage):
            os.mkdir(win.extended(stage))
            job['copy_stage_identity'] = identity(stage)
            self.save(job)
        self._assert_directory(stage, job.get('copy_stage_identity'))
        for entry in os.scandir(win.extended(stage)):
            path = Path(entry.path)
            if path.suffix != '.part' or not path.stem.isascii() or not path.stem.isdecimal() or (
                    int(path.stem) >= len(job['manifest']) or is_link(path) or not entry.is_file(follow_symlinks=False)):
                raise MigrationError('Unexpected copy workspace entry; preserved: ' + str(path))
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            os.unlink(path)
        return stage

    def _copy_tree(self, job, source, destination):
        self.report('Preparing protected copy workspace…')
        stage = self._stage(job, destination)
        files = []
        entries = sorted(job['manifest'].items(), key=lambda pair: pair[0].count(os.sep))
        for index, (rel, item) in enumerate(entries):
            self.checkpoint()
            if item['kind'] == 'socket':
                continue
            src, dst = source / rel, destination / rel
            if item['kind'] == 'file':
                files.append((src, dst, stage / (str(index) + '.part'), item))
                continue
            if exists(dst):
                if item['kind'] == 'dir' and not is_link(dst) and Path(win.extended(dst)).is_dir():
                    continue
                if item['kind'] == 'link' and is_link(dst) and os.readlink(win.extended(dst)) == item['target']:
                    continue
                raise MigrationError('Incomplete/conflicting destination entry retained: ' + rel)
            if item['kind'] == 'dir':
                os.mkdir(win.extended(dst))
                win.copy_acl(src, dst)
            elif item['tag'] == JUNCTION:
                target = item['target']
                win.make_junction(dst, target.removeprefix('\\\\?\\'))
            else:
                os.symlink(item['target'], win.extended(dst), target_is_directory=item['directory'])

        def copy_one(args):
            self.checkpoint()
            src, dst, partial, item = args
            if exists(dst):
                if is_link(dst) or not Path(win.extended(dst)).is_file() or attrs(dst).st_size != item['size']:
                    raise MigrationError('Incomplete/conflicting destination entry retained: ' + str(dst))
                # Completed files are re-hashed with their named streams in the
                # final verification pass, including after a resumed copy.
                return
            with open(win.extended(partial), 'xb'):
                pass
            win.copy_acl(src, partial)
            win.copy_file(src, partial, overwrite=True)
            # Publish into the private destination only; the full file/stream
            # verification must pass before any source path is switched.
            os.rename(win.extended(partial), win.extended(dst))

        completed = 0
        self.report('Copying 0 / {:,} files…'.format(len(files)))
        with ThreadPoolExecutor(max_workers=8) as pool:
            jobs = iter(files)
            while batch := list(islice(jobs, 128)):
                for _ in pool.map(copy_one, batch):
                    completed += 1
                self.report('Copying {:,} / {:,} files…'.format(completed, len(files)))
        os.rmdir(win.extended(stage))
        job.pop('copy_stage_identity', None)

    def _recover_partial(self, job, destination):
        partial = destination.parent / ('.relocate-part-' + job['id'])
        if exists(partial):
            if is_link(partial) or identity(partial) != job.get('partial_identity'):
                raise MigrationError('Unknown partial entry; preserved: ' + str(partial))
            os.chmod(win.extended(partial), stat.S_IWRITE | stat.S_IREAD)
            os.unlink(win.extended(partial))
        job.pop('partial_identity', None)

    def _write_probe(self, source, destination):
        name = '.relocate-probe-' + uuid.uuid4().hex
        p = source / name
        try:
            with open(win.extended(p), 'xb') as f:
                f.write(b'codex-relocate')
            with open(win.extended(destination / name), 'rb') as f:
                if f.read() != b'codex-relocate':
                    raise MigrationError('Write-through verification failed.')
        finally:
            if exists(p):
                os.unlink(win.extended(p))

    def _check_switched(self, job):
        s, d, b = (full(job[k]) for k in ('source', 'destination', 'backup'))
        self._assert_directory(d, job['destination_identity'])
        if not exists(s) or not is_link(s) or not os.path.samefile(win.extended(s), win.extended(d)):
            raise MigrationError('Expected source junction is missing/changed; no cleanup performed.')
        if exists(b):
            self._assert_directory(b, job['source_identity'])
        return s, d, b

    def release(self, job_id):
        with self.locked():
            job = self.load(job_id)
            if job['phase'] == 'released':
                return job
            if job['phase'] in ('fast_migrated', 'fast_releasing'):
                return self._release_fast(job)
            if job['phase'] not in ('migrated', 'releasing'):
                raise MigrationError('Only a verified switched job can release its original.')
            check_apps(job['source'])
            s, d, b = self._check_switched(job)
            self.progress('Rechecking destination and retained original before release…')
            if content(snapshot(d, progress=self.report)) != destination_content(job['manifest']):
                raise MigrationError('Destination changed since migration. Original retained; automatic release refused.')
            remaining = snapshot(b, progress=self.report) if exists(b) else {}
            baseline = content(job['manifest'])
            if any(baseline.get(p) != v for p, v in content(remaining).items()):
                raise MigrationError('Retained original contains changed/unexpected entries; nothing removed.')
            if job['phase'] == 'migrated' and content(remaining) != baseline:
                raise MigrationError('Original is missing entries; automatic release refused.')
            self.checkpoint()
            self.save(job, 'releasing')
            # Every path originates in the verified no-follow inventory. Child
            # entries go first; rmdir on a junction removes only its entry.
            for index, rel in enumerate(sorted(remaining, key=lambda p: p.count(os.sep), reverse=True)):
                if index % 250 == 0:
                    self.report('Releasing {:,} / {:,} entries…'.format(index, len(remaining)))
                relative = Path(rel)
                p = b / relative
                if relative.anchor or '..' in relative.parts or not relative.parts:
                    raise MigrationError('Cleanup path escaped its staging directory.')
                item = remaining[rel]
                if item['kind'] == 'link':
                    if not is_link(p) or os.readlink(win.extended(p)) != item['target']:
                        raise MigrationError('Link changed during cleanup.')
                    (os.rmdir if item['directory'] else os.unlink)(win.extended(p))
                elif item['kind'] == 'socket':
                    current = attrs(p)
                    if Path(rel) not in CODEX_RUNTIME_SOCKETS or current.st_size != 0 or (
                            getattr(current, 'st_reparse_tag', None) != AF_UNIX or
                            [current.st_dev, current.st_ino] != item['identity']):
                        raise MigrationError('Codex runtime socket changed during cleanup.')
                    os.unlink(win.extended(p))
                elif item['kind'] == 'dir':
                    if is_link(p):
                        raise MigrationError('Directory became a link during cleanup.')
                    os.rmdir(win.extended(p))
                else:
                    if is_link(p):
                        raise MigrationError('File became a link during cleanup.')
                    if item['readonly']:
                        os.chmod(win.extended(p), stat.S_IWRITE | stat.S_IREAD)
                    os.unlink(win.extended(p))
            if exists(b):
                os.rmdir(win.extended(b))
            job['free_after'] = shutil.disk_usage(s.anchor).free
            job['observed_free_change'] = job['free_after'] - job['free_before']
            self.save(job, 'released')
            self.progress('Original removed. Report includes actual free-space change (other apps may affect it).')
            return job

    def _release_fast(self, job):
        check_apps(job['source'])
        source, dest, backup = self._check_switched(job)
        if source != desktop_data_roots()[1][1]:
            raise MigrationError('Fast release is available for the T3 data folder.')
        if exists(backup):
            self.report('Rechecking the Fast finish backup by size and timestamp…')
            status = win.robocopy_delta(backup, dest, list_only=True)
            allowed = 2 if job['phase'] == 'fast_releasing' else 0
            if status & ~allowed:
                raise MigrationError('The T3 data changed. The original backup was kept.')
            self.checkpoint()
            self.save(job, 'fast_releasing')
            # Python 3.9+ removes Windows junction entries without descending
            # into them. Only operate on the identity-checked backup root.
            self._assert_directory(backup, job['source_identity'])

            def remove_readonly(remove, path, exc_info):
                error = exc_info[1]
                if remove != os.unlink or not isinstance(error, PermissionError) or is_link(path):
                    raise error
                os.chmod(win.extended(path), stat.S_IWRITE | stat.S_IREAD)
                remove(path)

            shutil.rmtree(win.extended(backup), onerror=remove_readonly)
        elif job['phase'] != 'fast_releasing':
            raise MigrationError('The original backup is missing.')
        job['free_after'] = shutil.disk_usage(source.anchor).free
        job['observed_free_change'] = job['free_after'] - job['free_before']
        self.save(job, 'released')
        return job

    def rollback(self, job_id):
        with self.locked():
            job = self.load(job_id)
            if job['phase'] not in ('migrated', 'rollback_pending'):
                raise MigrationError('Rollback is available only before Release space.')
            check_apps(job['source'])
            return self._rollback(job)

    def _rollback(self, job):
        s, d, b = (full(job[k]) for k in ('source', 'destination', 'backup'))
        self._assert_directory(d, job['destination_identity'])
        original = b if exists(b) else s
        self._assert_directory(original, job['source_identity'])
        expected = content(job['manifest'])
        if (content(snapshot(original, progress=self.report)) != expected or
                content(snapshot(d, progress=self.report)) != destination_content(job['manifest'])):
            raise MigrationError('Data changed after migration; automatic rollback refused. Both copies retained.')
        if exists(s) and is_link(s):
            if not os.path.samefile(win.extended(s), win.extended(d)):
                raise MigrationError('Source junction changed; rollback refused.')
        elif exists(s) and original != s:
            raise MigrationError('Source path occupied; rollback refused.')
        self.save(job, 'rollback_pending')
        if exists(s) and is_link(s):
            os.rmdir(win.extended(s))
        if exists(b):
            try:
                os.rename(win.extended(b), win.extended(s))
            except BaseException:
                if not exists(s):
                    win.make_junction(s, d)
                raise
        self.save(job, 'rolled_back')
        return job
