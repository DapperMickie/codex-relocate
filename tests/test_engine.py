import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from codex_relocate import windows as win
from codex_relocate.engine import (
    Engine, MigrationError, MigrationPaused, content, snapshot, exists, full, identity, is_link,
)


@unittest.skipUnless(os.name == 'nt', 'Windows filesystem integration tests')
class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='relocate-test-')
        self.root = Path(self.temp.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        self.dest = self.root / 'destination'
        self.engine = Engine(self.root / 'jobs')
        (self.source / 'hello.txt').write_text('hello', encoding='utf-8')

    def tearDown(self):
        # TemporaryDirectory is confined to its fixture root; Python >=3.8 does
        # not traverse Windows junctions when removing directory trees.
        self.temp.cleanup()

    def move(self):
        return self.engine.migrate(self.source, self.dest)

    def test_desktop_batch_creates_separate_jobs_and_skips_completed_switches(self):
        codex = self.root / '.codex'
        t3 = self.root / '.t3'
        codex.mkdir()
        t3.mkdir()
        (codex / 'codex.txt').write_text('session')
        (t3 / 't3.txt').write_text('project')
        roots = (('Codex', codex), ('T3 Code', t3))
        with patch('codex_relocate.engine.desktop_data_roots', return_value=roots), patch.object(
                win, 'processes', return_value={}):
            result = self.engine.migrate_desktop_data(self.root)
            second = self.engine.migrate_desktop_data(self.root)
            self.engine.release(result['migrations'][0]['id'])
            self.engine.rollback(result['migrations'][1]['id'])
        self.assertEqual(len(result['migrations']), 2)
        self.assertEqual(second['already_moved'], [str(codex), str(t3)])
        self.assertEqual((codex / 'codex.txt').read_text(), 'session')
        self.assertEqual((t3 / 't3.txt').read_text(), 'project')
        self.assertTrue(is_link(codex))
        self.assertFalse(is_link(t3))

    def test_running_t3_blocks_batch_before_moving_codex(self):
        codex = self.root / '.codex'
        t3 = self.root / '.t3'
        codex.mkdir()
        t3.mkdir()
        roots = (('Codex', codex), ('T3 Code', t3))
        with patch('codex_relocate.engine.desktop_data_roots', return_value=roots), patch.object(
                win, 'processes', return_value={123: 'T3 Code (Beta).exe'}):
            with self.assertRaisesRegex(MigrationError, 'Close T3 Code'):
                self.engine.migrate_desktop_data(self.root)
        self.assertFalse(is_link(codex))
        self.assertFalse((self.root / 'Codex').exists())
        self.assertEqual(self.engine.jobs(), [])

    def test_codex_updater_socket_is_retained_until_release_and_never_copied(self):
        endpoint = self.source / 'app-server-daemon' / 'daemon-updater.sock'
        endpoint.parent.mkdir()
        # Windows Python does not expose AF_UNIX on every version. Create
        # a real socket reparse point using the native Winsock API.
        ws = c.WinDLL('ws2_32')
        ws.socket.restype = c.c_size_t
        ws.bind.argtypes = [c.c_size_t, c.c_void_p, c.c_int]
        ws.closesocket.argtypes = [c.c_size_t]
        startup = c.create_string_buffer(512)
        self.assertEqual(ws.WSAStartup(0x0202, startup), 0)
        try:
            listener = ws.socket(1, 1, 0)
            self.assertNotEqual(listener, c.c_size_t(-1).value)
            try:
                address = c.create_string_buffer(110)
                address[:2] = b'\x01\x00'
                encoded = os.fsencode(endpoint.name)
                address[2:2 + len(encoded)] = encoded
                cwd = Path.cwd()
                try:
                    os.chdir(endpoint.parent)
                    self.assertEqual(ws.bind(listener, address, len(address)), 0, ws.WSAGetLastError())
                finally:
                    os.chdir(cwd)
            finally:
                ws.closesocket(listener)
        finally:
            ws.WSACleanup()
        self.assertTrue(exists(endpoint))
        job = self.move()
        self.assertFalse(exists(self.dest / endpoint.relative_to(self.source)))
        self.assertTrue(exists(Path(job['backup']) / endpoint.relative_to(self.source)))
        self.engine.release(job['id'])
        self.assertFalse(exists(Path(job['backup'])))
        self.assertEqual((self.source / 'hello.txt').read_text(encoding='utf-8'), 'hello')

    def test_move_release_preserves_external_junction_and_named_stream(self):
        external = self.root / 'external'
        external.mkdir()
        (external / 'keep.txt').write_text('untouched')
        win.make_junction(self.source / 'external-link', external)
        (self.source / '空目录').mkdir()
        (self.source / '中文 😀.txt').write_text('数据', encoding='utf-8')
        with open(str(self.source / 'hello.txt') + ':metadata', 'wb') as f:
            f.write(b'named-stream')
        expected = content(snapshot(self.source))
        job = self.move()
        self.assertEqual(job['phase'], 'migrated')
        self.assertTrue(Path(job['backup']).exists())
        self.assertTrue(is_link(self.source))
        self.assertEqual(content(snapshot(self.dest)), expected)
        self.assertEqual((self.source / '中文 😀.txt').read_text(encoding='utf-8'), '数据')
        self.assertEqual(self.engine.release(job['id'])['phase'], 'released')
        self.assertFalse(exists(job['backup']))
        self.assertEqual((external / 'keep.txt').read_text(), 'untouched')
        self.assertEqual(self.engine.release(job['id'])['phase'], 'released')

    def test_existing_destination_and_overlapping_paths_refused(self):
        self.dest.mkdir()
        (self.dest / 'precious').write_text('keep')
        with self.assertRaises(MigrationError):
            self.move()
        self.assertEqual((self.dest / 'precious').read_text(), 'keep')
        with self.assertRaises(MigrationError):
            self.engine.migrate(self.source, self.source / 'nested')

    def test_changed_destination_blocks_release_and_rollback(self):
        job = self.move()
        (self.dest / 'hello.txt').write_text('new version')
        for op in (self.engine.release, self.engine.rollback):
            with self.assertRaises(MigrationError):
                op(job['id'])
        self.assertEqual((Path(job['backup']) / 'hello.txt').read_text(), 'hello')
        self.assertEqual((self.source / 'hello.txt').read_text(), 'new version')

    def test_added_staged_file_blocks_release(self):
        job = self.move()
        (Path(job['backup']) / 'unexpected').write_text('keep me')
        with self.assertRaises(MigrationError):
            self.engine.release(job['id'])
        self.assertTrue((Path(job['backup']) / 'unexpected').exists())

    def test_rollback_retains_destination(self):
        job = self.move()
        self.assertEqual(self.engine.rollback(job['id'])['phase'], 'rolled_back')
        self.assertFalse(is_link(self.source))
        self.assertEqual((self.dest / 'hello.txt').read_text(), 'hello')

    def test_junction_failure_restores_source_and_can_resume(self):
        with patch('codex_relocate.windows.make_junction', side_effect=OSError('injected')):
            with self.assertRaises(OSError):
                self.move()
        self.assertFalse(is_link(self.source))
        self.assertEqual((self.source / 'hello.txt').read_text(), 'hello')
        job = self.engine.jobs()[0]
        self.assertEqual(self.engine.resume(job['id'])['phase'], 'migrated')

    def test_interrupted_copy_between_files_resumes(self):
        (self.source / 'second.txt').write_text('second')
        original = win.copy_file
        calls = [0]
        def interrupted(s, d, **kwargs):
            calls[0] += 1
            if calls[0] == 2:
                raise OSError('interrupted')
            return original(s, d, **kwargs)
        with patch('codex_relocate.windows.copy_file', side_effect=interrupted):
            with self.assertRaises(OSError):
                self.move()
        job = self.engine.jobs()[0]
        self.assertEqual(job['phase'], 'copying')
        self.assertEqual(self.engine.resume(job['id'])['phase'], 'migrated')

    def test_owned_partial_copy_recovers_without_touching_source(self):
        def partial(s, d, **kwargs):
            Path(d).write_bytes(b'partial')
            raise OSError('power loss')
        with patch('codex_relocate.windows.copy_file', side_effect=partial):
            with self.assertRaises(OSError):
                self.move()
        self.assertFalse((self.dest / 'hello.txt').exists())
        self.assertEqual((self.source / 'hello.txt').read_text(), 'hello')
        job = self.engine.jobs()[0]
        self.assertEqual(self.engine.resume(job['id'])['phase'], 'migrated')
        self.assertEqual((self.dest / 'hello.txt').read_text(), 'hello')

    def test_cancel_during_copy_leaves_source_and_resumes(self):
        (self.source / 'second.txt').write_text('second')
        original = win.copy_file
        paused = False

        def pause_after_copy(source, destination, **kwargs):
            nonlocal paused
            original(source, destination, **kwargs)
            paused = True

        self.engine.paused = lambda: paused
        with patch.object(win, 'copy_file', side_effect=pause_after_copy):
            with self.assertRaises(MigrationPaused):
                self.move()
        self.assertFalse(is_link(self.source))
        self.assertEqual((self.source / 'hello.txt').read_text(), 'hello')
        paused = False
        job = self.engine.jobs()[0]
        self.assertEqual(self.engine.resume(job['id'])['phase'], 'migrated')

    def test_resume_removes_only_a_journal_owned_legacy_partial(self):
        with patch.object(self.engine, '_copy_tree', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                self.move()
        job = self.engine.load(self.engine.jobs()[0]['id'])
        partial = self.dest.parent / ('.relocate-part-' + job['id'])
        partial.write_bytes(b'old partial file')
        job['partial_identity'] = identity(partial)
        self.engine.save(job)
        self.assertEqual(self.engine.resume(job['id'])['phase'], 'migrated')
        self.assertFalse(partial.exists())
        self.assertEqual((self.source / 'hello.txt').read_text(), 'hello')

    def test_copy_journal_writes_are_constant(self):
        for index in range(140):
            (self.source / f'{index}.txt').write_text('entry')
        with patch.object(self.engine, 'save', wraps=self.engine.save) as save:
            self.move()
        self.assertLess(save.call_count, 10)

    def test_resume_refreshes_source_reuses_copies_and_preserves_conflicts(self):
        (self.source / 'keep.txt').write_text('same')
        (self.source / 'removed.txt').write_text('old')
        with patch.object(self.engine, '_copy_tree', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                self.move()
        for path in self.source.iterdir():
            win.copy_file(path, self.dest / path.name)
        kept_identity = identity(self.dest / 'keep.txt')
        (self.source / 'hello.txt').write_text('new source data')
        (self.source / 'removed.txt').unlink()
        job_id = self.engine.jobs()[0]['id']
        job = self.engine.resume(job_id)
        self.assertEqual(self.engine.load(job_id)['phase'], 'migrated')
        self.assertEqual(job['manifest']['hello.txt']['size'], len('new source data'))
        self.assertEqual(identity(self.dest / 'keep.txt'), kept_identity)
        self.assertFalse((self.dest / 'removed.txt').exists())
        self.assertEqual((self.source / 'hello.txt').read_text(), 'new source data')
        quarantine, = self.root.glob('.relocate-refresh-kept-*')
        self.assertEqual((quarantine / 'hello.txt').read_text(), 'hello')
        self.assertEqual((quarantine / 'removed.txt').read_text(), 'old')

    def test_resume_before_switch_recopies_only_changed_file(self):
        (self.source / 'keep.txt').write_text('same')
        with patch.object(win, 'make_junction', side_effect=OSError('blocked switch')):
            with self.assertRaises(OSError):
                self.move()
        job_id = self.engine.jobs()[0]['id']
        self.assertEqual(self.engine.load(job_id)['phase'], 'switch_pending')
        unchanged = identity(self.dest / 'keep.txt')
        (self.source / 'hello.txt').write_text('edited')
        with patch.object(win, 'copy_file', wraps=win.copy_file) as copy:
            self.assertEqual(self.engine.resume(job_id)['phase'], 'migrated')
        self.assertEqual([Path(call.args[0]).name for call in copy.call_args_list], ['hello.txt'])
        self.assertEqual(identity(self.dest / 'keep.txt'), unchanged)
        self.assertEqual((self.source / 'hello.txt').read_text(), 'edited')

    def test_fast_finish_reuses_staged_files_and_release_preserves_link_target(self):
        external = self.root / 'external'
        external.mkdir()
        (external / 'keep.txt').write_text('external')
        win.make_junction(self.source / 'external-link', external)
        original = win.make_junction

        def block_switch(link, target):
            if link == self.source:
                raise OSError('blocked switch')
            return original(link, target)

        with patch.object(win, 'make_junction', side_effect=block_switch):
            with self.assertRaises(OSError):
                self.move()
        job_id = self.engine.jobs()[0]['id']
        (self.source / 'hello.txt').write_text('latest T3 data')
        roots = (('Codex', self.root / 'codex'), ('T3 Code', self.source))
        with patch('codex_relocate.engine.desktop_data_roots', return_value=roots), patch.object(
                win, 'processes', return_value={}):
            job = self.engine.fast_finish(job_id)
            self.assertEqual(job['phase'], 'fast_migrated')
            self.assertEqual((self.source / 'hello.txt').read_text(), 'latest T3 data')
            self.assertTrue(Path(job['backup']).exists())
            self.assertTrue(is_link(self.dest / 'external-link'))
            self.assertEqual(self.engine.release(job_id)['phase'], 'released')
        self.assertEqual((external / 'keep.txt').read_text(), 'external')
        self.assertFalse(Path(job['backup']).exists())

    def test_release_interruption_resumes_without_touching_target(self):
        (self.source / 'second.txt').write_text('second')
        job = self.move()
        original = os.unlink
        calls = [0]
        def interrupted(path, *a, **kw):
            calls[0] += 1
            if calls[0] == 2:
                raise OSError('simulated interruption')
            return original(path, *a, **kw)
        with patch('codex_relocate.engine.os.unlink', side_effect=interrupted):
            with self.assertRaises(OSError):
                self.engine.release(job['id'])
        self.assertEqual(self.engine.load(job['id'])['phase'], 'releasing')
        self.assertEqual(self.engine.release(job['id'])['phase'], 'released')
        self.assertEqual((self.dest / 'second.txt').read_text(), 'second')

    def test_destination_replaced_by_junction_blocks_release(self):
        job = self.move()
        other = self.root / 'other'
        os.rename(self.dest, other)
        win.make_junction(self.dest, other)
        with self.assertRaises(MigrationError):
            self.engine.release(job['id'])
        self.assertTrue(Path(job['backup']).exists())

    def test_lock_prevents_concurrent_engine(self):
        with self.engine.locked():
            with self.assertRaises(MigrationError):
                self.move()

    def test_relative_escape_link_rejected(self):
        try:
            os.symlink('..\\outside', self.source / 'escape', target_is_directory=True)
        except OSError:
            self.skipTest('Developer Mode / symlink privilege unavailable')
        with self.assertRaises(MigrationError):
            self.move()

    def test_open_directory_handle_blocks_rename_without_data_loss(self):
        k = win.kernel()
        k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
        k.CreateFileW.restype = w.HANDLE
        k.CloseHandle.argtypes = [w.HANDLE]
        handle = k.CreateFileW(str(self.source), 0x80000000, 3, None, 3, 0x02000000, None)
        self.assertNotEqual(handle, c.c_void_p(-1).value)
        try:
            with self.assertRaises(MigrationError):
                self.move()
            self.assertEqual((self.source / 'hello.txt').read_text(), 'hello')
        finally:
            k.CloseHandle(handle)
        job = self.engine.jobs()[0]
        self.assertEqual(self.engine.resume(job['id'])['phase'], 'migrated')

    def test_long_path_and_internal_junction(self):
        p = self.source
        for _ in range(6):
            p = p / ('nested-' + 'x' * 40)
            os.mkdir(win.extended(p))
        with open(win.extended(p / 'data.txt'), 'w') as f:
            f.write('long path')
        win.make_junction(self.source / 'internal', p)
        job = self.move()
        self.engine.release(job['id'])
        with open(win.extended(self.source / 'internal' / 'data.txt')) as f:
            self.assertEqual(f.read(), 'long path')

    def test_persistent_sandbox_service_is_not_app(self):
        with patch('codex_relocate.windows.processes', return_value={1: 'codex-windows-sandbox-service.exe', 2: 'codex.exe'}):
            self.assertEqual(win.app_processes(), [{'pid': 2, 'name': 'codex.exe'}])

    def test_source_mutation_during_copy_prevents_switch(self):
        original = win.copy_file
        def mutate(s, d, **kwargs):
            original(s, d, **kwargs)
            Path(s).write_text('changed while copying')
        with patch('codex_relocate.windows.copy_file', side_effect=mutate):
            with self.assertRaises(MigrationError):
                self.move()
        self.assertFalse(is_link(self.source))
        self.assertEqual((self.source / 'hello.txt').read_text(), 'changed while copying')

    def test_corrupted_copy_prevents_switch(self):
        def corrupt(s, d, **kwargs):
            Path(d).write_text('other')
        with patch('codex_relocate.windows.copy_file', side_effect=corrupt):
            with self.assertRaises(MigrationError):
                self.move()
        self.assertFalse(is_link(self.source))
        self.assertEqual((self.source / 'hello.txt').read_text(), 'hello')

    def test_changed_stream_blocks_release(self):
        job = self.move()
        with open(str(self.dest / 'hello.txt') + ':new-stream', 'w') as f:
            f.write('new data')
        with self.assertRaises(MigrationError):
            self.engine.release(job['id'])
        self.assertTrue(Path(job['backup']).exists())

    def test_resume_after_crash_between_rename_and_junction(self):
        with patch('codex_relocate.windows.make_junction', side_effect=OSError('injected')):
            with self.assertRaises(OSError):
                self.move()
        job = self.engine.jobs()[0]
        os.rename(self.source, job['backup'])
        self.assertEqual(self.engine.resume(job['id'])['phase'], 'migrated')

    def test_resume_interrupted_rollback(self):
        job = self.move()
        self.engine.save(job, 'rollback_pending')
        os.rmdir(self.source)
        self.assertEqual(self.engine.resume(job['id'])['phase'], 'rolled_back')
        self.assertEqual((self.source / 'hello.txt').read_text(), 'hello')

    def test_insufficient_space_leaves_source_untouched(self):
        usage = __import__('shutil').disk_usage(self.root)
        with patch('codex_relocate.engine.shutil.disk_usage', return_value=type(usage)(100, 99, 1)):
            with self.assertRaises(MigrationError):
                self.move()
        self.assertFalse(self.dest.exists())

    def test_link_ancestor_refused(self):
        alias = self.root / 'alias'
        win.make_junction(alias, self.source)
        with self.assertRaises(MigrationError):
            self.engine.migrate(alias, self.dest)

    def test_directory_named_stream_refused(self):
        with open(str(self.source) + ':metadata', 'w') as f:
            f.write('directory stream')
        with self.assertRaises(MigrationError):
            self.move()

    def test_readonly_file_release(self):
        import stat
        os.chmod(self.source / 'hello.txt', stat.S_IREAD)
        job = self.move()
        self.assertEqual(self.engine.release(job['id'])['phase'], 'released')
        self.assertEqual((self.source / 'hello.txt').read_text(), 'hello')

    def test_diagnostic_identifies_our_open_directory(self):
        k = win.kernel()
        k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
        k.CreateFileW.restype = w.HANDLE
        k.CloseHandle.argtypes = [w.HANDLE]
        handle = k.CreateFileW(str(self.source), 0x80000000, 3, None, 3, 0x02000000, None)
        self.assertNotEqual(handle, c.c_void_p(-1).value)
        try:
            result = win.diagnose(self.source)
            self.assertFalse(result.get('incomplete'), result)
            self.assertTrue(any(h['pid'] == os.getpid() for h in result['handles']), result)
        finally:
            k.CloseHandle(handle)

    def test_diagnostic_timeout_is_explicitly_incomplete(self):
        import subprocess
        with patch('codex_relocate.windows.subprocess.run', side_effect=subprocess.TimeoutExpired('probe', 20)):
            self.assertTrue(win.diagnose(self.source)['incomplete'])

    def test_short_path_alias_does_not_bypass_overlap_check(self):
        k = win.kernel()
        k.GetShortPathNameW.argtypes = [w.LPCWSTR, w.LPWSTR, w.DWORD]
        buf = c.create_unicode_buffer(32768)
        self.assertTrue(k.GetShortPathNameW(str(self.source), buf, len(buf)))
        short = Path(buf.value)
        self.assertEqual(full(short), full(self.source))
        with self.assertRaises(MigrationError):
            self.engine.migrate(self.source, short / 'nested-target')


if __name__ == '__main__':
    unittest.main()
