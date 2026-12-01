"""#91 cross-network check, run on the machine that hosts the portal, acting as client 甲.

    python3 scripts/cross_network_check.py EVIDENCE_DIR roundtrip
    python3 scripts/cross_network_check.py EVIDENCE_DIR offline-send      # while 乙 is offline
    python3 scripts/cross_network_check.py EVIDENCE_DIR offline-collect   # after 乙 is back
    python3 scripts/cross_network_check.py EVIDENCE_DIR recording
    python3 scripts/cross_network_check.py EVIDENCE_DIR addresses

The other side runs `listen --exec handle.sh` as 乙, which answers PING with PONG and SEND-RECORDING
with a file. Each step appends one JSON record to EVIDENCE_DIR/results.jsonl. 甲's token comes from
CLOUDYFAMI_PORTAL_TOKEN; 甲's key, as for the command line, from CLOUDYFAMI_PORTAL_STATE_DIR or
~/.local/state/cloudyfami-portal.
"""
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from cloudyfami_portal import inbox
from cloudyfami_portal.cli import connect, read_token
from cloudyfami_portal.relay import State

DATA = Path.home() / '.local/share/cloudyfami-portal'
OFFLINE_COUNT = 10


def portal_url():
    return subprocess.run([str(ROOT / 'scripts/cloud-tunnel'), 'url'], check=True, capture_output=True,
                          text=True).stdout.strip()


def collect(client, count, timeout, save_dir=None):
    got, deadline = [], time.monotonic() + timeout
    while len(got) < count and time.monotonic() < deadline:
        for envelope in client.receive(wait=min(20, max(1, deadline - time.monotonic()))):
            got.append(inbox.store(client, envelope, save_dir or DATA / 'inbox'))
            client.ack(envelope)
    return got


def record(evidence, step, result):
    result = {'step': step, 'at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), **result}
    with open(evidence / 'results.jsonl', 'a', encoding='utf-8') as out:
        out.write(json.dumps(result, ensure_ascii=False) + '\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))


def roundtrip(client, evidence):
    started = time.monotonic()
    sent = client.send('乙', 'PING roundtrip')
    receipt = client.status(sent.id, until=State.ACKED, wait=30)['state']
    replies = collect(client, 1, 60)
    record(evidence, 'roundtrip', {
        'ping_receipt': receipt, 'pong': [r.get('text') for r in replies],
        'passed': receipt == 'acked' and len(replies) == 1 and replies[0]['text'].startswith('PONG roundtrip'),
        'seconds': round(time.monotonic() - started, 1)})


def offline_send(client, evidence):
    ids = [client.send('乙', f'PING offline-{n:02d}').id for n in range(OFFLINE_COUNT)]
    states = [client.status(message_id)['state'] for message_id in ids]
    (evidence / 'offline-ids.json').write_text(json.dumps(ids))
    record(evidence, 'offline-send', {'sent': len(ids), 'states_while_offline': sorted(set(states))})


def offline_collect(client, evidence):
    ids = json.loads((evidence / 'offline-ids.json').read_text())
    replies = collect(client, OFFLINE_COUNT, 600)
    order = [r['text'].split()[1] for r in replies]
    expected = [f'offline-{n:02d}' for n in range(OFFLINE_COUNT)]
    states = [client.status(message_id)['state'] for message_id in ids]
    record(evidence, 'offline-collect', {
        'pong_order': order, 'in_order': order == expected, 'duplicates': len(order) - len(set(order)),
        'receipts': sorted(set(states)), 'passed': order == expected and set(states) == {'acked'}})


def recording(client, evidence):
    started = time.monotonic()
    client.send('乙', 'SEND-RECORDING')
    got = collect(client, 2, 900, save_dir=evidence / 'received')
    file = next(r for r in got if r['kind'] == 'transfer')
    report = next(r['text'] for r in got if r.get('text', '').startswith('SENT')).split()
    local = hashlib.sha256(Path(file['file']).read_bytes()).hexdigest()
    record(evidence, 'recording', {
        'name': report[1], 'bytes_on_scout': int(report[2]), 'bytes_received': Path(file['file']).stat().st_size,
        'sha256_scout': report[3], 'sha256_received': local, 'scout_upload': report[4],
        'passed': local == report[3] and int(report[2]) == Path(file['file']).stat().st_size,
        'seconds': round(time.monotonic() - started, 1)})
    Path(file['file']).unlink()


def addresses(evidence):
    since = float((evidence / 'started').read_text())
    rows = [json.loads(line) for line in (DATA / 'access.log').read_text().splitlines() if line.strip()]
    rows = [row for row in rows if row['at'] >= since]
    by_client = {}
    for row in rows:
        parts = row['path'].split('/')
        if len(parts) >= 4 and parts[1:3] == ['v1', 'inbox']:
            by_client.setdefault(parts[3], set()).add(row['ip'])
    (evidence / 'addresses.json').write_text(json.dumps({k: sorted(v) for k, v in by_client.items()}, indent=2))
    mac, scout = by_client.get('甲', set()), by_client.get('乙', set())
    record(evidence, 'addresses', {'甲_address_count': len(mac), '乙_address_count': len(scout),
                                   'shared_addresses': len(mac & scout), 'since': since,
                                   'note': 'full addresses are in addresses.json, kept out of the issue'})


def main():
    evidence, step = Path(sys.argv[1]), sys.argv[2]
    evidence.mkdir(parents=True, exist_ok=True)
    if not (evidence / 'started').exists():
        (evidence / 'started').write_text(str(time.time()))
    if step == 'addresses':
        return addresses(evidence)
    client = connect(portal_url(), '甲', read_token())
    {'roundtrip': roundtrip, 'offline-send': offline_send, 'offline-collect': offline_collect,
     'recording': recording}[step](client, evidence)


if __name__ == '__main__':
    main()
