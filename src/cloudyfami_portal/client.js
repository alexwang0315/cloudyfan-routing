// Shared by console.html and home.html: the platform inlines this file where a page holds the CLIENT placeholder.
// A page defines myToken() and setConnection(ok); everything here is free of the page's own elements.
const encoder = new TextEncoder();
const CHUNK = 1024 * 1024;
const MAX_FILE = 200 * 1024 * 1024;

// ---- bytes, hashes, ids ----
const hex = (bytes) => Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
const unhex = (text) => Uint8Array.from(text.match(/../g), (pair) => parseInt(pair, 16));
function toBase64(bytes) {
  let text = '';
  for (let i = 0; i < bytes.length; i += 0x8000) text += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(text);
}
function fromBase64(text) {
  const raw = atob(text);
  const bytes = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
  return bytes;
}
function randomId() { const bytes = new Uint8Array(16); crypto.getRandomValues(bytes); return hex(bytes); }

const concat = (...parts) => {
  const out = new Uint8Array(parts.reduce((sum, part) => sum + part.length, 0));
  let at = 0;
  for (const part of parts) { out.set(part, at); at += part.length; }
  return out;
};
async function digest(bytes) { return new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)); }
async function sha256(bytes) { return hex(await digest(bytes)); }
// Same rule as Envelope.reply_to: the reply id depends only on what it answers.
async function replyId(originalId, sender, recipient) {
  const parts = [encoder.encode('cloudyfami-reply'), unhex(originalId), encoder.encode(sender), encoder.encode(recipient)];
  const length = parts.reduce((sum, part) => sum + part.length, 0) + parts.length - 1;
  const key = new Uint8Array(length);
  let at = 0;
  parts.forEach((part, i) => { if (i) at += 1; key.set(part, at); at += part.length; });
  return (await sha256(key)).slice(0, 32);
}

// ---- end-to-end sealing: the same bytes as sealing.py, pinned by tests/test_sealing.py ----
const KINDS = { text: 1, signal: 2, file: 3, transfer: 4, receipt: 5 };
const TAG = 16;
const SEAL_VERSION = 2;  // sealing.VERSION
const INFO = encoder.encode('cloudyfami-portal/v1/');
async function fingerprint(publicRaw) { return (await digest(publicRaw)).slice(0, 8); }
const showFp = (fp) => fp.match(/.{4}/g).join(' ');
// What people compare, same as sealing.display_fingerprint: 16 bytes of the key's sha256 in groups of four.
async function displayFp(publicRaw) { return showFp((await sha256(publicRaw)).slice(0, 32)); }
const compactFp = (text) => text.replace(/\s+/g, '').toLowerCase();
function u64(n) { const out = new Uint8Array(8); new DataView(out.buffer).setBigUint64(0, BigInt(n)); return out; }
function headerAad(id, sender, recipient, createdAt, kind) {
  const fixed = new Uint8Array(22);
  fixed[0] = SEAL_VERSION;
  fixed.set(unhex(id), 1);
  new DataView(fixed.buffer).setUint32(17, createdAt);
  fixed[21] = KINDS[kind];
  const s = encoder.encode(sender), r = encoder.encode(recipient);
  return concat(fixed, Uint8Array.of(s.length), s, Uint8Array.of(r.length), r);
}
// pair: { privateKey, myPublic, peerPublic, sending }, my key and the peer's for messages going one way.
async function pairKey(pair, salt, purpose) {
  const peer = await crypto.subtle.importKey('raw', pair.peerPublic, { name: 'X25519' }, false, []);
  const shared = await crypto.subtle.deriveBits({ name: 'X25519', public: peer }, pair.privateKey, 256);
  const [sender, recipient] = pair.sending ? [pair.myPublic, pair.peerPublic] : [pair.peerPublic, pair.myPublic];
  const info = concat(INFO, encoder.encode(purpose), await fingerprint(sender), await fingerprint(recipient));
  const ikm = await crypto.subtle.importKey('raw', shared, 'HKDF', false, ['deriveBits']);
  const bits = await crypto.subtle.deriveBits({ name: 'HKDF', hash: 'SHA-256', salt, info }, ikm, 256);
  return crypto.subtle.importKey('raw', bits, 'AES-GCM', false, ['encrypt', 'decrypt']);
}
async function sealBody(key, aad, plain, nonce = crypto.getRandomValues(new Uint8Array(12))) {
  const box = await crypto.subtle.encrypt({ name: 'AES-GCM', iv: nonce, additionalData: aad }, key, plain);
  return concat(Uint8Array.of(SEAL_VERSION), nonce, new Uint8Array(box));
}
async function openBody(key, aad, sealed) {
  if (sealed.length < 1 + 12 + TAG || sealed[0] !== SEAL_VERSION) throw new Error('沒有封裝，或是別的版本封裝的');
  const params = { name: 'AES-GCM', iv: sealed.subarray(1, 13), additionalData: aad };
  return new Uint8Array(await crypto.subtle.decrypt(params, key, sealed.subarray(13)));
}
function chunkParams(transferId, index) {
  const at = u64(index);
  return { name: 'AES-GCM', iv: concat(new Uint8Array(4), at), additionalData: concat(unhex(transferId), at) };
}
async function sealChunk(key, transferId, index, plain) {
  return new Uint8Array(await crypto.subtle.encrypt(chunkParams(transferId, index), key, plain));
}
async function openChunk(key, transferId, index, sealed) {
  return new Uint8Array(await crypto.subtle.decrypt(chunkParams(transferId, index), key, sealed));
}

