"""The `cloudyfami-portal` command: run a relay, or act as a client of one."""
import argparse
import base64
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from pathlib import Path
from urllib import parse

from . import inbox
from .endorsement import fingerprint as endorsement_fingerprint
from .endorsement import same_fingerprint
from .envelope import Category, EnvelopeError, Kind, Label, Provenance, Source
from .http_link import AccessLog, HttpLink, PortalClient, PortalError
from .identity import Registry, RegistryError, Role
from .keys import KeyStore, KeyStoreError
from .relay import DeliveryPolicy, Relay, State
from .sealing import SealError
from .transfer import DEFAULT_SPOOL_LIMIT, TransferError, Transfers

DEFAULT_CONFIG = Path('~/.config/cloudyfami-portal/client.toml').expanduser()
DEFAULT_STATE_DIR = Path('~/.local/state/cloudyfami-portal')


class SettingsError(SystemExit):
    pass


def read_token(token_file=None, config=None):
    """This client's token: CLOUDYFAMI_PORTAL_TOKEN, then `token_file`, then the config's `token`.

    There is deliberately no --token flag: a token on the command line shows up in `ps`.
    """
    if token := os.environ.get('CLOUDYFAMI_PORTAL_TOKEN'):
        return token.strip()
    if token_file:
        path = Path(token_file).expanduser()
        try:
            return path.read_text(encoding='utf-8').strip()
        except OSError as error:
            raise SettingsError(f'cannot read token file {path}: {error}') from error
    return (config or {}).get('token')


def client_settings(args, *, portal=True):
    """Portal URL, client name and token: command line first, then environment, then the config file.

    With `portal=False` only the name is needed, for commands that stay on this machine."""
    config_path = args.config or os.environ.get('CLOUDYFAMI_PORTAL_CONFIG')
    config = {}
    if config_path or DEFAULT_CONFIG.exists():
        path = Path(config_path).expanduser() if config_path else DEFAULT_CONFIG
        try:
            config = tomllib.loads(path.read_text(encoding='utf-8'))
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise SettingsError(f'cannot read config {path}: {error}') from error
    url = args.url or os.environ.get('CLOUDYFAMI_PORTAL_URL') or config.get('url')
    name = args.name or os.environ.get('CLOUDYFAMI_PORTAL_NAME') or config.get('name')
    if not portal:
        if not name:
            raise SettingsError('set this client\'s name with --name, CLOUDYFAMI_PORTAL_NAME, or a config file')
        return url, name, None
    if not url or not name:
        raise SettingsError('set the portal URL and this client\'s name with --url/--name, '
                            'CLOUDYFAMI_PORTAL_URL/CLOUDYFAMI_PORTAL_NAME, or a config file')
    token = read_token(args.token_file, config)
    if not token:
        raise SettingsError('set this client\'s token with CLOUDYFAMI_PORTAL_TOKEN, --token-file, '
                            'or `token` in the config file; the portal operator issues it with `admin add`')
    return url, name, token


def state_folder(args=None):
    """Where a client keeps its keys and the ids it acknowledged: --state-dir, then environment, then default."""
    folder = getattr(args, 'state_dir', None) or os.environ.get('CLOUDYFAMI_PORTAL_STATE_DIR') or DEFAULT_STATE_DIR
    return Path(folder).expanduser()


def acked_file(args, name):
    return state_folder(args) / f'acked-{parse.quote(name, safe="")}.txt'


def connect(url, name, token, *, state_dir=None, acked_file=None):
    """A client that seals what it sends and opens what it receives, with its key made if it has none."""
    keys = KeyStore(state_dir or state_folder(), name)
    keys.create()
    return PortalClient(url, name, token=token, keys=keys, acked_file=acked_file)


def _client(args):
    """A client for status and log commands, which neither seal nor open anything."""
    url, name, token = client_settings(args)
    return PortalClient(url, name, token=token)


def _sealing_client(args, *, receiving=False):
    url, name, token = client_settings(args)
    return connect(url, name, token, state_dir=state_folder(args),
                   acked_file=acked_file(args, name) if receiving else None)


def _print(args, record, text):
    print(json.dumps(record, ensure_ascii=False) if args.json else text, flush=True)


def _wait_for_receipt(client, args, message_id):
    if args.wait_ack <= 0:
        return None
    return client.status(message_id, until=State.ACKED, wait=args.wait_ack)['state']


def cmd_ask(args):
    from .compute import ComputeError, ComputeRequest, ask

    client = _sealing_client(args)
    prompt = args.prompt if args.prompt is not None else sys.stdin.read()
    try:
        overrides = None
        for item in args.override or ():
            field, equals, value = item.partition('=')
            if not equals or not field.strip():
                raise ComputeError(f'--override wants FIELD=VALUE, got {item!r}')
            overrides = {**(overrides or {}), field.strip(): value.strip()}
        request = ComputeRequest(prompt, system=args.system or '', data_class=args.data_class, prefer=args.prefer,
                                 max_cost_usd=args.max_cost, max_output_tokens=args.max_tokens, overrides=overrides)
    except ComputeError as error:
        raise SettingsError(f'cannot ask: {error}') from error
    try:
        reply = ask(client, args.to, request, timeout=args.wait)
    except TimeoutError as error:
        print(f'cloudyfami-portal: {error}', file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(reply.__dict__, ensure_ascii=False), flush=True)
    elif reply.status == 'ok':
        print(reply.text, flush=True)
        print(f'（{reply.model or "未註明模型"}，US${reply.cost_usd:.4f}）', file=sys.stderr)
    else:
        code = f'（{reply.code}）' if reply.code else ''
        print(f'{args.to} 回覆 {reply.status}{code}：{reply.reason}', file=sys.stderr)
    return 0 if reply.status == 'ok' else 1


CATEGORY_TEXT = {Category.GENERAL: '一般訊息', Category.DEVICE_STATUS: '設備狀態', Category.EVENT_SUMMARY: '事件摘要',
                 Category.MANUAL_ENTRY: '手冊條目', Category.SHORT_SIGNAL: '結構化短訊號'}
SOURCE_TEXT = {Source.SENSED: '感測', Source.STATED: '人的陳述', Source.INFERRED: 'HCA 推測'}


def _label(args):
    if args.source and not args.category:
        raise SettingsError('--source needs --category')
    if bool(args.source) != bool(args.source_version):
        raise SettingsError('--source and --source-version go together')
    if not args.category:
        return None
    provenance = Provenance(Source[args.source.upper()], int(time.time()), args.source_version) \
        if args.source else None
    try:
        return Label(Category[args.category.upper()], provenance)
    except EnvelopeError as error:
        raise SettingsError(f'cannot label: {error}') from error


def _describe_label(label):
    if label is None:
        return ''
    text = CATEGORY_TEXT[label.category]
    if label.provenance:
        provenance = label.provenance
        text += f'｜{SOURCE_TEXT[provenance.source]} {provenance.version}'
    return f'〈{text}〉'


