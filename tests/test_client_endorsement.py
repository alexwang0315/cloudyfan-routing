"""The household page (client.js) keeps a person's signing key and takes a peer's new keys on someone's word with
the same rules and bytes as the Python client (ADR 0045, endorsement.py, http_link._take_endorsed), run in
Node's WebCrypto."""
import base64
import json
import shutil
import subprocess
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from cloudyfami_portal.endorsement import Endorsement, fingerprint
from cloudyfami_portal.http_link import CLIENT
from cloudyfami_portal.pairing import open_bundle, public, seal_bundle

HARNESS = r"""
const vm = require('vm');
const fs = require('fs');
const [clientPath, inputPath] = process.argv.slice(2);
const store = new Map();
const localStorage = { getItem: (k) => store.has(k) ? store.get(k) : null, setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k) };
const context = vm.createContext({ crypto: globalThis.crypto, TextEncoder, TextDecoder, btoa, atob, console,
  setTimeout, DataView, Uint8Array, BigInt, URL, document: { querySelector: () => null }, location: { href: 'http://localhost/' },
  window: {}, localStorage, store, process, indexedDB: null, INPUT: fs.readFileSync(inputPath, 'utf8') });
vm.runInContext(fs.readFileSync(clientPath, 'utf8'), context);
vm.runInContext(`(async () => {
  const I = JSON.parse(INPUT);
  const out = {};
  const b = (text) => fromBase64(text);
  // The combined code a family member compares.
  out.keysFp = await keysFp(b(I.box), b(I.sign));
  // A Python endorsement verifies here; one made here verifies in Python.
  out.pythonHolds = await endorsementHolds(readEndorsement(I.endorsement), b(I.endorser_sign));
  out.tamperedHolds = await endorsementHolds(readEndorsement({ ...I.endorsement, at: I.endorsement.at + 1 }), b(I.endorser_sign));
  const signing = await signingKeys(b(I.my_sign_private));
  out.mySignPublic = toBase64(signing.signPublic);
  out.made = await makeEndorsement(signing.signKey, { subject: '爸爸', by: '媽媽', kind: 'member', replaces: b(I.old_box),
    boxKey: b(I.box), signKey: b(I.sign), at: 1764800000 });
  out.freshSign = (await newSigningRaw()).length;
  // Names over 1024 bytes are refused on both sides, as endorsement.statement does.
  out.longRefused = await makeEndorsement(signing.signKey, { subject: '爸'.repeat(342), by: '媽媽', kind: 'member',
    replaces: b(I.old_box), boxKey: b(I.box), signKey: b(I.sign), at: 1764800000 }).then(() => false, () => true);
  // The bundle carries the signing key and the signers both ways.
  const pairing = await pairingKeyPair(b(I.pairing_private));
  const approver = await pairingKeyPair(b(I.approver_private));
  const handed = { '媽媽': { key: I.endorser_sign_hex, verified: true }, '阿嬤': I.grandma_sign_hex };
  out.bundle = toBase64(await sealPairingBundle(approver, pairing.publicRaw, '123456', '爸爸', b(I.box_private),
    { signRaw: b(I.my_sign_private), signers: handed }));
  const opened = await openPairingBundle(pairing, approver.publicRaw, '123456', b(I.python_bundle));
  out.opened = { sign: opened.signRaw ? toBase64(opened.signRaw) : null, signers: opened.signers };

  // Taking a peer's new keys: one case per line, each on a fresh store.
  const noted = [];
  onVouched = (peer, label) => noted.push([peer, label]);
  const record = (endorsements) => ({ public_key: I.box, sign_key: I.sign, endorsements });
  async function attempt(setup, endorsements) {
    store.clear();
    savePins('我', { '爸爸': I.old_box_hex, ...(setup.pins || {}) });
    saveJson('signers', '我', setup.signers || {});
    const label = await takeEndorsed('我', '爸爸', record(endorsements));
    return { label, pin: pins('我')['爸爸'] === I.box_hex, signer: signers('我')['爸爸'] || null, vouched: vouched('我')['爸爸'] || null };
  }
  const verifiedMom = { '媽媽': { key: I.endorser_sign_hex, verified: true } };
  out.member = await attempt({ signers: verifiedMom }, [I.endorsement]);
  out.memberUnverified = await attempt({ signers: { '媽媽': I.endorser_sign_hex } }, [I.endorsement]);
  out.memberUnknown = await attempt({}, [I.endorsement]);
  out.wrongReplaces = await attempt({ signers: verifiedMom }, [I.stale_endorsement]);
  out.operator = await attempt({ signers: verifiedMom }, [I.operator_endorsement]);
  out.self = await attempt({ signers: { '爸爸': I.old_sign_hex } }, [I.self_endorsement]);
  out.selfNewSigner = await attempt({ signers: { '爸爸': I.other_sign_hex } }, [I.self_endorsement]);
  out.noted = noted;
  console.log(JSON.stringify(out));
})().catch((error) => { console.error(error); process.exit(1); })`, context);
"""