// One key per name on this device. The private key never leaves the browser: it is not extractable,
// and IndexedDB keeps it as a CryptoKey.
let sealingProblem = null;
async function checkSealing() {
  if (!window.isSecureContext || !window.crypto || !crypto.subtle) {
    return '這個網址不是安全連線（https，或在本機用 localhost），瀏覽器不提供加密功能，所以不能收發。請改用 https 網址開啟主控台。';
  }
  try { await crypto.subtle.generateKey({ name: 'X25519' }, false, ['deriveBits']); } catch (_) {
    return '這個瀏覽器還不支援 X25519 加密（需要 Chrome 133、Safari 17、Firefox 130 或更新的版本），所以不能收發。';
  }
  if (!window.indexedDB) return '這個瀏覽器不讓網頁保存金鑰（例如無痕模式），所以不能收發。';
  return null;
}
// IndexedDB can fail to answer at all (Safari has done so, and so does a deletion still waiting on another tab).
// The key has a second copy in localStorage, so a silent IndexedDB is given up on rather than waited for.
function keyDb() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(`cloudyfami-keys${STORE}`, 1);
    request.onupgradeneeded = () => request.result.createObjectStore('keys');
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
    setTimeout(() => reject(Object.assign(new Error('IndexedDB did not answer'), { silent: true })), 3000);
  });
}
function keyRequest(db, mode, work) {
  return new Promise((resolve, reject) => {
    const request = work(db.transaction('keys', mode).objectStore('keys'));
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}
// The key is kept as bytes in two places, IndexedDB and localStorage. iPhone browsers did not keep a
// CryptoKey stored in IndexedDB across a reload (2026-12-02), which gave the phone a new key every time
// and made every peer refuse it. In use the private key is imported non-extractable.
const keySlot = (name) => `cloudyfami-key${STORE}/${name}`;
function importPrivate(pkcs8) {
  return crypto.subtle.importKey('pkcs8', pkcs8, { name: 'X25519' }, false, ['deriveBits']);
}
// A record: { pkcs8, publicRaw, retired: [{ at, pkcs8, publicRaw }] }. Retired keys came with a key handed over
// from another device (ADR 0045) and still open messages sealed to them for OLD_KEY_SECONDS, as keys.py keeps.
const OLD_KEY_SECONDS = 14 * 24 * 3600;
const freshRetired = (retired) => (retired || []).filter((item) => item.at + OLD_KEY_SECONDS >= Date.now() / 1000);
// What this device keeps for `name`: the record, { legacy } for a CryptoKey pair saved by an earlier version, or null.
async function keyRecord(name) {
  let silent = false;
  try {
    const found = await keyRequest(await keyDb(), 'readonly', (store) => store.get(name));
    if (found && found.privateKey && found.publicKey) return { legacy: found };
    if (found && found.pkcs8 && found.publicRaw) {
      return { pkcs8: new Uint8Array(found.pkcs8), publicRaw: new Uint8Array(found.publicRaw),
        retired: (found.retired || []).map((item) => ({ at: item.at, pkcs8: new Uint8Array(item.pkcs8), publicRaw: new Uint8Array(item.publicRaw) })) };
    }
  } catch (error) { silent = !!error.silent; /* fall through to localStorage */ }
  try {
    const text = JSON.parse(localStorage.getItem(keySlot(name)) || 'null');
    if (text) {
      return { pkcs8: fromBase64(text.pkcs8), publicRaw: fromBase64(text.publicRaw),
        retired: (text.retired || []).map((item) => ({ at: item.at, pkcs8: fromBase64(item.pkcs8), publicRaw: fromBase64(item.publicRaw) })) };
    }
  } catch (_) { /* no usable copy */ }
  if (silent) {
    // IndexedDB may still hold a key only it has (pages before 2565626 kept none in localStorage). Making a
    // new one now would replace it on the platform and make every peer refuse this device.
    throw Object.assign(new Error('這台裝置存的資料一時讀不到，請重新整理頁面'), { reload: true });
  }
  return null;
}
async function loadKey(name) {
  const record = await keyRecord(name);
  if (!record) return null;
  if (record.legacy) {
    return { privateKey: record.legacy.privateKey, publicRaw: new Uint8Array(await crypto.subtle.exportKey('raw', record.legacy.publicKey)), retired: [] };
  }
  try {
    const retired = [];
    for (const item of freshRetired(record.retired)) retired.push({ privateKey: await importPrivate(item.pkcs8), publicRaw: item.publicRaw });
    return { privateKey: await importPrivate(record.pkcs8), publicRaw: record.publicRaw, retired };
  } catch (_) { return null; }
}
async function saveKey(name, record) {
  const retired = freshRetired(record.retired);
  let kept = false;
  try { await keyRequest(await keyDb(), 'readwrite', (store) => store.put({ ...record, retired }, name)); kept = true; } catch (_) { /* try the other place */ }
  try {
    localStorage.setItem(keySlot(name), JSON.stringify({ pkcs8: toBase64(record.pkcs8), publicRaw: toBase64(record.publicRaw),
      retired: retired.map((item) => ({ at: item.at, pkcs8: toBase64(item.pkcs8), publicRaw: toBase64(item.publicRaw) })) }));
    kept = true;
  } catch (_) { /* IndexedDB may still have it */ }
  if (!kept) throw new Error('這個瀏覽器不讓網頁保存金鑰');
}
const freshKeys = new Set();  // names whose key was generated in this page load
const identities = new Map();  // name -> promise of { privateKey, publicRaw, retired, publishedWith }
function myIdentity(name) {
  if (!identities.has(name)) {
    identities.set(name, (async () => {
      const saved = await loadKey(name);
      if (saved) return { ...saved, publishedWith: null };
      const pair = await crypto.subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
      const record = { pkcs8: new Uint8Array(await crypto.subtle.exportKey('pkcs8', pair.privateKey)),
        publicRaw: new Uint8Array(await crypto.subtle.exportKey('raw', pair.publicKey)) };
      await saveKey(name, { ...record, retired: [] });
      freshKeys.add(name);
      // Ask the browser not to evict this site's storage; losing the key means every peer must re-trust.
      try { if (navigator.storage && navigator.storage.persist) navigator.storage.persist(); } catch (_) {}
      return { privateKey: await importPrivate(record.pkcs8), publicRaw: record.publicRaw, retired: [], publishedWith: null };
    })());
    identities.get(name).catch(() => identities.delete(name));  // let a later call try again
  }
  return identities.get(name);
}
async function publishedIdentity(name) {
  const me = await myIdentity(name);
  if (me.publishedWith !== myToken()) {
    await api('PUT', `/v1/keys/${path(name)}`, { public_key: toBase64(me.publicRaw) });
    me.publishedWith = myToken();
  }
  return me;
}

// Peer keys are pinned whole the first time they are used (trust on first use), per name on this device,
// as hex like keys.py. Pins saved before that hold the 8-byte fingerprint; their own key upgrades them.
const pinnedFp = (pinned) => pinned.length === 64 ? displayFp(unhex(pinned)) : showFp(pinned);
function pins(me) { try { return JSON.parse(localStorage.getItem(`cloudyfami-pins${STORE}/${me}`) || '{}'); } catch (_) { return {}; } }
function savePins(me, value) { try { localStorage.setItem(`cloudyfami-pins${STORE}/${me}`, JSON.stringify(value)); } catch (_) {} }
const peerKeys = new Map();
// peer -> { hca, at }: held to the HCA rules, looked up again after a minute, as in PortalClient.
const peerIsHca = new Map();
// Same as http_link._held_to_hca_rules: while the portal is phase one open (#129) no HCA is.
function heldToHcaRules(record) { return record.hca === true && record.phase_one_open !== true; }
async function senderIsHca(peer) {
  const known = peerIsHca.get(peer);
  if (known && Date.now() - known.at < 60000) return known.hca;
  let record;
  try {
    record = await api('GET', `/v1/keys/${path(peer)}`);
  } catch (error) {
    // Keep the last answer and look again with the next message, as PortalClient does.
    if (known) return known.hca;
    throw error;
  }
  // Only phase one open lets an HCA off the rules, as in PortalClient.
  const held = heldToHcaRules(record) || (Boolean(known && known.hca) && record.phase_one_open !== true);
  peerIsHca.set(peer, { hca: held, at: Date.now() });
  return held;
}
async function directoryKey(peer) {
  try {
    const record = await api('GET', `/v1/keys/${path(peer)}`);
    peerIsHca.set(peer, { hca: heldToHcaRules(record), at: Date.now() });
    return fromBase64(record.public_key);
  } catch (error) {
    if (error.status !== 404) throw error;
    const missing = new Error(`${peer} 還沒有登記金鑰，等對方先上線一次`);
    missing.unknownPeer = true;
    throw missing;
  }
}
async function peerKey(me, peer) {
  const cached = `${me}\n${peer}`;
  if (peerKeys.has(cached)) return peerKeys.get(cached);
  const raw = await directoryKey(peer);
  const pinned = pins(me);
  const known = pinned[peer];
  if (known !== hex(raw)) {
    if (known && known !== hex(await fingerprint(raw))) {
      const changed = new Error(`${peer} 的金鑰變了：記下的是 ${await pinnedFp(known)}。`
        + `請對方用電話或當面唸出指紋，填進「信任對方的新金鑰」旁邊的欄位再按`);
      changed.keyChanged = true;
      throw changed;
    }
    savePins(me, { ...pinned, [peer]: hex(raw) });
  }
  peerKeys.set(cached, raw);
  return raw;
}
async function pairWith(me, peer, sending) {
  const mine = await publishedIdentity(me);
  return { privateKey: mine.privateKey, myPublic: mine.publicRaw, peerPublic: await peerKey(me, peer), sending,
    retired: mine.retired || [] };
}
async function sealedEnvelope(id, sender, recipient, kind, plain) {
  const createdAt = Math.floor(Date.now() / 1000);
  const key = await pairKey(await pairWith(sender, recipient, true), unhex(id), 'msg');
  // The console labels nothing it sends: one 0 byte, Label.to_bytes(None).
  const body = await sealBody(key, headerAad(id, sender, recipient, createdAt, kind), concat(Uint8Array.of(0), plain));
  return { id, sender, recipient, created_at: createdAt, kind, body: toBase64(body), size: body.length, sha256: await sha256(body) };
}
async function openFileInfo(pair, message, manifest) {
  // The key comes from the message's sender, the sealed details from the manifest's: they must be one.
  if (manifest.id !== message.id || manifest.sender !== message.sender || manifest.recipient !== message.recipient
      || manifest.created_at !== message.created_at) throw new Error('檔案清單和訊息標頭對不起來');
  const aad = headerAad(manifest.id, manifest.sender, manifest.recipient, manifest.created_at, 'transfer');
  const raw = await openBody(await pairKey(pair, unhex(manifest.id), 'msg'), aad, fromBase64(manifest.sealed || ''));
  const info = JSON.parse(new TextDecoder().decode(raw));
  if (info.chunks.length !== manifest.chunks.length || info.chunk_size + TAG !== manifest.chunk_size
      || info.size + TAG * info.chunks.length !== manifest.size) throw new Error('檔案清單和封裝的內容對不起來');
  return { ...info, chunkKey: await pairKey(pair, unhex(manifest.id), 'chunk') };
}
// The data category and provenance sealed in front of a message (#99), the same bytes as Label.to_bytes in
// envelope.py: category code, 0 for none | source code, 0 for none | generated_at (4) | version length | version.
const CATEGORIES = [null, 'general', 'device_status', 'event_summary', 'manual_entry', 'short_signal'];
const SOURCES = [null, 'sensed', 'stated', 'inferred'];
const CATEGORY_NAMES = { general: '一般訊息', device_status: '設備狀態', event_summary: '事件摘要',
  manual_entry: '手冊條目', short_signal: '結構化短訊號' };
const SOURCE_NAMES = { sensed: '感測', stated: '人的陳述', inferred: 'HCA 推測' };
function readLabel(raw) {
  if (raw.length < 1) throw new Error('缺標示欄');
  if (raw[0] === 0) return { label: null, plain: raw.subarray(1) };
  const category = CATEGORIES[raw[0]];
  if (!category || raw.length < 2) throw new Error('資料類別不認得');
  if (raw[1] === 0) return { label: { category, provenance: null }, plain: raw.subarray(2) };
  const source = SOURCES[raw[1]];
  if (!source || raw.length < 7) throw new Error('來源標示不認得');
  const generatedAt = new DataView(raw.buffer, raw.byteOffset + 2, 4).getUint32(0);
  const length = raw[6];
  if (length < 1 || length > 32 || raw.length < 7 + length) throw new Error('來源標示的版本不完整');
  const version = new TextDecoder('utf-8', { fatal: true }).decode(raw.subarray(7, 7 + length));
  return { label: { category, provenance: { source, generated_at: generatedAt, version } }, plain: raw.subarray(7 + length) };
}
// Same as envelope.hca_defect: why a message from a household's HCA must not be used, or null.
function hcaDefect(kind, label) {
  if (kind === 'receipt') return null;
  if (kind === 'file' || kind === 'transfer') return 'HCA 不能送檔案類訊息';
  if (!label) return 'HCA 送出的訊息缺資料類別與來源標示，不合格';
  if (!label.provenance) return 'HCA 送出的訊息缺來源標示，不合格';
  return null;
}
function labelText(label) {
  if (!label) return '';
  const { provenance } = label;
  return CATEGORY_NAMES[label.category] + (provenance ? `｜${SOURCE_NAMES[provenance.source]} ${provenance.version}` : '');
}
// What arrived: { message, plain, label } opened, { message, manifest, file } for a file, { message, refused } when it
// must not be shown, or { message, waiting } when its sender's key is not here yet and it comes again later.
async function openIncoming(name, message) {
  const opened = await openWithPeerKey(name, message);
  // The sender's key was looked up earlier on this page and may have changed since: look it up again.
  if (opened.unopened && peerKeys.delete(`${name}\n${message.sender}`)) return openWithPeerKey(name, message);
  return opened;
}
async function openWithPeerKey(name, message) {
  let pair;
  try { pair = await pairWith(name, message.sender, false); } catch (error) {
    if (error.unknownPeer) return { message, waiting: error.message };
    if (error.keyChanged) return { message, refused: error.message };
    throw error;
  }
  const attempt = async (keys) => {
    const body = fromBase64(message.body);
    if (message.kind === 'transfer') {
      const manifest = JSON.parse(new TextDecoder().decode(body));
      return { message, manifest, file: await openFileInfo(keys, message, manifest), label: null };
    }
    const aad = headerAad(message.id, message.sender, message.recipient, message.created_at, message.kind);
    return { message, raw: await openBody(await pairKey(keys, unhex(message.id), 'msg'), aad, body) };
  };
  let opened = null;
  // The current key first, then keys this person retired lately (sealed to before a key was replaced).
  for (const keys of [pair, ...(pair.retired || []).map((old) => ({ ...pair, privateKey: old.privateKey, myPublic: old.publicRaw }))]) {
    try { opened = await attempt(keys); break; } catch (_) { /* the next key */ }
  }
  if (!opened) return { message, refused: `打不開：內容在途中被改過，或不是 ${message.sender} 封裝的`, unopened: true };
  if (opened.raw) {
    try { Object.assign(opened, readLabel(opened.raw)); } catch (error) {
      return { message, refused: `打得開，但${error.message}` };
    }
  }
  const defect = await senderIsHca(message.sender) ? hcaDefect(message.kind, opened.label) : null;
  return defect ? { message, refused: defect } : opened;
}

// ---- handing this person's key to their new device (ADR 0045): the same bytes as pairing.py ----
// What each side must check is written at the top of pairing.py; home.html follows it step by step.
const PAIRING_INFO = encoder.encode('cloudyfami-pairing/v1');
const PKCS8_X25519 = unhex('302e020100300506032b656e04220420');  // the fixed PKCS#8 head of a raw X25519 key
const pairingFailed = (text) => Object.assign(new Error(text), { pairing: true });
function exactBytes(text, size) {
  let raw;
  try { raw = fromBase64(String(text)); } catch (_) { throw pairingFailed('配對資料長度不對'); }
  if (raw.length !== size) throw pairingFailed('配對資料長度不對');
  return raw;
}
function rawPrivate(pkcs8) {
  if (pkcs8.length !== 48 || hex(pkcs8.subarray(0, 16)) !== hex(PKCS8_X25519)) throw pairingFailed('這台裝置的金鑰格式不能交接');
  return pkcs8.slice(16);
}
const pkcs8Of = (raw) => concat(PKCS8_X25519, raw);
async function publicOfRaw(raw) {
  const key = await crypto.subtle.importKey('pkcs8', pkcs8Of(raw), { name: 'X25519' }, true, ['deriveBits']);
  const x = (await crypto.subtle.exportKey('jwk', key)).x;
  return fromBase64(x.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - x.length % 4) % 4));
}
async function pairingKeyPair(raw = null) {
  if (raw) return { privateKey: await importPrivate(pkcs8Of(raw)), publicRaw: await publicOfRaw(raw) };
  const pair = await crypto.subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
  return { privateKey: pair.privateKey, publicRaw: new Uint8Array(await crypto.subtle.exportKey('raw', pair.publicKey)) };
}
const pairingCommit = (pairingRaw, newRandom) => digest(concat(encoder.encode('cloudyfami-pairing-commit/v1'), pairingRaw, newRandom));
async function pairingDigits(pairingRaw, approverRaw, newRandom, approverRandom) {
  const sum = await digest(concat(encoder.encode('cloudyfami-pairing-sas/v1'), pairingRaw, approverRaw, newRandom, approverRandom));
  return String(new DataView(sum.buffer).getBigUint64(0) % 1000000n).padStart(6, '0');
}
async function bundleKey(privateKey, peerRaw, code, approverRaw, pairingRaw) {
  if (peerRaw.length !== 32) throw pairingFailed('配對用的金鑰不對');
  let shared;
  try {
    const peer = await crypto.subtle.importKey('raw', peerRaw, { name: 'X25519' }, false, []);
    shared = await crypto.subtle.deriveBits({ name: 'X25519', public: peer }, privateKey, 256);
  } catch (_) { throw pairingFailed('配對用的金鑰不對'); }  // a low-order or malformed key
  const ikm = await crypto.subtle.importKey('raw', shared, 'HKDF', false, ['deriveBits']);
  const bits = await crypto.subtle.deriveBits({ name: 'HKDF', hash: 'SHA-256', salt: encoder.encode(code),
    info: concat(PAIRING_INFO, approverRaw, pairingRaw) }, ikm, 256);
  return crypto.subtle.importKey('raw', bits, 'AES-GCM', false, ['encrypt', 'decrypt']);
}
// Python's json.dumps(..., ensure_ascii=False) for the bundle's plain values, so both sides seal the same bytes.
function pyJson(value) {
  if (Array.isArray(value)) return `[${value.map(pyJson).join(', ')}]`;
  if (value && typeof value === 'object') return `{${Object.entries(value).map(([k, v]) => `${JSON.stringify(k)}: ${pyJson(v)}`).join(', ')}}`;
  return JSON.stringify(value);
}
// The approving device's side: seal `name`'s key to the new device. `retired` [{ at, raw }], `pins` { peer: hex }.
async function sealPairingBundle(approver, pairingRaw, code, name, boxRaw, { retired = [], pins = {}, nonce = null } = {}) {
  if (pairingRaw.length !== 32) throw pairingFailed('配對用的金鑰不對');
  const content = { name, box_key: toBase64(boxRaw) };
  if (retired.length) content.retired = retired.map((item) => ({ at: Math.floor(item.at), key: toBase64(item.raw) }));
  if (Object.keys(pins).length) content.pins = pins;
  const iv = nonce || crypto.getRandomValues(new Uint8Array(12));
  const key = await bundleKey(approver.privateKey, pairingRaw, code, approver.publicRaw, pairingRaw);
  const box = await crypto.subtle.encrypt({ name: 'AES-GCM', iv, additionalData: PAIRING_INFO }, key, encoder.encode(pyJson(content)));
  return concat(iv, new Uint8Array(box));
}
// The new device's side: { name, boxRaw, retired: [{ at, raw }] only those still kept, pins: { peer: hex } }.
async function openPairingBundle(pairing, approverRaw, code, bundle) {
  if (bundle.length <= 12 + TAG) throw pairingFailed('金鑰包太短');
  const key = await bundleKey(pairing.privateKey, approverRaw, code, approverRaw, pairing.publicRaw);
  let data;
  try {
    const plain = await crypto.subtle.decrypt({ name: 'AES-GCM', iv: bundle.subarray(0, 12), additionalData: PAIRING_INFO }, key, bundle.subarray(12));
    data = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(plain));
  } catch (_) { throw pairingFailed('金鑰包打不開，不是這次配對的'); }
  if (!data || typeof data.name !== 'string') throw pairingFailed('金鑰包的內容不對');
  const boxRaw = exactBytes(data.box_key, 32);
  const now = Date.now() / 1000;
  const retired = (Array.isArray(data.retired) ? data.retired : [])
    .filter((item) => item && Number.isInteger(item.at) && item.at <= now + 60 && item.at + OLD_KEY_SECONDS >= now)
    .map((item) => ({ at: item.at, raw: exactBytes(item.key, 32) }));
  const pins = {};
  for (const [peer, value] of Object.entries(data.pins && typeof data.pins === 'object' ? data.pins : {})) {
    if (typeof value === 'string' && (value.length === 64 || value.length === 16) && /^[0-9a-f]+$/i.test(value)) pins[peer] = value.toLowerCase();
  }
  return { name: data.name, boxRaw, retired, pins };
}

