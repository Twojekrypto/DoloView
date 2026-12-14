"""Use the last published Pages upload as a consistent input to the next build."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import zipfile

from recovery_market_feeds import previous_file

WORKFLOW = '.github/workflows/publish-recovery-data.yml'


def unpack(source, digest, marker, destination):
    if 'sha256:' + hashlib.sha256(source.read_bytes()).hexdigest() != digest:
        raise ValueError('Pages upload digest mismatch')
    with zipfile.ZipFile(source) as bundle:
        if bundle.namelist() != ['artifact.tar'] or bundle.getinfo('artifact.tar').file_size > 1024**3:
            raise ValueError('Unexpected Pages upload')
        with bundle.open('artifact.tar') as data, destination.open('xb') as target:
            shutil.copyfileobj(data, target)
    with tarfile.open(destination, 'r:') as tar:
        seen = set()
        for item in tar:
            if item.isdir():
                continue
            if (not item.isfile() or item.name in seen or
                    (not item.size and item.name != './.nojekyll')):
                raise ValueError('Invalid or empty Pages file')
            seen.add(item.name)
        if json.load(tar.extractfile('./publisher.json')) != marker:
            raise ValueError('Pages upload does not match the live publication')


def restore(directory):
    marker = json.loads(previous_file('publisher.json'))
    run = int(marker['run'])
    repo = os.environ['GITHUB_REPOSITORY']
    def api(path):
        return json.loads(subprocess.check_output(['gh', 'api', f'repos/{repo}/actions/{path}']))

    build = api(f'runs/{run}')
    if (build['path'] != WORKFLOW or build['head_branch'] != 'master'
            or build['head_repository']['full_name'].lower() != repo.lower()):
        raise ValueError('Unexpected Pages publisher')
    uploads = [a for a in api(f'runs/{run}/artifacts')['artifacts']
               if a['name'] == 'github-pages' and not a['expired']]
    if len(uploads) != 1:
        print('No retained Pages upload. Reading validated live inputs.')
        return
    upload = uploads[0]
    archive = directory / 'published.zip'
    with archive.open('xb') as output:
        subprocess.run(['gh', 'api', f"repos/{repo}/actions/artifacts/{int(upload['id'])}/zip"],
                       check=True, stdout=output, timeout=120)
    target = directory / 'published.tar'
    unpack(archive, upload['digest'], marker, target)
    with open(os.environ['GITHUB_ENV'], 'a') as env:
        print(f'PUBLISHED_TAR={target}', file=env)
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        print(f"previous_id={int(upload['id'])}", file=output)
        print(f'previous_run={run}', file=output)
    print(f'Using intact public data from run {run}.')


if __name__ == '__main__':
    try:
        restore(Path(os.environ['RUNNER_TEMP']))
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError,
            tarfile.TarError, zipfile.BadZipFile) as exc:
        print(f'::warning::Pages archive unavailable ({type(exc).__name__}). Reading validated live inputs.')
