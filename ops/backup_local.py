import argparse
from contextlib import ExitStack
from datetime import UTC, datetime
import hashlib
import io
import json
from pathlib import Path
import shlex
import subprocess
import tarfile
from urllib.parse import quote

from fall.application.sheet_publication import sheet_row_fingerprint
from fall.integrations.google_sheets.adapter import GoogleSheetsAdapter
from fall.sheet_hook.runtime import AREA_LAYOUTS


REMOTE_SNAPSHOT = r'''
from contextlib import ExitStack
from datetime import UTC, datetime
import fcntl
import hashlib
import io
import json
from pathlib import Path
import select
import shlex
import sys
import tarfile

directory = Path('/var/lib/fall')
names = ['bank-transactions.json', 'loans.json', 'investments.json', 'run.json', 'run.json.retry']
with ExitStack() as locks:
    for name in names:
        path = directory / (name + '.lock')
        if path.exists():
            handle = locks.enter_context(path.open('rb'))
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    journal = directory / 'run.json'
    if not journal.is_file() or json.loads(journal.read_text())['current']['status'] != 'completed':
        raise SystemExit(1)
    environment = {}
    for line in Path('/etc/fall/sheets.env').read_text().splitlines():
        if line.strip() and not line.lstrip().startswith('#'):
            key, raw = line.split('=', 1)
            parts = shlex.split(raw)
            environment[key] = parts[0] if parts else ''
    area_files = {'bank_transactions': ('FALL_SHEETS_HOOK_STATE_FILE', 'bank-transactions.json'), 'loans': ('FALL_LOANS_HOOK_STATE_FILE', 'loans.json'), 'investments': ('FALL_INVESTMENTS_HOOK_STATE_FILE', 'investments.json')}
    areas = [part.strip() for part in environment.get('FALL_SHEETS_AREAS', ','.join(area_files)).split(',')]
    if not areas or len(set(areas)) != len(areas) or any(area not in area_files for area in areas) or environment['FALL_SHEETS_RUN_STATE_FILE'] != str(journal):
        raise SystemExit(1)
    required_states = []
    for area in areas:
        variable, name = area_files[area]
        path = directory / name
        if environment.get(variable) != str(path) or not path.is_file() or path.is_symlink():
            raise SystemExit(1)
        required_states.append(str(path).lstrip('/'))
    contents = {}
    missing = []
    paths = [Path('/etc/fall/sheets.env'), Path('/etc/fall/google-service-account.json'), Path('/etc/fall/loan-creditors.json'), Path('/etc/fall/investment-institutions.json'), Path('/opt/fall/.deployed-revision'), *(directory / name for name in names)]
    for path in paths:
        if path.is_file() and not path.is_symlink():
            contents[str(path).lstrip('/')] = path.read_bytes()
        elif not path.exists():
            missing.append(str(path).lstrip('/'))
        else:
            raise SystemExit(1)
    revision = Path('/opt/fall/.deployed-revision').read_text().strip()
    print(json.dumps({'spreadsheet_id': environment['FALL_SHEETS_SPREADSHEET_ID'], 'item_id': environment['FALL_PLUGGY_ITEM_ID'], 'revision': revision, 'captured_at': datetime.now(UTC).isoformat()}), flush=True)
    # Mantém os locks durante a leitura Google local; EOF ou prazo encerra a captura.
    if not select.select([sys.stdin], [], [], 180)[0]:
        raise SystemExit(1)
    confirmation = json.loads(sys.stdin.readline())
    digest = confirmation['sheet_cipher_sha256']
    if len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
        raise SystemExit(1)
    manifest = {'version': 1, 'revision': revision, 'sheet_cipher_sha256': digest, 'required_state_files': required_states, 'present_files': list(contents), 'missing_files': missing, 'sha256': {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}}
    with tarfile.open(fileobj=sys.stdout.buffer, mode='w|gz') as archive:
        entries = [('manifest.json', json.dumps(manifest).encode()), *contents.items()]
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o600
            archive.addfile(info, io.BytesIO(data))
'''


def encrypted_file(config, path, raw):
    result = subprocess.run(
        [config['age'], '-R', config['recipient'], '-o', str(path)],
        input=raw, capture_output=True, timeout=45,
    )
    if result.returncode:
        raise RuntimeError('encryption')
    recovered = decrypt(config, path)
    if hashlib.sha256(raw).digest() != hashlib.sha256(recovered).digest():
        raise RuntimeError('recovery')


def decrypt(config, path):
    result = subprocess.run(
        [config['age'], '-d', '-i', config['recovery_key'], str(path)],
        capture_output=True, timeout=45,
    )
    if result.returncode:
        raise RuntimeError('recovery')
    return result.stdout