// ---- small helpers ----
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const clock = (seconds) => new Date(seconds * 1000).toLocaleTimeString('zh-TW', { hour12: false });
const sizeText = (n) => n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : n >= 1024 ? `${(n / 1024).toFixed(1)} KB` : `${n} B`;
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === 'class') node.className = value;
    else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value);
  }
  for (const child of children) if (child != null) node.append(child);
  return node;
}
const path = (name) => encodeURIComponent(name);

// The platform this page talks to: itself when the platform served it, or the one named by the
// console served from this computer (`cloudyfami-portal console --platform URL`, #107).
const PLATFORM = document.querySelector('meta[name="cloudyfami-platform"]')?.content || '';
const PLATFORM_HOST = new URL(PLATFORM || location.href).host;
// What this browser keeps (keys, pinned peers, the token) is kept per platform: the console served from
// this computer is one site whichever platform it talks to, and one platform must not get another's.
const STORE = PLATFORM ? ` @${new URL(PLATFORM).origin}` : '';
const REFUSED = {
  401: '平台不認得這個憑證：沒填、填錯、已換新或已停用',
  403: '這個身分沒有權限做這件事',
};
async function api(method, url, body) {
  const options = { method, headers: {} };
  if (myToken()) options.headers.Authorization = `Bearer ${myToken()}`;
  if (body instanceof Uint8Array) { options.body = body; options.headers['Content-Type'] = 'application/octet-stream'; }
  else if (body !== undefined) { options.body = JSON.stringify(body); options.headers['Content-Type'] = 'application/json'; }
  let response;
  try { response = await fetch(PLATFORM + url, options); }
  catch (error) { setConnection(false); throw new Error('連不上平台'); }
  setConnection(true);
  if (!response.ok) {
    let data = {};
    try { data = await response.json(); } catch (_) {}
    let message;
    if (data.code === 'not_permitted') message = `沒有通訊許可：${data.error}`;
    else {
      let detail = data.error || response.statusText;
      if (data.code) detail = `${data.code}: ${detail}`;
      message = `${response.status} ${REFUSED[response.status] || detail}`;
    }
    const error = new Error(message);
    error.status = response.status;
    error.code = data.code;
    throw error;
  }
  const type = response.headers.get('Content-Type') || '';
  return type.includes('json') ? response.json() : new Uint8Array(await response.arrayBuffer());
}