def _b64(raw):
    return base64.b64encode(raw).decode('ascii')


@pytest.mark.skipif(shutil.which('node') is None, reason='needs Node for WebCrypto X25519 and Ed25519')
def test_the_household_page_signs_vouches_and_takes_new_keys_like_the_python_client(tmp_path):
    raw = lambda key: key.public_key().public_bytes_raw()  # noqa: E731
    mom, dad_old_sign, dad_sign, mine = (Ed25519PrivateKey.generate() for _ in range(4))
    grandma, other = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    old_box, box_private = X25519PrivateKey.generate(), X25519PrivateKey.generate()
    box, sign = public(box_private), raw(dad_sign)
    now = int(time.time())
    endorsement = Endorsement.make(mom, '爸爸', '媽媽', 'member', public(old_box), box, sign, now)
    stale = Endorsement.make(mom, '爸爸', '媽媽', 'member', bytes(32), box, sign, now)
    by_operator = Endorsement.make(mom, '爸爸', 'Cloudyfami 營運端', 'operator', public(old_box), box, sign, now)
    by_self = Endorsement.make(dad_old_sign, '爸爸', '爸爸', 'self', public(old_box), box, raw(dad_old_sign), now)
    pairing_private, approver_private = X25519PrivateKey.generate(), X25519PrivateKey.generate()
    python_bundle = seal_bundle(approver_private, public(pairing_private), '123456', '爸爸', box_private,
                                sign_key=mine, signers={'媽媽': {'key': raw(mom).hex(), 'verified': True},
                                                        '阿嬤': raw(grandma).hex(), '壞的': 'zz'})
    data = {
        'box': _b64(box), 'box_hex': box.hex(), 'sign': _b64(sign), 'old_box': _b64(public(old_box)),
        'old_box_hex': public(old_box).hex(), 'endorser_sign': _b64(raw(mom)), 'endorser_sign_hex': raw(mom).hex(),
        'grandma_sign_hex': raw(grandma).hex(), 'old_sign_hex': raw(dad_old_sign).hex(), 'other_sign_hex': raw(other).hex(),
        'my_sign_private': _b64(mine.private_bytes_raw()), 'endorsement': endorsement.to_json(),
        'stale_endorsement': stale.to_json(), 'operator_endorsement': by_operator.to_json(),
        'self_endorsement': by_self.to_json(), 'pairing_private': _b64(pairing_private.private_bytes_raw()),
        'approver_private': _b64(approver_private.private_bytes_raw()), 'box_private': _b64(box_private.private_bytes_raw()),
        'python_bundle': _b64(python_bundle)}
    (tmp_path / 'input.json').write_text(json.dumps(data, ensure_ascii=False))
    (tmp_path / 'harness.js').write_text(HARNESS)
    done = subprocess.run(['node', str(tmp_path / 'harness.js'), str(CLIENT), str(tmp_path / 'input.json')],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)

    assert out['keysFp'] == fingerprint(box, sign)
    assert out['pythonHolds'] and not out['tamperedHolds']
    assert out['mySignPublic'] == _b64(raw(mine)) and out['freshSign'] == 32 and out['longRefused']
    assert Endorsement.from_json(out['made']).verify(raw(mine))

    name, opened, _, _, sign_key, signers = open_bundle(pairing_private, public(approver_private), '123456',
                                                        base64.b64decode(out['bundle']))
    assert (name, opened.private_bytes_raw(), sign_key.private_bytes_raw()) == (
        '爸爸', box_private.private_bytes_raw(), mine.private_bytes_raw())
    assert signers == {'媽媽': {'key': raw(mom).hex(), 'verified': True}, '阿嬤': raw(grandma).hex()}
    assert out['opened'] == {'sign': _b64(mine.private_bytes_raw()),
                             'signers': {'媽媽': {'key': raw(mom).hex(), 'verified': True}, '阿嬤': raw(grandma).hex()}}

    # A family member compared in person vouches: taken, said so, and kept.
    assert out['member']['label'] == '由家人 媽媽 確認' and out['member']['pin']
    assert out['member']['signer'] == sign.hex() and out['member']['vouched']['label'] == '由家人 媽媽 確認'
    # Not compared in person, unknown, naming another old key, or Cloudyfami's operator: not taken.
    for case in ('memberUnverified', 'memberUnknown', 'wrongReplaces', 'operator'):
        assert out[case] == {'label': None, 'pin': False, 'signer': None, 'vouched': None}, case
    # The person's own signing key vouches only for keeping that same signing key.
    assert out['self']['label'] == '爸爸 用自己原本的金鑰確認' and out['self']['pin']
    assert out['selfNewSigner']['label'] is None and not out['selfNewSigner']['pin']
    assert out['noted'] == [['爸爸', '由家人 媽媽 確認'], ['爸爸', '爸爸 用自己原本的金鑰確認']]
