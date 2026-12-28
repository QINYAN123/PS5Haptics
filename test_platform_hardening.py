"""PS5Haptics 平台安全、原子更新与音频诊断加固单元测试。

覆盖范围：
1. updater.py：清单校验、_update_backup 备份、回滚逻辑、KEEP 保护与残留清理
2. takeover.py：HidHide 默认不越界恢复、回执精准撤销、force_all 谨慎处理 cloak、ViGEm 发送返回值核验
3. ds_hid.py & pad_input.py：close() 释放回执、SendInput 返回 0 失败追踪且不误标释放
4. speaker_safety.py / ds_audio.py / pad_speaker.py：分路限幅统计、ch3/ch4 不受影响、PortAudio 状态分离、dropped_blocks 与非阻塞关闭
5. selfcheck.py / deps.py / sysfix.py：跳过检测项诚实汇总、本地安装包 SHA-256 拒绝、pnputil 禁用失败不误启用
"""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import zipfile

import numpy as np

import deps
import ds_audio
import ds_hid
import pad_input
import pad_speaker
import selfcheck
import speaker_safety
import sysfix
import takeover
import updater


def _make_zip(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return buf.getvalue()


class UpdaterHardeningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_keep_contains_user_dirs_and_rejects_empty_tree(self):
        for name in ('traces', 'covers', 'mods', 'config.json'):
            self.assertIn(name, updater.KEEP)

        empty_internal_zip = self.root / 'empty_internal.zip'
        empty_internal_zip.write_bytes(_make_zip({
            'app/PS5Haptics.exe': b'exe',
            'app/_internal/': b'',
        }))
        with self.assertRaises(RuntimeError):
            updater.prepare(empty_internal_zip, target=self.root / 't1', pid=os.getpid())

        empty_exe_zip = self.root / 'empty_exe.zip'
        empty_exe_zip.write_bytes(_make_zip({
            'app/PS5Haptics.exe': b'',
            'app/_internal/a.dll': b'dll',
        }))
        with self.assertRaises(RuntimeError):
            updater.prepare(empty_exe_zip, target=self.root / 't2', pid=os.getpid())

    def test_prepare_generates_manifest_backup_and_rollback_script(self):
        zip_path = self.root / 'update.zip'
        zip_path.write_bytes(_make_zip({
            'app/PS5Haptics.exe': (b'N' * 8201),
            'app/_internal/core.dll': b'new dll',
            'app/config.json': b'default cfg',
            'app/mods/sample.txt': b'default mod',
        }))
        target = self.root / 'app'
        target.mkdir()
        script = updater.prepare(zip_path, target=target, pid=os.getpid())
        try:
            manifest = (script.parent / 'update-manifest.txt').read_text('utf-8').splitlines()
            self.assertIn('PS5Haptics.exe', manifest)
            self.assertIn('_internal/core.dll', manifest)
            self.assertNotIn('config.json', manifest)
            self.assertNotIn('mods/sample.txt', manifest)
            body = script.read_text('utf-8-sig')
            self.assertIn('_update_backup', body)
            self.assertIn('Test-AppTree', body)
            self.assertIn('回滚', body)
            self.assertIn('update-log.txt', body)
            self.assertIn("'mods'", body)
        finally:
            if script.parent.exists():
                import shutil
                shutil.rmtree(script.parent, ignore_errors=True)

    @unittest.skipUnless(os.name == 'nt', '需要 Windows PowerShell 与 robocopy')
    def test_real_update_cleans_stale_manifest_files_and_keeps_user_data(self):
        target = self.root / 'live_app'
        (target / '_internal').mkdir(parents=True)
        (target / 'mods').mkdir()
        (target / 'PS5Haptics.exe').write_bytes((b'O' * 8192))
        (target / '_internal' / 'core.dll').write_bytes(b'old dll')
        (target / '_internal' / 'stale.dll').write_bytes(b'removed in new')
        (target / '_internal' / 'user_custom.txt').write_bytes(b'unknown user file')
        (target / 'config.json').write_bytes(b'my config')
        (target / 'mods' / 'my_mod.pak').write_bytes(b'my mod')
        (target / 'update-manifest.txt').write_text('PS5Haptics.exe\n_internal/core.dll\n_internal/stale.dll\n', 'utf-8')

        zip_path = self.root / 'update.zip'
        zip_path.write_bytes(_make_zip({
            'app/PS5Haptics.exe': (b'N' * 8201),
            'app/_internal/core.dll': b'new dll',
            'app/config.json': b'pkg default',
            'app/mods/my_mod.pak': b'pkg mod',
        }))
        with subprocess.Popen(['cmd', '/c', 'exit', '0']) as proc:
            proc.wait()
            pid = proc.pid
        script = updater.prepare(zip_path, target=target, pid=pid)
        runner = self.root / 'run_ok.ps1'
        runner.write_text(
            'function Start-Process { param($FilePath,$WorkingDirectory,[switch]$PassThru) if ($PassThru) { return [Diagnostics.Process]::GetCurrentProcess() } }\n'
            + "& '" + str(script).replace("'", "''") + "'\n", 'utf-8-sig')
        subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(runner)],
                       capture_output=True, check=True, timeout=15)
        self.assertEqual((target / 'PS5Haptics.exe').read_bytes(), (b'N' * 8201))
        self.assertEqual((target / '_internal' / 'core.dll').read_bytes(), b'new dll')
        self.assertFalse((target / '_internal' / 'stale.dll').exists())
        self.assertEqual((target / '_internal' / 'user_custom.txt').read_bytes(), b'unknown user file')
        self.assertEqual((target / 'config.json').read_bytes(), b'my config')
        self.assertEqual((target / 'mods' / 'my_mod.pak').read_bytes(), b'my mod')
        self.assertTrue((target / 'traces' / 'update-log.txt').exists())
        self.assertFalse(list(self.root.glob('live_app_update_backup*')))
        self.assertFalse(script.parent.exists())
        self.assertFalse(zip_path.exists())

    @unittest.skipUnless(os.name == 'nt', '需要 Windows PowerShell')
    def test_rollback_when_forward_copy_fails(self):
        target = self.root / 'rollback_app'
        (target / '_internal').mkdir(parents=True)
        (target / 'mods').mkdir()
        (target / 'PS5Haptics.exe').write_bytes((b'O' * 8192))
        (target / '_internal' / 'core.dll').write_bytes(b'old dll')
        (target / 'config.json').write_bytes(b'keep cfg')
        (target / 'mods' / 'keep.mod').write_bytes(b'keep mod')

        zip_path = self.root / 'bad_copy.zip'
        zip_path.write_bytes(_make_zip({
            'app/PS5Haptics.exe': (b'X' * 8202),
            'app/_internal/core.dll': b'half new dll',
            'app/_internal/added_new.dll': b'should be removed',
        }))
        with subprocess.Popen(['cmd', '/c', 'exit', '0']) as proc:
            proc.wait()
            pid = proc.pid
        script = updater.prepare(zip_path, target=target, pid=pid)
        runner = self.root / 'run_fail.ps1'
        # 模拟第 1 次 robocopy（备份）成功，第 2 次（覆写新版本，且写入了部分新文件）失败返回 16，第 3 次（回滚）成功
        runner.write_text(
            "$global:calls = 0\n"
            "function Start-Process { param($FilePath,$WorkingDirectory,[switch]$PassThru) if ($PassThru) { return [Diagnostics.Process]::GetCurrentProcess() } }\n"
            "function robocopy.exe {\n"
            "    $global:calls++\n"
            "    $src = $args[0]; $dst = $args[1]\n"
            "    if ($global:calls -eq 2) {\n"
            "        Copy-Item -LiteralPath (Join-Path $src 'PS5Haptics.exe') -Destination (Join-Path $dst 'PS5Haptics.exe') -Force\n"
            "        Copy-Item -LiteralPath (Join-Path $src '_internal\\added_new.dll') -Destination (Join-Path $dst '_internal\\added_new.dll') -Force\n"
            "        $global:LASTEXITCODE = 16\n"
            "        return\n"
            "    }\n"
            "    $real = (Get-Command robocopy.exe -CommandType Application).Source\n"
            "    & $real @args\n"
            "}\n"
            + "& '" + str(script).replace("'", "''") + "'\n", 'utf-8-sig')
        subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(runner)],
                       capture_output=True, check=True, timeout=15)
        self.assertEqual((target / 'PS5Haptics.exe').read_bytes(), (b'O' * 8192))
        self.assertEqual((target / '_internal' / 'core.dll').read_bytes(), b'old dll')
        self.assertFalse((target / '_internal' / 'added_new.dll').exists())
        self.assertEqual((target / 'config.json').read_bytes(), b'keep cfg')
        self.assertEqual((target / 'mods' / 'keep.mod').read_bytes(), b'keep mod')
        log_text = (target / 'traces' / 'update-log.txt').read_text('utf-8')
        self.assertIn('回滚', log_text)
        self.assertEqual(len(list(self.root.glob('rollback_app_update_backup*'))), 1)


    def _tree(self):
        live = self.root / "中文 (备份) O'Brien"
        (live / '_internal' / '原有空目录').mkdir(parents=True)
        (live / 'PS5Haptics.exe').write_bytes(b'O' * 8192)
        (live / '_internal/old.dll').write_bytes(b'old')
        return live

    def _attempt(self, live, files=None, launch='', tamper=None):
        package = self.root / '包 (1).zip'
        files = files or {'PS5Haptics.exe': b'N' * 8201, '_internal/new/sub/core.dll': b'new'}
        package.write_bytes(_make_zip(files))
        script = updater.prepare(package, target=live, pid=2147483647)
        self.addCleanup(__import__('shutil').rmtree, script.parent, True)
        if tamper:
            tamper(script)
        runner = self.root / '测试 (运行).ps1'
        quote = lambda p: "'" + str(p).replace("'", "''") + "'"
        runner.write_text(
            "$ErrorActionPreference='Stop'\n"
            "if ($PSVersionTable.PSVersion.Major -ne 5) { exit 88 }\n"
            "$tokens=$null; $errs=$null\n"
            "[void][Management.Automation.Language.Parser]::ParseFile(" + quote(script) + ",[ref]$tokens,[ref]$errs)\n"
            "if ($errs.Count) { Write-Output $errs; exit 89 }\n"
            + launch + "\n& " + quote(script) + "\nexit $LASTEXITCODE\n", 'utf-8-sig')
        proc = subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(runner)],
                              capture_output=True, timeout=25)
        log_path = live / 'traces/update-log.txt'
        return proc.returncode, (log_path.read_text('utf-8-sig') if log_path.exists() else '')

    def test_retry_preserves_unique_backups_and_aborts_on_damaged_live(self):
        live = self._tree()
        histories = []
        stub = "function Start-Process { param($FilePath,$WorkingDirectory,[switch]$PassThru) if ($PassThru) { throw '模拟启动失败' } }"
        for _ in range(2):
            code, log = self._attempt(live, launch=stub)
            self.assertEqual(code, 1, log)
            self.assertIn('完整回滚', log)
            backups = set(self.root.glob(live.name + '_update_backup*'))
            self.assertEqual(len(backups), len(histories) + 1)
            created, = backups.difference(histories)
            histories.append(created)
            self.assertEqual((live / 'PS5Haptics.exe').read_bytes(), b'O' * 8192)
            self.assertTrue((live / '_internal/原有空目录').is_dir())
            self.assertFalse((live / '_internal/new').exists())
            self.assertFalse((live / 'update-manifest.txt').exists())
        (live / 'PS5Haptics.exe').write_bytes(b'!')
        code, log = self._attempt(live, launch=stub)
        self.assertEqual(code, 1, log)
        self.assertIn('现役目录不完整', log)
        self.assertEqual(set(histories), set(self.root.glob(live.name + '_update_backup*')))
        for bk in histories:
            self.assertEqual((bk / 'PS5Haptics.exe').read_bytes(), b'O' * 8192)

    def test_rejects_one_byte_exe_and_unsafe_manifest_without_copy(self):
        live = self._tree()
        outside = self.root / '保留.txt'
        outside.write_bytes(b'keep')
        code, log = self._attempt(live, {'PS5Haptics.exe': b'X', '_internal/junk': b'x'})
        self.assertEqual(code, 1, log)
        self.assertIn('新包校验失败', log)
        def bad_manifest(script):
            with (script.parent / 'update-manifest.txt').open('a', encoding='utf-8') as f:
                f.write('../保留.txt\n')
        code, log = self._attempt(live, tamper=bad_manifest)
        self.assertEqual(code, 1, log)
        self.assertIn('非法相对路径', log)
        self.assertEqual(outside.read_bytes(), b'keep')
        self.assertFalse(list(self.root.glob(live.name + '_update_backup*')))

    def test_real_nonzero_exit_restores_old_manifest_and_backup(self):
        live = self._tree()
        old = b'PS5Haptics.exe\n_internal/old.dll\n'
        (live / 'update-manifest.txt').write_bytes(old)
        # where.exe 不带搜索参数会非零退出，真实验证启动回执；网页仅记录，不打开浏览器。
        exe = Path(os.environ['SystemRoot']) / 'System32/where.exe'
        stub = ("function Start-Process { param($FilePath,$WorkingDirectory,[switch]$PassThru) "
                "if ($PassThru) { Microsoft.PowerShell.Management\\Start-Process -FilePath $FilePath "
                "-WorkingDirectory $WorkingDirectory -WindowStyle Hidden -PassThru -ErrorAction Stop } }")
        code, log = self._attempt(live, {'PS5Haptics.exe': exe.read_bytes(), '_internal/new/sub/file.txt': b'x'}, stub)
        self.assertEqual(code, 1, log)
        self.assertIn('新版启动后异常退出', log)
        self.assertIn('完整回滚', log)
        self.assertEqual((live / 'update-manifest.txt').read_bytes(), old)
        self.assertEqual((live / '_internal/old.dll').read_bytes(), b'old')
        self.assertFalse((live / '_internal/new').exists())

    def test_post_copy_manifest_and_exe_size_checked(self):
        live = self._tree()
        for mode in ('truncate', 'missing'):
            def simulated(src):
                return ("$global:copies=0\nfunction robocopy.exe { $global:copies++; $dst=$args[1]; "
                        "& (Get-Command robocopy.exe -CommandType Application).Source @args; $rc=$LASTEXITCODE; "
                        "if ($global:copies -eq 2) { " + src + " }; $global:LASTEXITCODE=$rc }\n"
                        "function Start-Process { param($FilePath,$WorkingDirectory,[switch]$PassThru) }")
            corrupt = ("[IO.File]::WriteAllBytes((Join-Path $dst 'PS5Haptics.exe'),[byte[]]::new(5000))" if mode == 'truncate'
                       else "[IO.File]::Delete((Join-Path $dst '_internal/new/sub/core.dll'))")
            code, log = self._attempt(live, launch=simulated(corrupt))
            self.assertEqual(code, 1, log)
            self.assertIn('新树清单或文件大小不符', log)
            self.assertEqual((live / 'PS5Haptics.exe').read_bytes(), b'O' * 8192)
            self.assertFalse((live / '_internal/new').exists())

    def test_log_io_failure_does_not_block_rollback(self):
        live = self._tree()
        stub = (
            "function Add-Content { throw '模拟目标盘已满日志写入失败' }\n"
            "function Start-Process { param($FilePath,$WorkingDirectory,[switch]$PassThru) "
            "if ($PassThru) { throw '模拟新版启动失败' } }"
        )
        code, _ = self._attempt(live, launch=stub)
        self.assertEqual(code, 1)
        self.assertEqual((live / 'PS5Haptics.exe').read_bytes(), b'O' * 8192)
        self.assertFalse((live / '_internal/new').exists())
        self.assertTrue(list(self.root.glob(live.name + '_update_backup*')))


