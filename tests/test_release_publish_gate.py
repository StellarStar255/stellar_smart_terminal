"""Do not publish a release until every platform installer is present."""
import os
from pathlib import Path
import shlex
import subprocess
import textwrap
import re

import pytest


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/release.yml"


@pytest.mark.skipif(os.name == 'nt', reason='Release publication runs in Bash on Linux')
@pytest.mark.parametrize('missing', [None, 'macOS-arm64.dmg', 'macOS-arm64.zip',
                                     'windows-x64.zip', 'windows-x64-setup.exe', 'linux-amd64.deb'])
def test_release_publish_requires_all_five_installers(missing):
    workflow = WORKFLOW.read_text(encoding='utf-8')
    publish = workflow.split('      - name: Verify all installers and publish\n', 1)[1]
    script = textwrap.dedent(publish.split('        run: |\n', 1)[1])
    suffixes = ['macOS-arm64.dmg', 'macOS-arm64.zip', 'windows-x64.zip',
                'windows-x64-setup.exe', 'linux-amd64.deb']
    assets = '\n'.join('Stellar-Smart-Terminal-v1.2.3-' + suffix
                       for suffix in suffixes if suffix != missing)
    # Replace only the external GitHub operation; run the actual publish script.
    mock_gh = f'''gh() {{
  case "$1 $2" in
    'release view') printf '%s\\n' {shlex.quote(assets)} ;;
    'release edit') echo PUBLISHED ;;
    *) return 1 ;;
  esac
}}
GITHUB_REF_NAME=v1.2.3
'''
    # The runner's working directory is disposable; keep assets.txt out of the repo.
    import tempfile
    with tempfile.TemporaryDirectory() as directory:
        result = subprocess.run(['/bin/bash', '-e'], input=mock_gh + script, text=True,
                                cwd=directory, capture_output=True, timeout=5)
    if missing is None:
        assert result.returncode == 0, result.stderr
        assert 'PUBLISHED' in result.stdout
    else:
        assert result.returncode != 0
        assert missing in result.stderr
        assert 'PUBLISHED' not in result.stdout


@pytest.mark.skipif(os.name == 'nt', reason='Release uploads run in Bash')
@pytest.mark.parametrize('draft', [True, False])
@pytest.mark.parametrize('missing', [None, 'macOS-arm64.dmg', 'macOS-arm64.zip',
                                     'windows-x64.zip', 'windows-x64-setup.exe', 'linux-amd64.deb'])
def test_uploads_leave_public_installers_unchanged(tmp_path, draft, missing):
    workflow = WORKFLOW.read_text(encoding='utf-8')
    upload = workflow.split('      - name: Upload to release\n')[1]
    body = re.search(r'(?m)^        run: \|\n((?:          .*\n|\n)*)', upload)[1]
    script = textwrap.dedent(body)
    mock = f'''gh() {{
  case "$1 $2" in
    'release view') printf '%s\\n' {str(draft).lower()} ;;
    'release upload') [ "$#" -eq 9 ] || return 1; echo UPLOADED ;;
    *) return 1 ;;
  esac
}}
GITHUB_REF_NAME=v1.2.3
'''
    dist = tmp_path / 'dist'
    dist.mkdir()
    for suffix in ['macOS-arm64.dmg', 'macOS-arm64.zip', 'windows-x64.zip',
                   'windows-x64-setup.exe', 'linux-amd64.deb']:
        if suffix != missing:
            (dist / f'Stellar-Smart-Terminal-v1.2.3-{suffix}').write_bytes(b'example')
    result = subprocess.run(['/bin/bash', '-e'], input=mock + script, text=True,
                            cwd=tmp_path, capture_output=True, timeout=5,
                            env={**os.environ, 'GITHUB_OUTPUT': str(tmp_path / 'outputs')})
    if not draft:
        assert (tmp_path / 'outputs').read_text().strip() == 'already_public=true'
        assert "if: steps.upload.outputs.already_public != 'true'" in workflow
    if draft and missing:
        assert result.returncode != 0 and missing in result.stderr
        assert 'UPLOADED' not in result.stdout
    else:
        assert result.returncode == 0, result.stderr
        assert ('UPLOADED' in result.stdout) is draft


@pytest.mark.parametrize('filename', ['README.md', 'README.zh-CN.md'])
def test_readme_release_summary_matches_package_version(filename):
    root = Path(__file__).resolve().parents[1]
    project = (root / 'pyproject.toml').read_text(encoding='utf-8')
    version = re.search(r'^version = "([^"]+)"$', project, re.MULTILINE)[1]
    notes = f'docs/releases/v{version}.md'
    intro = (root / filename).read_text(encoding='utf-8').split('<img', 1)[0]
    assert re.search(r'\[v' + re.escape(version) + r'\b[^\]]*\]\(' + re.escape(notes) + r'\)', intro)
    assert (root / notes).is_file()
    assert '(https://github.com/StellarStar255/stellar_smart_terminal/releases/latest)' in intro


def test_all_checks_gate_tag_publication():
    workflow = WORKFLOW.read_text(encoding='utf-8')
    publish = workflow.split('\n  publish:\n')[1]
    assert "if: github.event_name == 'push' && startsWith(github.ref, 'refs/tags/')" in publish
    needs = re.search(r'needs: \[(.+)\]', publish)[1].split(', ')
    assert set(needs) == {'native_mac', 'native_win', 'native_linux', 'offscreen',
                          'check_mac', 'check_windows', 'check_linux', 'phone_ui'}
    phone = workflow.split('\n  phone_ui:\n')[1].split('\n  publish:')[0]
    assert "check_phone_simulator.py --relay" in phone and "check_phone_menu.sh" in phone
    assert "testLongStayAndRepeatedOpen" in phone and "testRecovery" in phone
    assert workflow.count('contents: write') == 1 and 'contents: write' in publish
    assert 'gh release ' not in workflow.split('\n  publish:\n')[0]


def test_shards_are_deterministic_and_cover_new_modules():
    from scripts.release_shards import assignments, SECONDS, SHARDS
    paths = [Path(name) for name in SECONDS] + [Path('new/test_orchard.py')]
    groups = assignments(paths)
    assert set(groups) == set(paths)
    assert groups == assignments(reversed(paths))
    assert set(groups.values()) == set(range(1, SHARDS + 1))
    workflow = WORKFLOW.read_text(encoding='utf-8')
    assert f'shard: {list(range(1, SHARDS + 1))}' in workflow