// ---- waiting for a compute worker's reply (docs/compute.md) ----
// reply id -> { worker, resolve }; the inbox loop may pick the reply up first. Anyone who learns the
// question's id can derive the reply id, so only a reply whose sender is the worker settles it.
const pendingAnswers = new Map();
const ASK_TIMEOUT = 180;
function settleAnswer(incoming) {
  const pending = pendingAnswers.get(incoming.message.id);
  if (!pending || incoming.waiting || incoming.message.sender !== pending.worker) return false;
  pendingAnswers.delete(incoming.message.id);
  pending.resolve(incoming);
  return true;
}
async function waitForAnswer(name, worker, replyId, timeout = ASK_TIMEOUT) {
  const arrived = new Promise((resolve) => pendingAnswers.set(replyId, { worker, resolve }));
  const deadline = Date.now() + timeout * 1000;
  let message = null;
  const poll = (async () => {
    while (pendingAnswers.has(replyId) && Date.now() < deadline) {
      try {
        const data = await api('GET', `/v1/inbox/${path(name)}?wait=20&only=${replyId}`);
        if (data.messages.length) {
          const incoming = await openIncoming(name, data.messages[0]);
          if (settleAnswer(incoming)) return;
          await sleep(3000);
        }
      } catch (error) {
        if (error.status === 401 || error.status === 403) { pendingAnswers.delete(replyId); throw error; }
        await sleep(3000);
      }
    }
  })();
  message = await Promise.race([arrived, poll.then(() => arrived), sleep(timeout * 1000).then(() => null)]);
  pendingAnswers.delete(replyId);
  return message;
}