def cmd_send(args):
    client = _sealing_client(args)
    kind = Kind.SIGNAL if args.signal else Kind.TEXT
    label = _label(args)
    text = args.text if args.text is not None else sys.stdin.read()
    sent = client.reply(args.reply_to, args.recipient, text, kind, label=label) if args.reply_to else \
        client.send(args.recipient, text, kind, label=label)
    state = _wait_for_receipt(client, args, sent.id) or 'queued'
    _print(args, {'id': sent.id, 'recipient': args.recipient, 'size': sent.size, 'state': state},
           f'{sent.id} → {args.recipient}（{sent.size} 位元組）：{state}')
    return 0 if args.wait_ack <= 0 or state == 'acked' else 1


def cmd_send_file(args):
    client = _sealing_client(args)
    _, info = client.send_file(args.recipient, args.path, chunk_size=args.chunk_size)
    state = _wait_for_receipt(client, args, info.id) or 'queued'
    _print(args, {'id': info.id, 'recipient': args.recipient, 'name': info.name, 'size': info.size,
                  'sha256': info.sha256, 'state': state},
           f'{info.id} → {args.recipient}：{info.name}（{info.size} 位元組，{info.chunk_count} 塊）：{state}')
    return 0 if args.wait_ack <= 0 or state == 'acked' else 1


def cmd_listen(args):
    client = _sealing_client(args, receiving=True)
    save_dir = Path(args.save_dir).expanduser()
    stop = threading.Event()
    handled = []

    def handle(envelope):
        record = inbox.store(client, envelope, save_dir)
        if args.exec:
            label = record.get('label') or {}
            env = {**os.environ, 'CLOUDYFAMI_MESSAGE_ID': envelope.id, 'CLOUDYFAMI_SENDER': envelope.sender,
                   'CLOUDYFAMI_KIND': record['kind'], 'CLOUDYFAMI_FILE': record.get('file', ''),
                   'CLOUDYFAMI_CATEGORY': label.get('category', ''),
                   'CLOUDYFAMI_SOURCE': (label.get('provenance') or {}).get('source', '')}
            stdin = b'' if 'file' in record else envelope.body
            result = subprocess.run(args.exec, shell=True, input=stdin, env=env, check=False)
            if result.returncode != 0:
                raise RuntimeError(f'handler exited with {result.returncode}')
        shown = f'檔案 {record["file"]}（{record["size"]} 位元組）' if 'file' in record else record['text']
        stamp = time.strftime('%H:%M:%S', time.localtime(envelope.created_at))
        _print(args, record, f'{stamp} {envelope.sender} [{record["kind"]}] {envelope.id[:8]} '
                             f'{_describe_label(envelope.label)}{shown}')
        handled.append(envelope.id)
        if args.count and len(handled) >= args.count:
            stop.set()

    until = time.monotonic() + args.timeout if args.timeout else None
    try:
        client.listen(handle, stop=stop, until=until, wait=args.wait)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
    return 0 if not args.count or len(handled) >= args.count else 1


def cmd_status(args):
    record = _client(args).status(args.message_id)
    if args.json:
        _print(args, record, '')
    else:
        print(f'{record["id"]} {record["sender"]}→{record["recipient"]} {record["size"]}B {record["state"]}'
              f'（投遞 {record["attempts"]} 次）')
        for step in record['history']:
            stamp = time.strftime('%H:%M:%S', time.localtime(step['at']))
            print(f'  {stamp} {step["state"]} [{step["link"]}]')
    return 0


def cmd_log(args):
    client = _client(args)
    items, transfers = client.transmissions(), client.transfers()
    if args.json:
        _print(args, {'transmissions': items, 'transfers': transfers}, '')
        return 0
    for item in items:
        stamp = time.strftime('%H:%M:%S', time.localtime(item['at']))
        print(f'{stamp} {item["id"][:8]} {item["sender"]}→{item["recipient"]} {item["kind"]} {item["size"]}B '
              f'{item["from"] or "-"}→{item["to"]} [{item["link"]}]')
    for item in transfers:
        reason = f'：{item["reason"]}' if item['reason'] else ''
        print(f'檔案 {item["id"][:8]} {item["size"]}B {item["chunks"]} 塊 {item["state"]}{reason}'
              f'（上傳 {item["uploads"]}、下載 {item["downloads"]}、重傳 {item["retransmissions"]}）')
    return 0


def cmd_clients(args):
    clients = _client(args).clients()
    if args.json:
        _print(args, {'clients': clients}, '')
        return 0
    for item in clients:
        stamp = time.strftime('%H:%M:%S', time.localtime(item['last_seen']))
        print(f'{item["name"]} {"在線" if item["online"] else "離線"}（最後出現 {stamp}，{item["link"]}）')
    return 0


REASON_TEXT = {'same_family': '同一家族', 'bonded': '紐帶家族', 'phase_one_open': '第一階段全開', 'research': '研究模式', 'same_household': '同一戶', 'service': '平台服務', 'mutual': '雙方都同意'}


def cmd_contacts(args):
    client = _client(args)
    if args.action == 'list':
        listing = client.contacts()
        if args.json:
            _print(args, listing, '')
            return 0
        household = f'屬於 {listing["household"]}' if listing['household'] else \
            '還沒分戶，只能和雙方都同意的對象、平台服務互傳'
        print(f'{listing["client"]} {household}。')
        print('可以互傳：' + ('、'.join(f'{item["name"]}（{REASON_TEXT[item["reason"]]}）'
                                      for item in listing['contacts']) or '沒有'))
        if listing['asked_me']:
            print(f'對方已同意、等你同意：{"、".join(listing["asked_me"])}（contacts add 對方 就能互傳）')
        if listing['i_asked']:
            print(f'你已同意、等對方同意：{"、".join(listing["i_asked"])}')
        return 0
    reply = client.add_contact(args.peer) if args.action == 'add' else client.remove_contact(args.peer)
    done = '已同意' if args.action == 'add' else '已收回同意'
    _print(args, reply, f'{done}和 {args.peer} 互傳。現在：{reply["note"]}')
    return 0


def cmd_mcp(args):
    from .mcp_server import McpServer, Policy, PolicyError, platform_open

    client = _sealing_client(args, receiving=True)
    state = state_folder(args)
    path = Path(args.policy).expanduser() if args.policy else state / f'mcp-{client.name}.toml'
    try:
        policy = Policy.load(path, required=bool(args.policy))
    except PolicyError as error:
        raise SettingsError(str(error)) from error
    for folder in (policy.quarantine or Path(args.save_dir).expanduser(), policy.outbox):
        if folder is not None and (folder.resolve().is_relative_to(state.resolve())
                                   or state.resolve().is_relative_to(folder.resolve())):
            raise SettingsError(f'{folder} 和狀態資料夾 {state} 重疊；收件與外送都要用另外的資料夾')
    if not path.exists():
        if platform_open(client):
            print(f'cloudyfami-portal mcp: 找不到設定檔 {path}；平台第一階段全開，可以送給任何已登記的客戶端',
                  file=sys.stderr)
        else:
            print(f'cloudyfami-portal mcp: 找不到設定檔 {path}，這個代理只能收、不能送', file=sys.stderr)
    elif not policy.recipients:
        print(f'cloudyfami-portal mcp: {path} 沒有列出收件人，這個代理只能收、不能送', file=sys.stderr)
    McpServer(client, args.save_dir, policy).serve()
    return 0


