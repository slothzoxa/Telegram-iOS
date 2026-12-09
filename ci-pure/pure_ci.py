#!/usr/bin/env python3
"""Build pure Swiftgram (Swiftgram/Telegram-iOS master, no AyuGram code).

Runs on a macOS GitHub Actions runner with Xcode (see versions.json).
Adapted from the build-driver pattern in mapix3/AyuGram-iOS ci/ayugram_ci.py,
with every AyuGram-specific step removed: no ghost/history/branding/origin
checks, no AyuGram relay, no AyuGram settings. Only the Swiftgram source,
the caller's own TELEGRAM_API_ID / TELEGRAM_API_HASH, and the requested
bundle id / team id go into the build.

Required env (GitHub Secrets, never printed):
  TELEGRAM_API_ID, TELEGRAM_API_HASH, APPLE_TEAM_ID, APP_BUNDLE_ID
Optional env:
  PURE_BAZEL_CACHE, PURE_CONFIGURATION (release_arm64, default)
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import zipfile

_QUIET_DIAGNOSTIC = re.compile(r'^\S+:\d+:\d+: (warning|note|remark): ')
_PROGRESS = re.compile(r'^\[[\d,]+ / [\d,]+\] ')


def run(args, cwd=None, capture=False):
    print('+ ' + ' '.join(map(str, args)), flush=True)
    return subprocess.run(list(map(str, args)), cwd=cwd, check=True,
                          text=True, stdout=subprocess.PIPE if capture else None).stdout


def run_build(args, cwd=None):
    import time
    print('+ ' + ' '.join(map(str, args)), flush=True)
    process = subprocess.Popen(list(map(str, args)), cwd=cwd, text=True,
                               errors='replace', stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT)
    last_progress = None
    quiet = False
    for line in process.stdout:
        if _QUIET_DIAGNOSTIC.match(line):
            quiet = True
            continue
        if quiet and (line[:1] in (' ', '\t', '|') or not line.strip()):
            continue
        quiet = False
        if _PROGRESS.match(line):
            now = time.monotonic()
            if last_progress is not None and now - last_progress < 60:
                continue
            last_progress = now
        print(line, end='', flush=True)
    if process.wait() != 0:
        subprocess.run(['df', '-h', str(cwd or '.')])
        raise subprocess.CalledProcessError(process.returncode, args)


def build_configuration(env):
    required = ['TELEGRAM_API_ID', 'TELEGRAM_API_HASH', 'APPLE_TEAM_ID', 'APP_BUNDLE_ID']
    missing = [k for k in required if not env.get(k, '').strip()]
    if missing:
        raise ValueError('Missing GitHub Secrets: ' + ', '.join(missing))
    values = {k: env[k].strip() for k in required}
    checks = {
        'TELEGRAM_API_ID': r'[1-9][0-9]{0,9}',
        'TELEGRAM_API_HASH': r'[0-9a-fA-F]{32}',
        'APPLE_TEAM_ID': r'[A-Z0-9]{10}',
        'APP_BUNDLE_ID': r'[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+',
    }
    for name, pattern in checks.items():
        if not re.fullmatch(pattern, values[name]):
            raise ValueError('Invalid format for ' + name)  # do not print its value
    if int(values['TELEGRAM_API_ID']) > 2147483647:
        raise ValueError('TELEGRAM_API_ID exceeds Int32')
    return {
        'bundle_id': values['APP_BUNDLE_ID'],
        'api_id': values['TELEGRAM_API_ID'],
        'api_hash': values['TELEGRAM_API_HASH'],
        'team_id': values['APPLE_TEAM_ID'],
        'app_center_id': '0', 'is_internal_build': 'true',
        'is_appstore_build': 'false', 'appstore_id': '0',
        'app_specific_url_scheme': 'tg', 'premium_iap_product_id': '',
        'enable_siri': False, 'enable_icloud': False, 'sg_config': '',
    }


def verify_ipa(path, bundle_id):
    with zipfile.ZipFile(path) as archive:
        if archive.testzip():
            raise ValueError('Corrupt IPA')
        mains = [n for n in archive.namelist()
                 if re.fullmatch(r'Payload/[^/]+\.app/Info\.plist', n)]
        if len(mains) != 1:
            raise ValueError('IPA must contain exactly one main application')
        info = plistlib.loads(archive.read(mains[0]))
        if info.get('CFBundleIdentifier') != bundle_id:
            raise ValueError('Unexpected bundle identifier: ' + str(info.get('CFBundleIdentifier')))
        if 'iPhoneOS' not in info.get('CFBundleSupportedPlatforms', []):
            raise ValueError('IPA is not a device build')
        exe = mains[0].rsplit('/', 1)[0] + '/' + info['CFBundleExecutable']
        if exe not in archive.namelist() or archive.getinfo(exe).file_size == 0:
            raise ValueError('Missing application executable')
        return {k: info.get(k) for k in
                ['CFBundleIdentifier', 'CFBundleShortVersionString',
                 'CFBundleVersion', 'CFBundleSupportedPlatforms']}


def build(source, output, env):
    if sys.platform != 'darwin':
        raise RuntimeError('The iOS build requires a macOS runner with Xcode')
    configuration = env.get('PURE_CONFIGURATION', 'release_arm64')
    if configuration not in ('release_arm64', 'debug_arm64'):
        raise ValueError('Unknown device configuration')
    config = build_configuration(env)
    head = run(['git', 'rev-parse', 'HEAD'], cwd=source, capture=True).strip()
    submodules = run(['git', 'submodule', 'status', '--recursive'], cwd=source, capture=True)
    if any(line.startswith(('-', '+', 'U')) for line in submodules.splitlines()):
        raise ValueError('Submodules are missing or do not match their pinned revisions')
    versions = json.loads((source / 'versions.json').read_text())
    xcode = run(['xcodebuild', '-version'], capture=True).strip()
    if xcode.splitlines()[0] != 'Xcode ' + versions['xcode']:
        raise ValueError('Xcode does not match versions.json: ' + xcode.splitlines()[0])

    output.mkdir(parents=True, exist_ok=True)
    build_input = source / 'build-input'
    build_input.mkdir(exist_ok=True)
    config_path = build_input / 'pure-ci-configuration.json'
    rc_path = source / '.bazelrc'
    original_rc = rc_path.read_bytes()
    rules_path = source / 'build-system/bazel-rules/rules_apple/apple/internal/ios_rules.bzl'
    original_rules = rules_path.read_bytes() if rules_path.is_file() else None
    number = int(env.get('GITHUB_RUN_NUMBER', '1'))
    manifest = {'upstream': 'Swiftgram/Telegram-iOS (pure, no AyuGram)',
                'source_commit': head, 'configuration': configuration,
                'signing': 'unsigned / fake-codesigning; requires re-signing to install',
                'xcode': xcode, 'versions': versions, 'build_number': number,
                'status': 'running'}
    manifest_path = output / 'build-manifest.json'
    manifest_path.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    try:
        # Gate the rules_apple provisioning-profile partial only when the
        # pinned guard is present; do not fail the build if it moved.
        if original_rules is not None:
            rules_text = original_rules.decode('utf-8')
            guard = ('    if platform_prerequisites.platform.is_device:\n'
                     '        processor_partials.append(\n'
                     '            partials.provisioning_profile_partial(')
            if guard in rules_text:
                rules_path.write_text(rules_text.replace(
                    guard, guard.replace('platform.is_device:',
                                         'platform.is_device and "disable_legacy_signing" not in features:')),
                    encoding='utf-8')
            else:
                print('Note: rules_apple profile guard not found, continuing without patch', flush=True)
        config_path.write_text(json.dumps(config), encoding='utf-8')
        config_path.chmod(0o600)
        rc_path.write_bytes(original_rc + b'\n# Temporary pure-Swiftgram unsigned CI settings\n'
                            b'build --action_env=PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin\n'
                            b'build --//Telegram:disableProvisioningProfiles=true\n'
                            b'build --features=disable_legacy_signing\n'
                            b'build --jobs=2\n'
                            b'build --worker_max_instances=SwiftCompile=1\n'
                            b'build --experimental_ui_max_stdouterr_bytes=-1\n'
                            b'build --@build_bazel_rules_swift//swift:copt=-no-warnings-as-errors\n')
        sys.path.insert(0, str(source / 'build-system/Make'))
        from BazelLocation import locate_bazel, calculate_sha256
        os.chdir(source)
        # Make.py resolves the bazel binary by searching PATH, which never
        # matches a relative path (run #3: 'Could not resolve
        # build-input/bazel-9.2.0-darwin-arm64 to a valid executable file').
        # Pass an absolute path so its PATH lookup resolves to the file.
        bazel = Path(locate_bazel(str(source), None, None)).resolve()
        expected_version, expected_hash = versions['bazel'].split(':', 1)
        if calculate_sha256(str(bazel)) != expected_hash:
            raise ValueError('Downloaded Bazel does not match versions.json SHA256')
        if run([bazel, '--version'], capture=True).strip() != 'bazel ' + expected_version:
            raise ValueError('Wrong Bazel version')
        make = [sys.executable, '-u', 'build-system/Make/Make.py', '--bazel=' + str(bazel)]
        cache = env.get('PURE_BAZEL_CACHE')
        if cache:
            make.append('--cacheDir=' + cache)
        common = ['--configurationPath=' + str(config_path),
                  '--xcodeManagedCodesigning', '--buildNumber=' + str(number)]
        run(make + ['generateProject'] + common + ['--disableProvisioningProfiles'], cwd=source)
        if not (source / 'Telegram/Swiftgram.xcodeproj').is_dir():
            raise ValueError('Make.py did not generate Telegram/Swiftgram.xcodeproj')
        run_build(make + ['build', '--continueOnError'] + common +
                  ['--configuration=' + configuration], cwd=source)
        candidates = [source / 'bazel-bin/Telegram/Swiftgram.ipa',
                      source / 'bazel-bin/Telegram/Telegram.ipa']
        ipa = next((p for p in candidates if p.is_file()), None)
        if ipa is None:
            found = sorted(source.glob('bazel-out/**/Telegram/*.ipa')) + \
                    sorted(source.glob('bazel-out/**/Swiftgram/*.ipa'))
            ipa = found[0] if found else None
        if ipa is None or not ipa.is_file():
            raise FileNotFoundError('Make.py succeeded but no Swiftgram/Telegram IPA was produced')
        target = output / 'Swiftgram-pure-unsigned.ipa'
        shutil.copyfile(ipa, target)
        target.chmod(0o644)
        manifest['app'] = verify_ipa(target, config['bundle_id'])
        manifest['ipa'] = target.name
        manifest['sha256'] = hashlib.sha256(target.read_bytes()).hexdigest()
        print('Verified device IPA: ' + target.name, flush=True)
        manifest['status'] = 'success'
    except BaseException as error:
        manifest['status'] = 'failed'
        manifest['error'] = type(error).__name__ + ': ' + str(error)
        raise
    finally:
        manifest_path.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
        config_path.unlink(missing_ok=True)
        rc_path.write_bytes(original_rc)
        if original_rules is not None:
            rules_path.write_bytes(original_rules)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    build(Path(args.source), Path(args.output), os.environ)


if __name__ == '__main__':
    main()