class TakeoverHardeningTests(unittest.TestCase):
    def test_chinese_locale_aliases(self):
        import ctypes
        import i18n
        self.addCleanup(i18n.set_lang, i18n.LANG)
        for lid, tag in ((0x1004, 'zh'), (0x0804, 'zh'), (0x0C04, 'zh-TW'), (0x0404, 'zh-TW'), (0x1404, 'zh-TW')):
            with patch.object(ctypes.windll.kernel32, 'GetUserDefaultUILanguage', return_value=lid):
                self.assertEqual(i18n.system_lang(), tag)
        for tag in ('zh-HK', 'zh_HK', 'zh-MO', 'zh_MO'):
            i18n.set_lang(tag)
            self.assertEqual(i18n.LANG, 'zh-TW')

    def test_bad_registered_path_leaves_third_party_cloak_intact(self):
        original = Path.resolve
        bad = []
        def resolve(p, *args, **kwargs):
            if str(p).lower().endswith('other.exe'):
                bad.append(str(p))
                raise OSError('模拟注册项路径不可用')
            return original(p, *args, **kwargs)
        with patch.object(Path, 'resolve', resolve):
            self.test_repair_pad_force_all_respects_other_apps_before_cloak_off()
        self.assertTrue(bad)


    def test_repair_pad_does_not_touch_third_party_hidhide_by_default(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            calls = []
            logs = []
            fake_cli = root / 'HidHideCLI.exe'
            fake_cli.write_bytes(b'')
            dev_list = '--dev-hide "HID\\VID_054C&PID_0CE6&MI_03\\7&123&0&0000"\n'

            def fake_hh(self, *args):
                calls.append(args)
                if args == ('--dev-list',):
                    return dev_list
                return ''

            with patch.object(takeover, 'ROOT', root), \
                 patch('deps.hidhide_cli', return_value=fake_cli), \
                 patch.object(takeover.Isolation, 'hh', fake_hh), \
                 patch('xds._cleanup_orphan_hosts', return_value=False):
                msg = takeover.repair_pad(log=logs.append)
            self.assertIn('非本程序登记', msg)
            self.assertEqual(calls, [('--dev-list',)])
            self.assertFalse(any('--dev-unhide' in c or '--cloak-off' in c for c in calls))

    def test_repair_pad_restores_own_receipt_only(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_cli = root / 'HidHideCLI.exe'
            fake_cli.write_bytes(b'')
            own_dev = 'HID\\VID_054C&PID_0CE6&MI_03\\own&0000'
            other_dev = 'HID\\VID_054C&PID_0DF2&MI_03\\third&0000'
            receipt = {'cli': str(fake_cli), 'devices': [own_dev], 'apps': [], 'restore_cloak_off': True, 'restore_inv_on': False}
            (root / 'isolation-restore.json').write_text(json.dumps(receipt), 'utf-8')
            calls = []

            def fake_hh(self, *args):
                calls.append(args)
                if args == ('--inv-state', '--cloak-state', '--dev-list', '--app-list'):
                    return f'--inv-off\n--cloak-off\n--dev-hide "{other_dev}"\n'
                if args == ('--dev-list',):
                    return f'--dev-hide "{other_dev}"\n'
                return ''

            with patch.object(takeover, 'ROOT', root), \
                 patch('deps.hidhide_cli', return_value=fake_cli), \
                 patch.object(takeover.Isolation, 'hh', fake_hh), \
                 patch('xds._cleanup_orphan_hosts', return_value=False):
                msg = takeover.repair_pad(log=lambda _m: None)
            self.assertIn('已撤销上次的隐藏记录', msg)
            self.assertIn('非本程序登记', msg)
            self.assertFalse((root / 'isolation-restore.json').exists())
            unhides = [c for c in calls if '--dev-unhide' in c]
            self.assertEqual(unhides, [('--dev-unhide', own_dev, '--cloak-off')])

    def test_repair_pad_force_all_respects_other_apps_before_cloak_off(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_cli = root / 'HidHideCLI.exe'
            fake_cli.write_bytes(b'')
            pad_dev = 'HID\\VID_054C&PID_0CE6&MI_03\\pad&0000'
            calls = []

            def fake_hh(self, *args):
                calls.append(args)
                if args == ('--dev-list',):
                    return f'--dev-hide "{pad_dev}"\n'
                if args == ('--inv-state', '--cloak-state', '--app-list'):
                    return '--inv-off\n--cloak-on\n--app-reg "C:\\OtherTool\\other.exe"\n'
                return ''

            with patch.object(takeover, 'ROOT', root), \
                 patch('deps.hidhide_cli', return_value=fake_cli), \
                 patch.object(takeover.Isolation, 'hh', fake_hh), \
                 patch('xds._cleanup_orphan_hosts', return_value=False):
                msg = takeover.repair_pad(log=lambda _m: None, force_all=True)
            self.assertIn('取消隐藏 1 个手柄接口', msg)
            self.assertIn(('--dev-unhide', pad_dev), calls)
            self.assertFalse(any('--cloak-off' in c for c in calls))

    def test_vigem_forward_checks_return_code(self):
        rep = bytes(64)
        ds4 = takeover.VirtualDS4.__new__(takeover.VirtualDS4)
        ds4.client = ds4.target = 1
        ds4.counter = ds4.updates = ds4.send_errors = 0
        ds4.dll = SimpleNamespace(vigem_target_ds4_update_ex_ptr=lambda *_: 0xE0000001)
        self.assertFalse(ds4.forward(rep))
        self.assertEqual(ds4.updates, 0)
        self.assertEqual(ds4.send_errors, 1)
        ds4.dll.vigem_target_ds4_update_ex_ptr = lambda *_: takeover.OK
        self.assertTrue(ds4.forward(rep))
        self.assertEqual(ds4.updates, 1)
        self.assertEqual(ds4.send_errors, 1)

        x360 = takeover.VirtualX360.__new__(takeover.VirtualX360)
        x360.client = x360.target = 1
        x360.updates = x360.send_errors = 0
        x360.dll = SimpleNamespace(vigem_target_x360_update=lambda *_: 0xE0000002)
        self.assertFalse(x360.forward(rep))
        self.assertEqual(x360.updates, 0)
        self.assertEqual(x360.send_errors, 1)
        x360.dll.vigem_target_x360_update = lambda *_: takeover.OK
        self.assertTrue(x360.forward(rep))
        self.assertEqual(x360.updates, 1)
        self.assertEqual(x360.send_errors, 1)


class HidAndInputHardeningTests(unittest.TestCase):
    def _fake_hid(self, write_fn):
        h = ds_hid.DualSenseHID.__new__(ds_hid.DualSenseHID)
        h.reader_stop = threading.Event()
        h.reader = None
        h.lock = threading.Lock()
        h.recovering = threading.Event()
        h.last = ('prev', 'prev')
        h.last_write = 0.0
        h.last_release_confirmed = None
        h.closed = False
        h.dev = SimpleNamespace(
            write=write_fn,
            close=lambda: setattr(h, 'closed', True),
        )
        return h

    def test_dualsense_close_reports_release_status_and_closes_handle(self):
        h_fail = self._fake_hid(lambda _rep: 0)
        with patch.object(ds_hid.time, 'sleep', lambda _s: None):
            ok = h_fail.close()
        self.assertFalse(ok)
        self.assertFalse(h_fail.last_release_confirmed)
        self.assertTrue(h_fail.closed)

        h_ok = self._fake_hid(lambda rep: len(rep))
        ok = h_ok.close()
        self.assertTrue(ok)
        self.assertTrue(h_ok.last_release_confirmed)
        self.assertTrue(h_ok.closed)

    def test_send_target_event_checks_sendinput_count(self):
        fake_u32 = SimpleNamespace(
            SendInput=MagicMock(return_value=0),
            MapVirtualKeyW=MagicMock(return_value=0x1E),
        )
        with patch.object(pad_input.C, 'windll', SimpleNamespace(user32=fake_u32)):
            self.assertFalse(pad_input._send_target_event('key:A', True))
            self.assertFalse(pad_input._send_target_event('mouse:left', False))
        fake_u32.SendInput.return_value = 1
        with patch.object(pad_input.C, 'windll', SimpleNamespace(user32=fake_u32)):
            self.assertTrue(pad_input._send_target_event('key:A', True))

    def test_key_output_tracks_errors_and_keeps_failed_release_held(self):
        def sender(target, pressed):
            if pressed:
                return True
            return False  # 模拟释放时 SendInput 返回 0

        ko = pad_input.KeyOutput(sender=sender)
        ko.sync({'key:A'})
        ko.sync(set())
        ko._q.join() if hasattr(ko._q, 'all_tasks_done') and ko._q.unfinished_tasks == 0 else time.sleep(0.05)
        self.assertGreaterEqual(ko.send_errors, 1)
        self.assertIn('key:A', ko._held)
        ko.close()
        self.assertGreaterEqual(ko.send_errors, 2)


class AudioHardeningTests(unittest.TestCase):
    def test_speaker_safety_tracks_by_source_and_resets_period_only(self):
        s = speaker_safety.SpeakerSafety()
        t = np.arange(480) / 48000.0
        loud = (2.0 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32)
        quiet = (0.05 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32)
        s.process(loud, source='native')
        s.process(quiet, source='cue')
        self.assertIn('native', s.by_source)
        self.assertIn('cue', s.by_source)
        self.assertGreater(s.by_source['native']['limited'], 0)
        self.assertLess(s.by_source['native']['min_gain'], 0.9)
        self.assertEqual(s.by_source['cue']['samples'], 480)
        self.assertGreater(s.by_source['native']['peak_in'], 1.5)
        summary = s.stats_summary()
        self.assertIn('native:', summary)
        self.assertIn('dB', summary)
        total_limited = s.limited_samples
        s.reset_period_stats()
        self.assertEqual(s.by_source, {})
        self.assertEqual(s.limited_samples, total_limited)
        self.assertEqual(s.stats_summary(), '无')

    def test_haptic_out_separates_pa_flags_and_preserves_grip_channels(self):
        out = ds_audio.HapticOut.__new__(ds_audio.HapticOut)
        out.lock = threading.Lock()
        out.xruns = 0
        out.overruns = 0
        out.pa_underflows = 0
        out.pa_overflows = 0
        out.failure = None
        out.edge = False
        out.output_peak = 0.0
        out.speaker_safety = speaker_safety.SpeakerSafety()
        out._use_ring = True
        out._buf = np.zeros((ds_audio.HapticOut.RING_CAPACITY, 4), np.float32)
        out._rpos = out._wpos = out._count = 0
        out._primed = False
        out._last_spk = 0.0
        out._last_grip = (0.0, 0.0)
        out._started_at = out._last_cb = time.monotonic()
        out.stream = None

        left = np.linspace(-0.8, 0.8, 240, dtype=np.float32)
        right = -left
        out.feed(left, right, np.full(240, 3.0, dtype=np.float32), source='voice')
        np.testing.assert_array_equal(out._buf[:240, 2], left)
        np.testing.assert_array_equal(out._buf[:240, 3], right)
        self.assertIn('voice', out.speaker_safety.by_source)

        flags = getattr(ds_audio.pa, 'paOutputUnderflow', 0x04) | getattr(ds_audio.pa, 'paOutputOverflow', 0x08)
        out._callback(None, 480, None, flags)
        self.assertEqual(out.pa_underflows, 1)
        self.assertEqual(out.pa_overflows, 1)
        self.assertEqual(out.xruns, 0)  # 未启动 prebuffer 不算软件环欠载

    def test_pad_speaker_dropped_blocks_and_nonblocking_close(self):
        tap = pad_speaker.PadSpeakerTap('real', lambda _m: None, threading.Event())
        for _ in range(15):
            tap.buf.append(np.ones(480, dtype=np.float32))
            tap.n += 480
        tap.pull(480)
        self.assertGreater(tap.dropped_blocks, 0)

        # 模拟一个阻塞的采集线程，确认 close(wait=False) 立即返回而不卡主循环
        unblock = threading.Event()

        class BlockingTap(pad_speaker.PadSpeakerTap):
            def run(self):
                unblock.wait(2.0)

        bt = BlockingTap('real', lambda _m: None, threading.Event())
        bt.start()
        t0 = time.monotonic()
        bt.close(wait=False)
        elapsed = time.monotonic() - t0
        unblock.set()
        bt.join(1.0)
        self.assertLess(elapsed, 0.05)


class DiagnosticsAndDepsHardeningTests(unittest.TestCase):
    def test_selfcheck_reports_skipped_checks_honestly(self):
        def boom(*_args, **_kwargs):
            raise RuntimeError('设备权限不足')

        with patch.object(selfcheck, '_drivers', boom), \
             patch.object(selfcheck, '_hidhide', lambda *_: None), \
             patch.object(selfcheck, '_pads', lambda *_: True), \
             patch.object(selfcheck, '_audio', lambda *_: None), \
             patch.object(selfcheck, '_intel', lambda *_: None), \
             patch.object(selfcheck, '_ww', lambda *_: None):
            problems, report = selfcheck.collect()
        self.assertEqual(problems, [])
        self.assertNotIn('没有发现明显问题。', report)
        self.assertIn('未能检测', report)
        self.assertIn('驱动状态', report)

    def test_deps_rejects_local_installer_with_bad_sha256(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            fake_exe = d / 'ViGEmBus_1.22.0_x64_x86_arm64.exe'
            fake_exe.write_bytes(b'tampered binary')
            logs = []
            ok_sha, actual, expected = deps.verify_installer_sha256('vigem', fake_exe)
            self.assertFalse(ok_sha)
            self.assertEqual(actual, hashlib.sha256(b'tampered binary').hexdigest())
            self.assertEqual(expected, deps.OFFICIAL['vigem'][1])

            with patch.object(deps, 'installer_dir', return_value=d), \
                 patch.object(deps.subprocess, 'run') as mock_run:
                res = deps.install('vigem', log=logs.append)
            self.assertFalse(res)
            mock_run.assert_not_called()
            self.assertTrue(any('SHA-256' in m for m in logs))

    def test_sysfix_guard_only_reenables_actually_disabled_devices(self):
        devs = [
            ('INTEL\\DEV_1', 'Intel USB Audio 1', 'OK'),
            ('INTEL\\DEV_2', 'Intel USB Audio 2', 'OK'),
            ('INTEL\\DEV_3', 'Intel USB Audio 3', 'Error'),
        ]
        cmds = []

        def fake_run(cmd):
            cmds.append(cmd)
            if cmd == ['pnputil', '/disable-device', 'INTEL\\DEV_2']:
                return SimpleNamespace(returncode=5)  # 禁用失败
            return SimpleNamespace(returncode=0)

        res = sysfix.guard_offload_devices(
            1234,
            get_devices=lambda: devs,
            run_cmd=fake_run,
            wait_fn=lambda _pid: None,
        )
        self.assertEqual(res['disabled'], ['INTEL\\DEV_1'])
        self.assertEqual(res['disable_failed'], [('INTEL\\DEV_2', 5)])
        self.assertEqual(res['enable_failed'], [])
        self.assertEqual(cmds, [
            ['pnputil', '/disable-device', 'INTEL\\DEV_1'],
            ['pnputil', '/disable-device', 'INTEL\\DEV_2'],
            ['pnputil', '/enable-device', 'INTEL\\DEV_1'],
        ])


if __name__ == '__main__':
    unittest.main(verbosity=2)