def _save_token(args, name, token):
    """Keep a token a new device just got, readable by this account only; returns where."""
    from urllib import parse

    folder = state_folder(args) / 'tokens'
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)
    path = folder / f'{parse.quote(name, safe="")}.token'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as target:
        target.write(token + '\n')
    return path


def cmd_devices(args):
    client = _client(args)
    if args.action == 'remove':
        if not args.device:
            raise SettingsError('devices remove needs the device id (see devices list)')
        client.remove_device(args.device)
        print(f'已移除裝置 {args.device}，它的登入碼立刻失效。', file=sys.stderr)
        return 0
    listing = client.devices()
    if args.json:
        _print(args, listing, '')
        return 0
    for device in listing['devices']:
        mark = '（這台）' if device['id'] == listing['current'] else ''
        seen = time.strftime('%m-%d %H:%M', time.localtime(device['last_seen'])) if device['last_seen'] else '—'
        print(f'{device["id"]}  {device["label"]}{mark}  最後上線 {seen}')
    return 0


def cmd_pair(args):
    """The new device's side: wait until one of the person's devices approves, then keep its keys."""
    from . import joining

    if not args.url:
        raise SettingsError('pair needs --url, the platform this device joins')
    pairing = joining.start(args.url, args.name, args.label)
    print(f'配對碼 {pairing.code}。請在 {args.name} 已登入的另一台裝置上執行：\n'
          f'  cloudyfami-portal approve {pairing.code}\n10 分鐘內有效。', flush=True)

    def same(digits):
        print(f'比對碼 {digits}', flush=True)
        return input('另一台裝置上顯示的 6 位數字也是這組嗎？一樣才輸入 y：').strip().lower() == 'y'

    name, token, private_key, retired, pins, sign_key, signers = pairing.wait(same)
    path = _save_token(args, name, token)
    KeyStore(state_folder(args), name).install(private_key, retired, pins, sign_key=sign_key, signers=signers)
    print(f'這台裝置已登入為 {name}，金鑰已交接。登入碼存在 {path}，之後用 --name {name} --token-file {path}。')
    return 0


def cmd_approve(args):
    """The approving device's side: hand this person's keys to their new device."""
    from . import joining

    client = _sealing_client(args)
    approval = joining.Approval.begin(client, args.code)
    print(f'「{approval.label}」要成為 {client.name} 的新裝置。那台裝置必須就在你手上；'
          f'別人打電話請你同意，不要同意。等它顯示比對碼…', flush=True)
    digits = approval.digits()
    print(f'這邊的比對碼是 {digits}。', flush=True)
    if input('新裝置上顯示的 6 位數字也是這組嗎？一樣才輸入 y：').strip().lower() != 'y':
        print('沒有同意，什麼都沒交出去。數字不一樣時，可能有人從中竄改，請在新裝置上重新開始。', file=sys.stderr)
        return 1
    approval.confirm()
    approval.approve()
    print(f'已同意，「{approval.label}」可以用了。', file=sys.stderr)
    return 0


def cmd_endorse(args):
    """Vouch for a family member's new key, after comparing the fingerprint their new device shows."""
    client = _sealing_client(args)
    client.endorse(args.name_to_endorse, args.fingerprint)
    print(f'已替 {args.name_to_endorse} 的新金鑰背書。認得你的人會自動接受它，畫面標示「由家人 {client.name} 確認」。',
          file=sys.stderr)
    return 0


def cmd_redeem(args):
    from . import joining

    if not args.url:
        raise SettingsError('redeem needs --url, the platform this device joins')
    name, token = joining.redeem(args.url, args.code, args.label)
    path = _save_token(args, name, token)
    print(f'這台裝置已登入為 {name}。登入碼存在 {path}。如果 {name} 已經在別台裝置上用過，請改用 pair 從那台交接金鑰；'
          f'第一次用的話，執行 cloudyfami-portal keys init --name {name} --token-file {path}。')
    return 0


def cmd_keys(args):
    url, name, token = client_settings(args, portal=args.action not in ('show', 'peers', 'trust-operator'))
    keys = KeyStore(state_folder(args), name)
    if args.action == 'peers':
        peers, vouched = keys.peers(), keys.vouched()
        if args.json:
            _print(args, {'peers': peers, **({'vouched': vouched} if vouched else {})}, '')
        else:
            for peer, fp in sorted(peers.items()):
                pinned, signer = keys.pinned(peer), keys.signer(peer)
                both = ''
                if signer is not None and pinned and len(pinned) == 64:
                    both = (f'｜兩把金鑰 {endorsement_fingerprint(bytes.fromhex(pinned), signer[0])}'
                            + ('（當面核對過）' if signer[1] else '（簽章金鑰是第一次聯絡時記下的；當面核對請比對這組）'))
                print(f'{peer} {fp}{both}' + (f'（{vouched[peer]["label"]}）' if peer in vouched else ''))
        return 0
    if args.action == 'show':
        both = endorsement_fingerprint(keys.public_key, keys.sign_public)
        _print(args, {'name': name, 'fingerprint': keys.fingerprint, 'endorse_fingerprint': both},
               f'{name} 的金鑰指紋：{keys.fingerprint}\n家人或營運端替你的新金鑰背書時核對這組：{both}')
        return 0
    if args.action == 'trust-operator':
        try:
            keys.trust_operator(bytes.fromhex(''.join(args.key.split())))
        except ValueError as error:
            raise SettingsError('the operator key is 64 hex characters, as the operator console printed it') from error
        print('之後由 Cloudyfami 營運端確認的新金鑰會自動接受，並標示「由 Cloudyfami 營運端確認」。', file=sys.stderr)
        return 0
    client = PortalClient(url, name, token=token, keys=keys)
    if args.action == 'trust':
        record = client._directory_record(args.peer)
        box_key = base64.b64decode(record['public_key'])
        sign_key = base64.b64decode(record['sign_key']) if record.get('sign_key') else None
        if sign_key and len(sign_key) == 32 and same_fingerprint(args.fingerprint, box_key, sign_key):
            # The combined fingerprint: both keys compared in person, so this one may vouch for others.
            keys.verify(args.peer, box_key, sign_key, args.fingerprint)
            _print(args, {'peer': args.peer, 'fingerprint': keys.peers()[args.peer], 'verified': True},
                   f'已核對並接受 {args.peer} 的兩把金鑰；之後他替家人背書，你這邊會自動接受')
            return 0
        old = keys.trust(args.peer, box_key, args.fingerprint)
        replaced = f'，取代原本記下的 {old}' if old else ''
        _print(args, {'peer': args.peer, 'fingerprint': keys.peers()[args.peer], 'replaced': old},
               f'已接受 {args.peer} 的金鑰 {keys.peers()[args.peer]}{replaced}')
        return 0
    if args.action == 'init':
        made = keys.create()
        client.publish_key()
        done = '產生並登記了金鑰' if made else '的金鑰已登記'
    else:
        replaced = keys.public_key
        keys.rotate()
        client.publish_key()
        client.endorse_own(replaced)   # vouched for with this person's own signing key, so peers take it (ADR 0045)
        done = '換了新金鑰並登記，用自己原本的簽章金鑰背書；舊金鑰留著，換之前寄來的訊息照樣打得開'
    _print(args, {'name': name, 'fingerprint': keys.fingerprint}, f'{name} {done}。指紋：{keys.fingerprint}')
    return 0


