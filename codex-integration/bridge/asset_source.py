"""Validate and select the v0.5.1 transparent WebM set without importing Qt."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path

EXPECTED_ANIMATIONS = 35
CONFIG_PATH = 'codex-integration/bridge/bridge-config.json'
ORIGINAL_DIRECTORY = 'outputs/白龙桌宠素材'
CLEAN_DIRECTORY = 'codex-integration/clean-assets'


class AssetValidationError(ValueError):
    pass


def _parse_config(raw):
    config = json.loads(raw.decode('utf-8-sig'))
    if not isinstance(config, dict) or not isinstance(config.get('assetsDirectory', ''), str):
        raise AssetValidationError('动画目录配置无效')
    return config


def validate_webm_assets(root):
    root = Path(root).resolve()
    config_file = root / CONFIG_PATH
    config = _parse_config(config_file.read_bytes()) if config_file.exists() else {}
    return _validate_directory(root, config.get('assetsDirectory', ORIGINAL_DIRECTORY))


def _validate_directory(root, directory):
    directory = Path(directory)
    assets = (root / directory).resolve()
    if directory.is_absolute() or directory.drive or not assets.is_relative_to(root):
        raise AssetValidationError('动画目录必须位于本版本目录内')
    raw = (assets / '素材清单.json').read_bytes()
    manifest = json.loads(raw.decode('utf-8-sig'))
    records = []
    def visit(value):
        if isinstance(value, dict):
            if 'file' in value:
                records.append(value)
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
    visit(manifest)
    paths, playable = set(), set()
    for record in records:
        files = [record['file']]
        if 'playbackFile' in record and record['playbackFile'] != record['file']:
            files.append(record['playbackFile'])
        for filename in files:
            if not isinstance(filename, str) or not filename:
                raise AssetValidationError('透明 WebM 文件名无效')
            relative = Path(filename)
            target = (assets / relative).resolve()
            if (relative.is_absolute() or relative.drive or '..' in relative.parts
                    or not target.is_relative_to(assets) or target.suffix.lower() != '.webm'
                    or not target.is_file() or target.stat().st_size < 16):
                raise AssetValidationError('透明 WebM 清单或资源不完整：' + str(relative))
            with target.open('rb') as stream:
                if stream.read(4) != b'\x1aE\xdf\xa3':
                    raise AssetValidationError('透明 WebM 文件头无效：' + str(relative))
            paths.add(target)
            if filename == record.get('playbackFile', record['file']):
                playable.add(target)
    if not len(records) == len(paths) == len(playable) == EXPECTED_ANIMATIONS:
        raise AssetValidationError('v0.5.1 必须包含 35 段独立动画')
    if not (root / 'tools/ffmpeg.exe').is_file():
        raise AssetValidationError('缺少透明视频解码器 tools/ffmpeg.exe')
    digest = hashlib.sha256(raw).hexdigest()
    repaired = (assets / 'repair-validation.json').is_file()
    if repaired:
        validation = json.loads((assets / 'repair-validation.json').read_text(encoding='utf-8'))
        if not (isinstance(validation, dict) and validation.get('animations') == EXPECTED_ANIMATIONS
                and validation.get('rgbExactAfterDecoding') is True
                and validation.get('alphaExactAfterDecoding') is True
                and validation.get('manifestSha256') == digest):
            raise AssetValidationError('去噪 WebM 验证记录不完整')
    return {'assetSource': 'clean-webm' if repaired else 'upstream-webm', 'assetsDirectory': str(assets),
            'assetSourceError': None, 'assetAnimations': len(paths),
            'assetManifestSha256': digest}


def configure_asset_source(original_module):
    result = validate_webm_assets(original_module.ROOT)
    original_module.ASSETS = Path(result['assetsDirectory'])
    return result


def switch_asset_source(root, *, clean):
    """Select one development asset set, preserving the existing bridge settings."""
    import tempfile

    root = Path(root).resolve()
    path = root / CONFIG_PATH
    before = path.read_bytes()
    config = _parse_config(before)
    directory = CLEAN_DIRECTORY if clean else ORIGINAL_DIRECTORY
    result = _validate_directory(root, directory)
    # Release packages can put the repaired set in the original directory.
    if (result['assetSource'] == 'clean-webm') != clean:
        raise AssetValidationError('目标动画与所选版本不符，请检查去噪验证记录')
    if config.get('assetsDirectory') == directory:
        return
    config['assetsDirectory'] = directory
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
                mode='w', encoding='utf-8', dir=path.parent,
                prefix=f'.{path.name}.', suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(config, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        if path.read_bytes() != before:
            raise AssetValidationError('切换期间配置已变更，请重试')
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    import argparse
    import sys

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--clean', action='store_true', help='选择经验证的去噪动画')
    modes.add_argument('--original', action='store_true', help='选择原始动画')
    args = parser.parse_args(argv)
    try:
        switch_asset_source(Path(__file__).resolve().parents[2], clean=args.clean)
    except (OSError, ValueError) as error:
        print(f'动画切换失败：{error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