def verify_snapshot(snapshot, context, archive, manifest):
    if not set(manifest['required_state_files']).issubset(manifest['present_files']):
        raise RuntimeError('missing_state')
    sheets = {}
    for sheet in snapshot['sheets']:
        rows = {}
        for grid in sheet.get('data', []):
            for number, row in enumerate(grid.get('rowData', []), grid.get('startRow', 0)):
                values = rows.setdefault(number + 1, {})
                for column, cell in enumerate(row.get('values', []), grid.get('startColumn', 0)):
                    entered = cell.get('userEnteredValue', {})
                    values[column] = next(iter(entered.values()), '')
        sheets[sheet['properties']['title']] = rows
    files = {'bank_transactions': 'bank-transactions.json', 'loans': 'loans.json', 'investments': 'investments.json'}
    for area, filename in files.items():
        name = 'var/lib/fall/' + filename
        if name not in manifest['present_files']:
            continue
        state = json.load(archive.extractfile(name))
        if type(state['version']) is not int or state['version'] not in (2, 3) or state['spreadsheet_id'] != context['spreadsheet_id'] or state['item_id'] != context['item_id'] or state['area'] != area:
            raise RuntimeError('state_binding')
        layout = AREA_LAYOUTS[area]
        rows = sheets[layout.sheet_name]
        def fingerprint(number):
            values = [rows.get(number, {}).get(column, '') for column in range(len(layout.headers))]
            return sheet_row_fingerprint(values, layout)
        owners = {}
        occupied = set()
        for record in state['rows']:
            number = record['row_number']
            expected = record['published_fingerprint']
            if number in occupied or not layout.first_row <= number <= layout.last_row or record['pending_fingerprint'] is not None or fingerprint(number) != expected:
                raise RuntimeError('state_cells')
            occupied.add(number)
            owners.setdefault(expected, set()).add(number)
        for number in rows:
            if number >= layout.first_row:
                authorized = owners.get(fingerprint(number))
                if authorized is not None and number not in authorized:
                    raise RuntimeError('state_duplicate')


def capture(config):
    root = Path(config['destination']).resolve(strict=True)
    stamp = datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')
    pending = root / ('incomplete-' + stamp)
    pending.mkdir(mode=0o700)
    known_hosts = str(Path(config['known_hosts']).resolve(strict=True))
    if any(character in known_hosts for character in ('"', '\n', '\r')):
        raise ValueError('known_hosts')
    command = [config['ssh'], '-T', '-i', config['ssh_key'], '-o', 'IdentitiesOnly=yes', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=2', '-o', 'StrictHostKeyChecking=yes', '-o', 'UserKnownHostsFile="' + known_hosts + '"', config['ssh_target'], 'sudo -n /usr/bin/python3 -c ' + shlex.quote(REMOTE_SNAPSHOT)]
    with ExitStack() as resources:
        remote = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        def close_remote():
            remote.stdin.close()
            if remote.poll() is None:
                remote.terminate()
                try:
                    remote.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    remote.kill()
                    remote.wait()
        resources.callback(close_remote)
        context = json.loads(remote.stdout.readline(8192))
        adapter = GoogleSheetsAdapter(Path(config['google_credentials']))
        resources.callback(adapter.close)
        response = adapter._request('get', 'https://sheets.googleapis.com/v4/spreadsheets/' + quote(context['spreadsheet_id'], safe=''), params={'includeGridData': 'true'}, timeout=30)
        snapshot = adapter._response_body(response)
        if snapshot.get('spreadsheetId') != context['spreadsheet_id']:
            raise RuntimeError('destination')
        sheet = pending / 'planilha.json.age'
        encrypted_file(config, sheet, json.dumps({'context': context, 'spreadsheet': snapshot}, ensure_ascii=False, allow_nan=False).encode())
        digest = hashlib.sha256(sheet.read_bytes()).hexdigest()
        remote.stdin.write(json.dumps({'sheet_cipher_sha256': digest}).encode() + b'\n')
        remote.stdin.flush()
        states = pending / 'configuracao-estados.tar.gz.age'
        encryption = subprocess.Popen([config['age'], '-R', config['recipient'], '-o', str(states)], stdin=remote.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        resources.callback(lambda: encryption.kill() if encryption.poll() is None else None)
        remote.stdout.close()
        encryption.wait(timeout=45)
        remote.wait(timeout=15)
        if encryption.returncode or remote.returncode:
            raise RuntimeError('state_capture')
    with tarfile.open(fileobj=io.BytesIO(decrypt(config, states)), mode='r:gz') as archive:
        manifest = json.load(archive.extractfile('manifest.json'))
        if manifest['sheet_cipher_sha256'] != digest or any(hashlib.sha256(archive.extractfile(name).read()).hexdigest() != manifest['sha256'][name] for name in manifest['present_files']):
            raise RuntimeError('state_recovery')
        verify_snapshot(snapshot, context, archive, manifest)
    hashes = [hashlib.sha256(path.read_bytes()).hexdigest() + '  ' + path.name for path in (sheet, states)]
    (pending / 'SHA256SUMS.txt').write_text('\n'.join(hashes) + '\n', encoding='ascii')
    summary = {'status': 'completed', 'captured_at': datetime.now(UTC).isoformat(), 'revision': context['revision'], 'sheet_count': len(snapshot['sheets']), 'present_files': len(manifest['present_files']), 'missing_files': len(manifest['missing_files']), 'recovery_verified': True, 'state_cells_verified': True}
    (pending / 'result.json').write_text(json.dumps(summary), encoding='utf-8')
    pending.rename(root / ('weekly-' + stamp))
    return summary


def main():
    parser = argparse.ArgumentParser(description='Backup local cifrado da planilha e estados pareados.')
    parser.add_argument('--config', required=True, type=Path)
    args = parser.parse_args()
    try:
        config = json.loads(args.config.read_text(encoding='utf-8-sig'))
        result = capture(config)
    except Exception as error:
        print(json.dumps({'status': 'failed', 'category': type(error).__name__}))
        raise SystemExit(1) from None
    print(json.dumps(result))


if __name__ == '__main__':
    main()