def cmd_demo(args):
    with tempfile.TemporaryDirectory() as folder:
        db = os.path.join(folder, 'portal.sqlite3')
        relay, registry = Relay(db), Registry(db)
        link = HttpLink(relay, registry=registry).start()
        try:
            alice, bob = (connect(link.url, name, registry.add(name, Role.CLIENT, customer='示範戶'),
                                  state_dir=folder) for name in ('甲', '乙'))
            operator = PortalClient(link.url, '營運', token=registry.add('營運', Role.OPERATOR))
            bob.publish_key()
            sent = alice.send('乙', '你好，這是經平台轉送的測試訊息')
            print(f'甲 送出 {sent.id}（{sent.size} 位元組，sha256 {sent.sha256[:12]}…）')
            print(f'平台上存的是密文（{relay.status(sent.message_id)["size"]} 位元組），平台自己打不開')
            for received in bob.receive(wait=2):
                print(f'乙 收到 {received.id}：{received.body.decode("utf-8")}')
                print(f'乙 核對雜湊值：{"一致" if received.sha256 == sent.sha256 else "不一致"}')
                bob.ack(received)
            print(f'甲 查到回條：{alice.status(sent.id, until=State.ACKED, wait=2)["state"]}')
            reply = bob.send('甲', '收到了')
            for received in alice.receive(wait=2):
                print(f'甲 收到 {received.id}：{received.body.decode("utf-8")}')
                alice.ack(received)
            print(f'乙 查到回條：{bob.status(reply.id, until=State.ACKED, wait=2)["state"]}')
            print('傳送紀錄（營運者才看得到）：')
            for item in operator.transmissions():
                stamp = time.strftime('%H:%M:%S', time.localtime(item['at']))
                print(f'  {stamp} {item["id"][:8]} {item["sender"]}→{item["recipient"]} {item["size"]}B '
                      f'{item["from"] or "-"}→{item["to"]} [{item["link"]}]')
        finally:
            link.stop()
            relay.close()
            registry.close()
    return 0


def _describe(principal):
    """One line of `admin list`."""
    parts = [principal.name, principal.role.value]
    if principal.home:
        parts.append(f'住在 {principal.home}')
    if principal.role is Role.CLIENT:
        if principal.customer:
            parts.append(f'屬於 {principal.customer}')
        elif not principal.service:
            parts.append('還沒分戶')
        parts += [label for flag, label in ((principal.external, '外部代理'), (principal.service, '平台服務'),
                                            (principal.hca, 'HCA'), (principal.research, '研究模式')) if flag]
    if principal.disabled:
        parts.append('已停用')
    return ' '.join(parts)


NO_HOUSEHOLD_NOTE = ('還沒分戶的客戶端不和任何人同戶，只能和雙方都同意的對象、平台服務互傳。'
                     '用 admin set NAME --customer 戶名 分戶。')


def cmd_home(args):
    from .home_gate import GateError, HomeGate

    try:
        gate = HomeGate(args.db, version='owner')
    except GateError as error:
        print(f'cloudyfami-portal home: {error}', file=sys.stderr)
        return 2
    try:
        if args.action == 'member':
            gate.set_member(args.name, may_consent=not args.cannot_consent)
            print(f'已記錄成員 {args.name}{"（目前不能自己同意）" if args.cannot_consent else ""}', file=sys.stderr)
        elif args.action == 'members':
            for name, may_consent in gate.members().items():
                print(name if may_consent else f'{name} 不能自己同意')
        elif args.action == 'grant':
            subjects = args.subject if args.subject is not None else args.consent
            made = gate.grant(args.recipient, Category[args.category.upper()], args.purpose,
                              time.time() + args.days * 86400, subjects=subjects, consented_by=args.consent)
            print(json.dumps(made.to_json(), ensure_ascii=False))
        elif args.action == 'grants':
            for grant in gate.grants():
                print(json.dumps(grant.to_json(), ensure_ascii=False))
        elif args.action == 'revoke':
            print(json.dumps(gate.revoke(args.grant_id).to_json(), ensure_ascii=False))
            print('已撤銷，之後不再放行。收件者若是另一戶的 HCA，HCA 下次連上平台時會要求對方刪除並回報。', file=sys.stderr)
        elif args.action == 'audit':
            for entry in gate.audit():
                print(json.dumps(entry, ensure_ascii=False))
        elif args.action == 'answered':
            gate.answered(args.question_id)
        else:
            for question in gate.owner_questions(open_only=not args.all):
                stamp = time.strftime('%m-%d %H:%M', time.localtime(question['asked_at']))
                done = '（已處理）' if question['answered_at'] else ''
                print(f'#{question["id"]} {stamp}{done} {question["text"]}')
    except (GateError, EnvelopeError) as error:
        print(f'cloudyfami-portal home: {error}', file=sys.stderr)
        return 2
    finally:
        gate.close()
    return 0


PHASE_ONE_TEXT = {
    True: '第一階段全開：已登記的客戶端之間不用通訊許可，HCA 可以傳檔、可以不附標示；沒有憑證的照舊擋在外面。',
    False: '第一階段全開已關：通訊許可、HCA 傳檔與標示、研究模式隔開照第二階段規則。',
}


