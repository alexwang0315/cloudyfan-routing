"""client.js hands a person's key to their new device with the same bytes as pairing.py (ADR 0045): the
commitment, the six digits and the bundle are checked against VECTOR, run in Node's WebCrypto."""
import json
import shutil
import subprocess

import pytest
from test_devices import VECTOR

from cloudyfami_portal.http_link import CLIENT

HARNESS = r"""
const vm = require('vm');
const fs = require('fs');
const [clientPath, vectorText] = process.argv.slice(2);
const V = JSON.parse(vectorText);
const context = vm.createContext({ crypto: globalThis.crypto, TextEncoder, TextDecoder, btoa, atob, console,
  setTimeout, DataView, Uint8Array, BigInt, URL, document: { querySelector: () => null }, location: { href: 'http://localhost/' },
  window: {}, localStorage: null, indexedDB: null });
vm.runInContext(fs.readFileSync(clientPath, 'utf8'), context);
vm.runInContext(`(async () => {
  const V = ${JSON.stringify(V)};
  const pairing = await pairingKeyPair(unhex(V.pairing_private));
  const approver = await pairingKeyPair(unhex(V.approver_private));
  const out = {};
  out.commitment = hex(await pairingCommit(pairing.publicRaw, unhex(V.new_random)));
  out.digits = await pairingDigits(pairing.publicRaw, approver.publicRaw, unhex(V.new_random), unhex(V.approver_random));
  const bundle = await sealPairingBundle(approver, pairing.publicRaw, V.code, V.name, unhex(V.box_private), { nonce: unhex(V.nonce) });
  out.bundle = hex(bundle);
  const opened = await openPairingBundle(pairing, approver.publicRaw, V.code, bundle);
  out.opened = { name: opened.name, box: hex(opened.boxRaw), retired: opened.retired.length, pins: opened.pins };
  const refused = async (work) => { try { await work(); return false; } catch (error) { return !!error.pairing; } };
  out.wrongCode = await refused(() => openPairingBundle(pairing, approver.publicRaw, '654321', bundle));
  out.wrongDevice = await refused(async () => openPairingBundle(await pairingKeyPair(), approver.publicRaw, V.code, bundle));
  out.zeroKey = await refused(() => openPairingBundle(pairing, new Uint8Array(32), V.code, bundle));
  out.shortRandom = await refused(async () => exactBytes(toBase64(new Uint8Array(15)), 16));
  const now = Math.floor(Date.now() / 1000);
  const withOld = await sealPairingBundle(approver, pairing.publicRaw, V.code, V.name, unhex(V.box_private), {
    retired: [{ at: now - 3600, raw: unhex('aa'.repeat(32)) }, { at: now - 15 * 24 * 3600, raw: unhex('bb'.repeat(32)) }],
    pins: { '媽媽': 'cd'.repeat(32) } });
  const both = await openPairingBundle(pairing, approver.publicRaw, V.code, withOld);
  out.kept = { retired: both.retired.map((item) => hex(item.raw)), pins: both.pins };
  console.log(JSON.stringify(out));
})()`, context);
"""


@pytest.mark.skipif(shutil.which('node') is None, reason='needs Node for WebCrypto X25519')
def test_client_js_pairs_with_the_same_bytes_as_pairing_py(tmp_path):
    harness = tmp_path / 'harness.js'
    harness.write_text(HARNESS)
    done = subprocess.run(['node', str(harness), str(CLIENT), json.dumps(VECTOR)], capture_output=True, text=True,
                          timeout=60)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert (out['commitment'], out['digits'], out['bundle']) == (VECTOR['commitment'], VECTOR['digits'], VECTOR['bundle'])
    assert out['opened'] == {'name': VECTOR['name'], 'box': VECTOR['box_private'], 'retired': 0, 'pins': {}}
    assert out['wrongCode'] and out['wrongDevice'] and out['zeroKey'] and out['shortRandom']
    # A retired key past its 14 days is dropped; peers' keys come along.
    assert out['kept'] == {'retired': ['aa' * 32], 'pins': {'媽媽': 'cd' * 32}}