// ---- fetching a file ----
async function fetchTransfer(manifest, info, status) {
  const whole = new Uint8Array(info.size);
  let at = 0;
  for (let index = 0; index < manifest.chunks.length; index++) {
    let data;
    for (let attempt = 0; attempt < 3; attempt++) {
      status.textContent = `下載並解密 ${index + 1}/${manifest.chunks.length}`;
      data = await api('GET', `/v1/transfers/${manifest.id}/chunks/${index}`);
      if (await sha256(data) === manifest.chunks[index]) break;
      data = null;
    }
    if (!data) throw new Error(`第 ${index + 1} 塊三次核對都不符`);
    let plain;
    try { plain = await openChunk(info.chunkKey, manifest.id, index, data); } catch (_) {
      throw new Error(`第 ${index + 1} 塊打不開：被改過，或不是 ${manifest.sender} 封裝的`);
    }
    if (await sha256(plain) !== info.chunks[index]) throw new Error(`第 ${index + 1} 塊解密後雜湊值不符`);
    whole.set(plain, at);
    at += plain.length;
  }
  if (await sha256(whole) !== info.sha256) throw new Error('整個檔案的雜湊值不符');
  return whole;
}

// ---- sending a file: sealed chunk by chunk, as transfer.py does ----
// onProgress(step, done, total): step is 'seal' then 'upload'; returns the transfer's message id.
async function sendFileBytes(sender, recipient, name, data, onProgress = () => {}) {
  const count = Math.ceil(data.length / CHUNK);
  const id = randomId();
  const createdAt = Math.floor(Date.now() / 1000);
  const pair = await pairWith(sender, recipient, true);
  const chunkKey = await pairKey(pair, unhex(id), 'chunk');
  const plainHashes = [], sealedChunks = [], sealedHashes = [];
  for (let i = 0; i < count; i++) {
    const piece = data.subarray(i * CHUNK, (i + 1) * CHUNK);
    plainHashes.push(await sha256(piece));
    sealedChunks.push(await sealChunk(chunkKey, id, i, piece));
    sealedHashes.push(await sha256(sealedChunks[i]));
    onProgress('seal', i + 1, count * 2);
  }
  const info = { name, size: data.length, sha256: await sha256(data), chunk_size: CHUNK, chunks: plainHashes };
  const sealed = await sealBody(await pairKey(pair, unhex(id), 'msg'), headerAad(id, sender, recipient, createdAt, 'transfer'),
    encoder.encode(JSON.stringify(info)));
  const manifest = { id, sender, recipient, created_at: createdAt, size: data.length + TAG * count,
    sha256: await sha256(concat(...sealedChunks)), chunk_size: CHUNK + TAG, chunks: sealedHashes, sealed: toBase64(sealed) };
  const record = await api('POST', '/v1/transfers', manifest);
  for (const [n, index] of record.missing.entries()) {
    await api('PUT', `/v1/transfers/${id}/chunks/${index}`, sealedChunks[index]);
    onProgress('upload', count + n + 1, count * 2);
  }
  return id;
}

// ---- what this device has acknowledged, so a repeat delivery is not shown twice ----
function ackedSet(name) {
  try { return new Set(JSON.parse(localStorage.getItem(`cloudyfami-acked${STORE}/${name}`) || '[]')); } catch (_) { return new Set(); }
}
function remember(name, id) {
  const ids = [...ackedSet(name), id].slice(-500);
  try { localStorage.setItem(`cloudyfami-acked${STORE}/${name}`, JSON.stringify(ids)); } catch (_) {}
}
async function acknowledge(name, id) {
  await api('POST', `/v1/inbox/${path(name)}/${id}/ack`, {});
  remember(name, id);
}