def cmd_admin(args):
    registry = Registry(args.db)
    try:
        if args.action == 'add':
            token = registry.add(args.name, args.role, args.home, customer=args.customer,
                                 external=args.external, service=args.service, hca=args.hca,
                                 research=args.research)
            if token is None:
                print(f'已登記 {args.name}：住在 {args.home}，由基地代為收發，沒有自己的憑證。', file=sys.stderr)
            else:
                print(token)
                print(f'已登記 {args.name}（{args.role}）。上面是它的憑證，只顯示這一次，請現在存好。',
                      file=sys.stderr)
        elif args.action == 'set':
            changed = registry.set(args.name, customer=args.customer, external=args.external, service=args.service,
                                   hca=args.hca)
            print(f'已更新：{_describe(changed)}', file=sys.stderr)
        elif args.action == 'rotate':
            print(registry.rotate(args.name))
            print(f'{args.name} 換了新憑證，舊的已失效。新憑證只顯示這一次。', file=sys.stderr)
        elif args.action in ('disable', 'enable'):
            getattr(registry, args.action)(args.name)
            print(f'{args.name} 已{"停用" if args.action == "disable" else "啟用"}。', file=sys.stderr)
        elif args.action == 'quota':
            kilobytes, megabytes = args.max_message_kb, args.spool_mb
            quota = registry.set_quota(args.name, per_minute=args.per_minute,
                                       max_message_bytes=None if kilobytes is None else kilobytes * 1024,
                                       spool_bytes=None if megabytes is None else megabytes * 1024 * 1024,
                                       reset=args.reset)
            print(json.dumps({'name': args.name, **quota.to_json()}, ensure_ascii=False))
        elif args.action == 'phase-one':
            if args.state != 'show':
                registry.set_phase_one_open(args.state == 'on')
            print(PHASE_ONE_TEXT[registry.phase_one_open], file=sys.stderr)
        elif args.action == 'consents':
            consents = registry.own_consents()
            for granter, peer in sorted(consents):
                print(f'{granter} 同意 {peer}{"（雙方都同意）" if (peer, granter) in consents else ""}')
        else:
            principals = registry.list()
            for item in principals:
                print(_describe(item))
            if any(item.role is Role.CLIENT and not item.customer and not item.service for item in principals):
                print(NO_HOUSEHOLD_NOTE, file=sys.stderr)
    except (RegistryError, EnvelopeError) as error:
        print(f'cloudyfami-portal admin: {error}', file=sys.stderr)
        return 2
    finally:
        registry.close()
    return 0


def _base_config(path):
    from .gateway import DEFAULT_OTHERS_MAX_BYTES, DEFAULT_OTHERS_MAX_MESSAGES, BaseConfig

    try:
        data = tomllib.loads(Path(path).expanduser().read_text(encoding='utf-8'))
        config = BaseConfig(data['name'], dict(data.get('homes', {})), data.get('max_hops', 3),
                            data.get('relay_for_others', True),
                            data.get('others_max_messages', DEFAULT_OTHERS_MAX_MESSAGES),
                            data.get('others_max_bytes', DEFAULT_OTHERS_MAX_BYTES),
                            {base: bytes.fromhex(key) for base, key in data.get('base_keys', {}).items()})
        cloud, tick = data.get('cloud'), float(data.get('tick_seconds', 1.0))
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError, ValueError, AttributeError) as error:
        raise SettingsError(f'cannot use base config {path}: {error}') from error
    token = os.environ.get('CLOUDYFAMI_PORTAL_CLOUD_TOKEN') or data.get('cloud_token')
    if cloud and not token:
        raise SettingsError(f'base config {path} names a cloud but no cloud_token '
                            '(or set CLOUDYFAMI_PORTAL_CLOUD_TOKEN)')
    return config, cloud, tick, token


CLEANUP_EVERY = 3600.0


def _keep_tidy(relay, transfers, retention, stop):
    """Every `CLEANUP_EVERY` seconds, and now: forget long-settled messages and transfers unless
    `retention` is 0, and empty the write-ahead log, so cleared content is gone from the disk too."""
    while True:
        try:
            if retention:
                messages, files = relay.prune(retention), transfers.prune(retention)
                if messages or files:
                    print(f'清理：移除 {messages} 則已結束的訊息、{files} 筆已結束的檔案傳輸'
                          f'（保留 {retention / 86400:g} 天）', flush=True)
            transfers.clear_finished_details()
            emptied = relay.checkpoint()
            if not emptied:
                logging.getLogger(__name__).warning('write-ahead log busy; emptying it again in a minute')
        except Exception:
            emptied = True
            logging.getLogger(__name__).exception('cleanup failed')
        if stop.wait(CLEANUP_EVERY if emptied else 60):
            return


def _claim_spool(spool, db):
    """Each instance keeps a spool folder of its own (#104): two sharing one would delete each other's
    files when tidying, and mix research recordings with households' files."""
    spool.mkdir(parents=True, exist_ok=True)
    owner, mine = spool / '.owner', str(db.expanduser().resolve())
    if owner.exists() and owner.read_text(encoding='utf-8').strip() != mine:
        raise SettingsError(f'暫存資料夾 {spool} 已經屬於 {owner.read_text(encoding="utf-8").strip()}；'
                            '每個實例要用自己的暫存資料夾')
    owner.write_text(mine + '\n', encoding='utf-8')


