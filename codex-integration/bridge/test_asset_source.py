"""WebM manifest checks and isolated development asset switching."""
import json
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from asset_source import AssetValidationError, switch_asset_source, validate_webm_assets


class AssetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.assets = self.root / 'outputs/白龙桌宠素材'
        self.assets.mkdir(parents=True)
        (self.root / 'tools').mkdir()
        (self.root / 'tools/ffmpeg.exe').write_bytes(b'fixture')
        self.records = [{'id': str(i), 'file': f'{i}.webm'} for i in range(35)]
        for record in self.records:
            (self.assets / record['file']).write_bytes(b'\x1aE\xdf\xa3' + b'fixture' * 4)
        self.write_manifest()

    def write_manifest(self):
        (self.assets / '素材清单.json').write_text(json.dumps({'animations': self.records}), encoding='utf-8')

    def test_complete_set_is_accepted_without_legacy_frame_limits(self):
        self.assertEqual(validate_webm_assets(self.root)['assetAnimations'], 35)

    def write_repair_record(self, directory):
        raw = (directory / '素材清单.json').read_bytes()
        metadata = {'animations': 35, 'rgbExactAfterDecoding': True,
                    'alphaExactAfterDecoding': True, 'manifestSha256': hashlib.sha256(raw).hexdigest()}
        (directory / 'repair-validation.json').write_text(json.dumps(metadata), encoding='utf-8')

    def test_release_canonical_directory_retains_repaired_asset_identity(self):
        self.write_repair_record(self.assets)
        self.assertEqual(validate_webm_assets(self.root)['assetSource'], 'clean-webm')

    def test_missing_decoder_rejected(self):
        (self.root / 'tools/ffmpeg.exe').unlink()
        with self.assertRaises(AssetValidationError):
            validate_webm_assets(self.root)

    def test_missing_animation_rejected(self):
        (self.assets / '5.webm').unlink()
        with self.assertRaises(AssetValidationError):
            validate_webm_assets(self.root)

    def test_invalid_header_rejected(self):
        (self.assets / '5.webm').write_bytes(b'not a video' * 10)
        with self.assertRaises(AssetValidationError):
            validate_webm_assets(self.root)

    def test_escaping_manifest_path_rejected(self):
        self.records[0]['file'] = '../../outside.webm'
        self.write_manifest()
        with self.assertRaises(AssetValidationError):
            validate_webm_assets(self.root)

    def test_duplicate_animation_rejected(self):
        self.records[0]['file'] = '1.webm'
        self.write_manifest()
        with self.assertRaises(AssetValidationError):
            validate_webm_assets(self.root)

    def test_duplicate_playback_target_rejected_even_with_35_original_files(self):
        self.records[0]['playbackFile'] = '1.webm'
        self.write_manifest()
        with self.assertRaises(AssetValidationError):
            validate_webm_assets(self.root)

    def test_malformed_config_and_validation_are_reported_as_asset_errors(self):
        config = self.root / 'codex-integration/bridge/bridge-config.json'
        config.parent.mkdir(parents=True)
        config.write_text('[]', encoding='utf-8')
        with self.assertRaises(AssetValidationError):
            validate_webm_assets(self.root)
        config.write_text('{}', encoding='utf-8')
        (self.assets / 'repair-validation.json').write_text('null', encoding='utf-8')
        with self.assertRaises(AssetValidationError):
            validate_webm_assets(self.root)

    def prepare_selector(self):
        self.config = self.root / 'codex-integration/bridge/bridge-config.json'
        self.config.parent.mkdir(parents=True)
        self.settings = {'fullAvatarIds': ['custom:bailong-full', 'pet_demo'],
                         'extra': {'label': '白龙', 'enabled': False},
                         'assetsDirectory': 'outputs/白龙桌宠素材'}
        self.config.write_text(json.dumps(self.settings), encoding='utf-8-sig')
        self.clean = self.root / 'codex-integration/clean-assets'
        shutil.copytree(self.assets, self.clean)
        self.write_repair_record(self.clean)
        self.selector = self.config.with_name('asset_source.py')
        shutil.copyfile(Path(__file__).with_name('asset_source.py'), self.selector)

    def run_selector(self, *args):
        return subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', str(self.selector), *args],
                              cwd=self.root, capture_output=True, timeout=15)

    def test_cli_selects_both_sets_preserving_other_settings(self):
        self.prepare_selector()
        for flag, directory, expected in (
                ('--clean', 'codex-integration/clean-assets', 'clean-webm'),
                ('--original', 'outputs/白龙桌宠素材', 'upstream-webm')):
            process = self.run_selector(flag)
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertEqual(json.loads(self.config.read_bytes()),
                             {**self.settings, 'assetsDirectory': directory})
            self.assertEqual(validate_webm_assets(self.root)['assetSource'], expected)

    def test_cli_rejects_invalid_selection_without_replacing_config(self):
        self.prepare_selector()
        before = self.config.read_bytes()
        (self.clean / 'repair-validation.json').unlink()
        self.write_repair_record(self.assets)
        for args in [(), ('--clean', '--original'), ('--clean',), ('--original',)]:
            with self.subTest(args=args):
                self.assertNotEqual(self.run_selector(*args).returncode, 0)
                self.assertEqual(self.config.read_bytes(), before)

    def test_cli_checks_candidate_webm_and_refuses_damaged_config(self):
        self.prepare_selector()
        before = self.config.read_bytes()
        (self.clean / '2.webm').unlink()
        self.assertNotEqual(self.run_selector('--clean').returncode, 0)
        self.assertEqual(self.config.read_bytes(), before)
        self.config.write_bytes(b'{"invalid"')
        self.assertNotEqual(self.run_selector('--original').returncode, 0)
        self.assertEqual(self.config.read_bytes(), b'{"invalid"')

    def test_failed_atomic_replace_keeps_original_bytes_and_cleans_temporary_file(self):
        self.prepare_selector()
        before = self.config.read_bytes()
        files = set(self.config.parent.iterdir())
        with patch.object(Path, 'replace', side_effect=PermissionError), self.assertRaises(PermissionError):
            switch_asset_source(self.root, clean=True)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(set(self.config.parent.iterdir()), files)

    def test_reselecting_a_valid_set_skips_writes(self):
        self.prepare_selector()
        with patch.object(Path, 'replace') as replace:
            switch_asset_source(self.root, clean=False)
        replace.assert_not_called()

    def test_concurrent_setting_change_is_preserved(self):
        self.prepare_selector()
        updated = json.dumps({**self.settings, 'mode': 'new-mode'}).encode()
        read_bytes = Path.read_bytes

        def read_with_update(path):
            if path == self.clean / '素材清单.json':
                self.config.write_bytes(updated)
            return read_bytes(path)

        with patch.object(Path, 'read_bytes', read_with_update), self.assertRaises(AssetValidationError):
            switch_asset_source(self.root, clean=True)
        self.assertEqual(self.config.read_bytes(), updated)
