"""只读验证发布前置条件，不执行打包或复制。"""
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from release import build_release as build


class ReleaseChecks(unittest.TestCase):
    def test_preflight_precedes_any_output_change(self):
        with patch.object(build, 'validate_dist', side_effect=RuntimeError('stale')), \
                patch.object(build, 'OUT') as out:
            with self.assertRaisesRegex(RuntimeError, 'stale'):
                build.main()
            out.exists.assert_not_called()
            out.mkdir.assert_not_called()

    def test_missing_exe_and_unreadable_archive(self):
        folder = Path('dist/PS5Haptics')
        with patch.object(Path, 'is_file', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'PS5Haptics.exe'):
                build.validate_dist(folder, '2.7.0')
        with patch.object(Path, 'is_file', return_value=True), \
                patch.object(build, '_read_bundle', side_effect=ValueError('bad PYZ')):
            with self.assertRaisesRegex(RuntimeError, 'bad PYZ'):
                build.validate_dist(folder, '2.7.0')

    def test_embedded_version_modules_and_model(self):
        bundle = Mock()
        modules = {'ds_endpoint_guard', 'ww_combat_haptics', 'about'}
        bundle.toc = modules.copy()
        bundle.extract.side_effect = lambda name: compile(
            "VERSION = '2.7.0'\nraise AssertionError('must not execute')", name, 'exec')
        folder = Path('dist/PS5Haptics')
        with patch('PyInstaller.archive.readers.CArchiveReader') as reader, \
                patch.object(Path, 'is_file', return_value=True), \
                patch.object(Path, 'read_bytes', return_value=b'model'), \
                patch.object(build.zipfile, 'is_zipfile', return_value=True) as valid:
            reader.return_value.open_embedded_archive.return_value = bundle
            build.validate_dist(folder, '2.7.0')
            with self.assertRaisesRegex(RuntimeError, '2.7.0.*2.7.1'):
                build.validate_dist(folder, '2.7.1')
            for name in ('ds_endpoint_guard', 'ww_combat_haptics'):
                bundle.toc = modules - {name}
                with self.assertRaisesRegex(RuntimeError, name):
                    build.validate_dist(folder, '2.7.0')
            bundle.toc = modules
            valid.return_value = False
            with self.assertRaisesRegex(RuntimeError, 'ww-mech-hud.npz'):
                build.validate_dist(folder, '2.7.0')