def cmd_operator(args):
    from .operator_console import OperatorConsole

    if not Path(args.db).expanduser().exists():
        raise SettingsError(f'{args.db} does not exist: give the database the platform serves (serve --db)')
    client = _sealing_client(args, receiving=True) if args.name else None
    try:
        server = OperatorConsole(Path(args.db).expanduser(), port=args.port, client=client)
        print(f'營運端簽章公鑰：{server.operator_public.hex()}（要接受營運端確認的客戶端，用 keys trust-operator 設這組）',
              flush=True)
    except OSError as error:
        raise SettingsError(f'cannot listen on 127.0.0.1:{args.port}: {error}') from error
    print(f'營運主控台：{server.private_url}\n（只在這台電腦用瀏覽器開這整串網址；直接改 {args.db} 的登記資料）', flush=True)
    if client is None:
        print('沒有給 --name：HCA 權限頁不能用。要用，加 --url 平台網址 --name 營運台（憑證照一般客戶端的給法）',
              file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    return 0


def cmd_console(args):
    from .console_server import ConsoleServer, PlatformUrlError, platform_origin

    try:
        origin = platform_origin(args.platform)
    except PlatformUrlError as error:
        raise SettingsError(str(error)) from error
    try:
        server = ConsoleServer(args.platform, port=args.port)
    except OSError as error:
        raise SettingsError(f'cannot listen on 127.0.0.1:{args.port}: {error}') from error
    print(f'主控台：{server.url}（頁面來自這台電腦安裝的程式，只連 {origin}）', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    return 0


def cmd_serve(args):
    if args.role == 'base' and not args.base_config:
        raise SettingsError('--role base needs --base-config')
    if args.role == 'base':
        from .gateway import BASE_POLICY

        policy = DeliveryPolicy(args.ack_timeout if args.ack_timeout is not None else BASE_POLICY.ack_timeout,
                                args.max_attempts or BASE_POLICY.max_attempts, args.ttl)
    else:
        policy = DeliveryPolicy(args.ack_timeout if args.ack_timeout is not None else DeliveryPolicy.ack_timeout,
                                args.max_attempts or DeliveryPolicy.max_attempts, args.ttl)
    from .console_server import PlatformUrlError, platform_origin

    for at, origin in enumerate(args.console_origin):
        try:
            if platform_origin(origin) != origin.lower():
                raise PlatformUrlError(f'{origin!r} is not an origin: write scheme://host[:port], nothing after it')
        except PlatformUrlError as error:
            raise SettingsError(f'--console-origin: {error}') from error
        args.console_origin[at] = origin.lower()  # browsers send origins in lower case
    retention = args.retention_days * 86400
    if retention and retention < policy.ttl:
        raise SettingsError(f'--retention-days must be 0 (keep everything) or at least the time to live '
                            f'({policy.ttl / 86400:g} days)')
    registry = Registry(args.db, at_base=args.role == 'base')
    try:
        registry.claim_mode(args.research)
    except RegistryError as error:
        registry.close()
        raise SettingsError(f'{args.db}：{error}') from error
    spool = Path(args.spool or f'{args.db}.spool')
    _claim_spool(spool, Path(args.db))
    relay = Relay(args.db, policy=policy)
    if not registry.list():
        print(f'warning: no one is registered in {args.db}, so every request except /health and the console '
              f'will be refused. Register with: cloudyfami-portal admin add NAME --role client --db {args.db}',
              file=sys.stderr, flush=True)
    if registry.phase_one_open:
        print(f'{PHASE_ONE_TEXT[True]}（關掉：cloudyfami-portal admin phase-one off --db {args.db}）',
              file=sys.stderr, flush=True)
    transfers = Transfers(relay, spool, limit=args.spool_limit)
    access_log = (AccessLog(args.access_log, max_bytes=int(args.access_log_max_mb * 1024 * 1024))
                  if args.access_log else None)
    pusher = None
    if args.role != 'base' and not args.no_push:
        from .push import Pusher

        try:
            pusher = Pusher(args.db, relay, registry, subject=args.push_subject).start()
        except (OSError, ValueError) as error:
            raise SettingsError(f'cannot use the push key {args.db}.vapid-key: {error}') from error
    link = HttpLink(relay, args.host, args.port, registry=registry, transfers=transfers, access_log=access_log,
                    console_origins=args.console_origin, pusher=pusher)
    stop = threading.Event()
    worker = None
    tidy = threading.Thread(target=_keep_tidy, args=(relay, transfers, retention, stop), daemon=True)
    tidy.start()
    if args.role == 'base':
        from .gateway import Base, HttpUplink
        from .receipt import signing_key

        config, cloud, tick, cloud_token = _base_config(args.base_config)
        try:
            key = signing_key(f'{args.db}.base-key')
        except (OSError, ValueError) as error:
            raise SettingsError(f'cannot use the base signing key: {error}') from error
        base = Base(config, relay, transfers, uplink=HttpUplink(cloud, cloud_token) if cloud else None,
                    registry=registry, signing_key=key)

        def run_base():
            ticks = 0
            while not stop.wait(tick):
                ticks += 1
                try:
                    base.step(ticks)
                except Exception:
                    logging.getLogger(__name__).exception('base step failed')

        worker = threading.Thread(target=run_base, daemon=True)
        worker.start()
        print(f'Cloudyfami portal base {config.name!r} listening on {link.url} (db: {args.db}, '
              f'cloud: {cloud or "none"}, no LoRa radio configured)', flush=True)
        print(f'receipt signing key of {config.name!r} (list it under [base_keys] at every other base): '
              f'{base.public_key.hex()}', flush=True)
    else:
        print(f'Cloudyfami portal relay listening on {link.url} (db: {args.db})', flush=True)
    try:
        link.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        for thread in (worker, tidy):
            if thread and thread.is_alive():
                thread.join(timeout=5)
        if pusher:
            pusher.stop()
        relay.close()
        registry.close()
        if access_log:
            access_log.close()
    return 0


def _client_options(parser):
    parser.add_argument('--url', help='portal URL, e.g. http://127.0.0.1:8790')
    parser.add_argument('--name', help="this client's name on the portal")
    parser.add_argument('--config', help=f'TOML file with url, name and token (default: {DEFAULT_CONFIG})')
    parser.add_argument('--token-file', help='file holding this client\'s token '
                                             '(CLOUDYFAMI_PORTAL_TOKEN takes precedence)')
    parser.add_argument('--state-dir', help='where keys and acknowledged message ids are kept '
                        f'(default: CLOUDYFAMI_PORTAL_STATE_DIR or {DEFAULT_STATE_DIR})')
    parser.add_argument('--json', action='store_true', help='print one JSON object per line')


def build_parser():
    parser = argparse.ArgumentParser(prog='cloudyfami-portal')
    commands = parser.add_subparsers(dest='command', required=True)

    commands.add_parser('demo', help='run one full round trip between two clients on this machine')

    serving = commands.add_parser('serve', help='run the relay over HTTP')
    serving.add_argument('--db', required=True)
    serving.add_argument('--research', action='store_true',
                         help="run the research-mode instance: only research clients, fully open among themselves "
                              '(#104). It needs a database and spool of its own; the normal instance refuses '
                              'research clients and this one refuses everyone else')
    serving.add_argument('--console-origin', action='append', default=[], metavar='ORIGIN',
                         help='another origin (scheme://host[:port]) whose console page may call this platform '
                              'across sites; the console served on this computer (127.0.0.1, localhost) always may')
    serving.add_argument('--host', default='127.0.0.1')
    serving.add_argument('--port', type=int, default=8790)
    serving.add_argument('--role', choices=('cloud', 'base'), default='cloud',
                         help='cloud relays between bases; base also forwards for the clients homed there')
    serving.add_argument('--base-config', help='TOML with name, cloud, homes and max_hops (needed for --role base)')
    serving.add_argument('--ack-timeout', type=float, default=None,
                         help='seconds to wait for a receipt before handing a message out again '
                              '(default 60 for cloud, 120 for base)')
    serving.add_argument('--max-attempts', type=int, default=None,
                         help='hand-outs without a receipt before a message is marked failed '
                              '(default 5 for cloud, 50 for base)')
    serving.add_argument('--ttl', type=float, default=DeliveryPolicy.ttl,
                         help='seconds a message is kept before it is marked expired')
    serving.add_argument('--spool', help='folder for file chunks (default: next to --db)')
    serving.add_argument('--access-log', help='append one JSON line per request: time, caller address, '
                                              'method, path and status')
    serving.add_argument('--retention-days', type=float, default=365.0,
                         help="forget a settled message's metadata (who, to whom, when, size, state) and "
                              'finished file transfers this many days after they settled; content is gone at '
                              'once. 0 keeps the metadata (default: 365, at least the time to live)')
    serving.add_argument('--access-log-max-mb', type=float, default=10.0,
                         help='rotate the access log to <file>.1 past this size (default: 10)')
    serving.add_argument('--no-push', action='store_true',
                         help='send no reminders to phones (Web Push); /home then offers none')
    serving.add_argument('--push-subject', default='https://cloudyfami.com',
                         help='contact the push services are given with each reminder (an https URL or mailto:)')
    serving.add_argument('--spool-limit', type=int, default=DEFAULT_SPOOL_LIMIT,
                         help='bytes of spool shared by unfinished file transfers')

    console = commands.add_parser('console', help='serve the web console from this computer, so the platform '
                                                  'cannot change its code (#107)')
    console.add_argument('--platform', required=True, help='URL of the platform the console talks to')
    console.add_argument('--port', type=int, default=8791, help='port on 127.0.0.1 (default 8791)')

    operator = commands.add_parser('operator', help='the operator console on 127.0.0.1: register people, issue and '
                                                    'replace tokens, households (acts on the database, #113)')
    operator.add_argument('--db', required=True, help='the database the platform serves')
    operator.add_argument('--port', type=int, default=8792, help='port on 127.0.0.1 (default 8792)')
    _client_options(operator)

    asking = commands.add_parser('ask', help='ask a compute worker (MRC by default) and print its answer')
    _client_options(asking)
    asking.add_argument('prompt', nargs='?', help='the question; read from stdin when omitted')
    asking.add_argument('--to', default='mrc', help='the worker to ask (default: mrc)')
    asking.add_argument('--system', help='system prompt for the model')
    asking.add_argument('--data-class', choices=('general', 'care'), default='general',
                        help='care: only a model running in the household may answer')
    asking.add_argument('--prefer', choices=('auto', 'local', 'cloud'), default='auto')
    asking.add_argument('--max-cost', type=float, default=0.0,
                        help='most US dollars this question may cost (default 0: free models only)')
    asking.add_argument('--max-tokens', type=int, default=1024)
    asking.add_argument('--override', action='append', metavar='FIELD=VALUE',
                        help='a routing override for MRC (#130), repeatable: risk=high, route=path2, setting=mid, '
                             'escalation=off, max_usd=0.05')
    asking.add_argument('--wait', type=float, default=120.0, help='seconds to wait for the answer')

    send = commands.add_parser('send', help='send a text message (reads stdin when TEXT is omitted)')
    _client_options(send)
    send.add_argument('recipient')
    send.add_argument('text', nargs='?')
    send.add_argument('--signal', action='store_true', help='send as a short signal instead of text')
    send.add_argument('--category', choices=[item.name.lower() for item in Category],
                      help='the data category, sealed inside with the message')
    send.add_argument('--source', choices=[item.name.lower() for item in Source],
                      help='where what it says came from: sensed, stated by a person, or inferred by HCA')
    send.add_argument('--source-version', metavar='VERSION', help='the version of what produced it')
    send.add_argument('--reply-to', metavar='MESSAGE_ID',
                      help='answer this message at most once; sending the same reply again keeps one copy '
                           '(use $CLOUDYFAMI_MESSAGE_ID inside listen --exec)')
    send.add_argument('--wait-ack', type=float, default=10.0,
                      help='seconds to wait for the receipt; 0 returns as soon as it is queued')

    send_file = commands.add_parser('send-file', help='send a file in chunks')
    _client_options(send_file)
    send_file.add_argument('recipient')
    send_file.add_argument('path')
    send_file.add_argument('--chunk-size', type=int, default=1024 * 1024)
    send_file.add_argument('--wait-ack', type=float, default=0.0,
                           help='seconds to wait for the receipt; 0 returns once the upload finishes')

    listen = commands.add_parser('listen', help='print incoming messages, or hand them to --exec')
    _client_options(listen)
    listen.add_argument('--exec', help='shell command run per message; the body is on stdin and '
                                       'CLOUDYFAMI_MESSAGE_ID/SENDER/KIND/FILE are set. Exit 0 acknowledges')
    listen.add_argument('--save-dir', default='.', help='where received files are written')
    listen.add_argument('--count', type=int, default=0, help='stop after this many messages')
    listen.add_argument('--timeout', type=float, default=0.0, help='stop after this many seconds')
    listen.add_argument('--wait', type=float, default=20.0, help='long-poll seconds per request')

    status = commands.add_parser('status', help="show one message's delivery history")
    _client_options(status)
    status.add_argument('message_id')

    log = commands.add_parser('log', help='show the transmission log and file transfers')
    _client_options(log)

    clients = commands.add_parser('clients', help='list clients the portal has heard from')
    _client_options(clients)

    contacts = commands.add_parser('contacts', help='whom this client may message; consent to a peer or '
                                                    'withdraw it (across households both sides must consent)')
    contact_actions = contacts.add_subparsers(dest='action', required=True)
    _client_options(contact_actions.add_parser('list', help='whom this client may message, and who is waiting'))
    for action, text in (('add', 'consent to messaging this peer'), ('remove', 'withdraw that consent')):
        contact = contact_actions.add_parser(action, help=text)
        _client_options(contact)
        contact.add_argument('peer')

    mcp = commands.add_parser('mcp', help='run an MCP server on stdio for an AI agent')
    _client_options(mcp)
    mcp.add_argument('--save-dir', default='~/Downloads/cloudyfami-portal',
                     help='where received files are written, unless the policy names a quarantine folder')
    mcp.add_argument('--policy', help='the policy file a person writes: whom the agent may send to, its outbox, '
                                      'its quarantine, size limit and tools switched off (default: '
                                      'mcp-<name>.toml in the state folder; without one the agent sends nothing)')

    devices = commands.add_parser('devices', help="this person's devices: list them, or remove one (ADR 0045)")
    _client_options(devices)
    devices.add_argument('action', choices=('list', 'remove'))
    devices.add_argument('device', nargs='?', help='the device id to remove (from devices list)')
    pair = commands.add_parser('pair', help='sign this device in by pairing with one of your other devices')
    pair.add_argument('--url', help='the platform URL')
    pair.add_argument('--name', required=True, help='your name on the platform, the person this device joins')
    pair.add_argument('--label', required=True, help='what to call this device, e.g. Scout')
    pair.add_argument('--state-dir', help=f'where keys and tokens are kept (default: {DEFAULT_STATE_DIR})')
    approve = commands.add_parser('approve', help="approve a new device's pairing code and hand it your keys")
    _client_options(approve)
    approve.add_argument('code', help='the 6-digit code the new device shows')
    endorse = commands.add_parser('endorse', help="vouch for a family member's new key after comparing its "
                                                  'fingerprint in person (ADR 0045)')
    _client_options(endorse)
    endorse.add_argument('name_to_endorse', metavar='NAME', help='the family member whose new key this is')
    endorse.add_argument('--fingerprint', required=True, help='the fingerprint their new device shows (keys show)')
    redeem = commands.add_parser('redeem', help='sign this device in with an invite code from Cloudyfami')
    redeem.add_argument('code')
    redeem.add_argument('--url', help='the platform URL')
    redeem.add_argument('--label', required=True, help='what to call this device')
    redeem.add_argument('--state-dir', help=f'where tokens are kept (default: {DEFAULT_STATE_DIR})')

    keys = commands.add_parser('keys', help="this client's key: make, show or replace it, and trust a peer's")
    key_actions = keys.add_subparsers(dest='action', required=True)
    for action, text in (('init', 'make this client\'s key if it has none, and publish it'),
                         ('show', 'print this client\'s fingerprint, for comparing in person or by phone'),
                         ('rotate', 'make a new key and publish it; the old one still opens earlier messages'),
                         ('peers', 'list the peers whose keys this client has pinned')):
        _client_options(key_actions.add_parser(action, help=text))
    operator_key = key_actions.add_parser('trust-operator', help='take new keys Cloudyfami\'s operator vouched '
                                                                 'for, with the key the operator console printed')
    _client_options(operator_key)
    operator_key.add_argument('key', help='the operator signing key, 64 hex characters')
    trust = key_actions.add_parser('trust', help="accept a peer's new key if it has the fingerprint the peer gave")
    _client_options(trust)
    trust.add_argument('peer')
    trust.add_argument('fingerprint', help='the fingerprint the peer read out from `keys show`; spaces are optional. '
                                           'The second one it shows covers both keys and also lets the peer vouch '
                                           "for family members' new keys")

    home = commands.add_parser('home', help="the household permission gate: members, sharing grants, audit "
                                            "(acts directly on the gate's database, in the home)")
    home_actions = home.add_subparsers(dest='action', required=True)
    on_gate = argparse.ArgumentParser(add_help=False)
    on_gate.add_argument('--db', required=True, help="the gate's database, as given to HCA")
    member = home_actions.add_parser('member', parents=[on_gate], help='record a household member')
    member.add_argument('name')
    member.add_argument('--cannot-consent', action='store_true',
                        help='this member cannot consent for themselves; no grant may cover them')
    home_actions.add_parser('members', parents=[on_gate], help='list recorded members')
    grant = home_actions.add_parser('grant', parents=[on_gate],
                                    help='record a sharing grant the members named by --consent agree to now')
    grant.add_argument('recipient')
    grant.add_argument('--category', required=True,
                       choices=[item.name.lower() for item in Category])
    grant.add_argument('--purpose', required=True)
    grant.add_argument('--days', type=float, required=True, help='the grant expires after this many days')
    grant.add_argument('--consent', action='append', required=True, metavar='MEMBER',
                       help='a member who consents now; repeat for each')
    grant.add_argument('--subject', action='append', metavar='MEMBER',
                       help='a member the shared data may concern (default: those who consent); '
                            'data that cannot be attributed concerns every member')
    home_actions.add_parser('grants', parents=[on_gate], help='list sharing grants')
    revoke = home_actions.add_parser('revoke', parents=[on_gate], help='revoke a sharing grant now')
    revoke.add_argument('grant_id', type=int)
    home_actions.add_parser('audit', parents=[on_gate], help='every decision the gate made')
    questions = home_actions.add_parser('questions', parents=[on_gate],
                                        help='questions HCA left for the owner, not yet handled')
    questions.add_argument('--all', action='store_true', help='also those already handled')
    answered = home_actions.add_parser('answered', parents=[on_gate],
                                       help='mark a question handled, so the same request may be asked again')
    answered.add_argument('question_id', type=int)

    admin = commands.add_parser('admin', help='register who may use the portal; acts directly on its database')
    actions = admin.add_subparsers(dest='action', required=True)
    on_db = argparse.ArgumentParser(add_help=False)
    on_db.add_argument('--db', required=True, help='the portal database, as given to serve --db')
    add = actions.add_parser('add', parents=[on_db], help='register a principal and print its token once')
    add.add_argument('name')
    add.add_argument('--role', required=True, choices=[role.value for role in Role])
    add.add_argument('--home', help='the base a client lives at; that base acts for it, so it gets no token')
    add.add_argument('--customer', help='the household a client belongs to; clients of one household may '
                                        'always message each other')
    add.add_argument('--external', action='store_true',
                     help='an agent Cloudyfami does not run; it may not message other households yet')
    add.add_argument('--service', action='store_true',
                     help='a Cloudyfami platform service, such as mrc; every client may message it')
    add.add_argument('--hca', action='store_true',
                     help="a household's HCA: it may not send files, and what it sends must carry a full label")
    add.add_argument('--research', action='store_true',
                     help="one of the researcher's own clients: fully open among research clients and cut off "
                          'from everyone else; it belongs in the database of a serve --research instance')
    change = actions.add_parser('set', parents=[on_db], help="change a client's household or flags")
    change.add_argument('name')
    change.add_argument('--customer', help='the household the client belongs to')
    change.add_argument('--external', action=argparse.BooleanOptionalAction, default=None,
                        help='an agent Cloudyfami does not run')
    change.add_argument('--service', action=argparse.BooleanOptionalAction, default=None,
                        help='a Cloudyfami platform service')
    change.add_argument('--hca', action=argparse.BooleanOptionalAction, default=None, help="a household's HCA")
    quota = actions.add_parser('quota', parents=[on_db],
                               help="show or change one client's limits: messages a minute, size of one message, "
                                    'file spool it may hold (#105)')
    quota.add_argument('name')
    quota.add_argument('--per-minute', type=int, help='messages it may send a minute (default 60)')
    quota.add_argument('--max-message-kb', type=int, help='largest single message, in KiB (default 1024)')
    quota.add_argument('--spool-mb', type=int, help='file spool it may hold at once, in MiB (default 512)')
    quota.add_argument('--reset', action='store_true', help='go back to the defaults first')
    for action, text in (('rotate', 'issue a new token; the old one stops working'),
                         ('disable', 'refuse every request from this principal'), ('enable', 'undo disable')):
        actions.add_parser(action, parents=[on_db], help=text).add_argument('name')
    actions.add_parser('list', parents=[on_db], help='list principals with household and flags (never tokens)')
    actions.add_parser('consents', parents=[on_db], help='list who consented to message whom across households')
    phase_one = actions.add_parser('phase-one', parents=[on_db],
                                   help='phase one open (#129, ADR 0043): every registered client may message '
                                        'every other, files and unlabelled HCA messages included; tokens and '
                                        'encryption still hold. Takes effect without a restart')
    phase_one.add_argument('state', choices=('on', 'off', 'show'))
    return parser


COMMANDS = {'demo': cmd_demo, 'serve': cmd_serve, 'console': cmd_console, 'send': cmd_send, 'send-file': cmd_send_file,
            'listen': cmd_listen, 'status': cmd_status, 'log': cmd_log, 'clients': cmd_clients, 'mcp': cmd_mcp,
            'ask': cmd_ask, 'admin': cmd_admin, 'operator': cmd_operator, 'home': cmd_home, 'keys': cmd_keys, 'contacts': cmd_contacts,
            'devices': cmd_devices, 'pair': cmd_pair, 'endorse': cmd_endorse, 'approve': cmd_approve, 'redeem': cmd_redeem}


def main(argv=None):
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format='%(asctime)s cloudyfami-portal: %(message)s')
    try:
        return COMMANDS[args.command](args)
    except (PortalError, KeyStoreError, SealError, TransferError) as error:
        print(f'cloudyfami-portal: {error}', file=sys.stderr)
        return 2
