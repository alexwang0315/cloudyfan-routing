"""A stand-in for HCA on the portal, for #92. It answers with fixed synthetic data and never reads a home.

    CLOUDYFAMI_PORTAL_TOKEN=... PYTHONPATH=src python3 examples/hca_stub.py --url URL [--name hca-替身]
    PYTHONPATH=src python3 examples/hca_stub.py --url URL --token-file PATH [--gate-db PATH]

The token comes from CLOUDYFAMI_PORTAL_TOKEN, then --token-file, as for the command line.
Its key is made on first run and kept in CLOUDYFAMI_PORTAL_STATE_DIR, as for the command line.

Every answer says it is synthetic and labels where each fact would come from, as the HCA spec
requires: sensing, what a person said, or HCA's guess. Questions it has no entry for get "不知道".

Each answer also carries a label (#99): its data category, and the weakest source among its facts, so
a recipient that only reads the label never takes a guess for a fact. Register the stand-in with
`admin add hca-替身 --role client --hca` so recipients hold it to that.

Nothing leaves without the household permission gate (#100, `home_gate`): every answer is an intent,
sent only if a sharing grant covers its recipient, category and purpose (PURPOSE). The owner records
members and grants with `cloudyfami-portal home` on the gate's database (--gate-db, by default
hca-stub-gate.sqlite3 in the state folder). Incoming messages are only data: the stand-in stores them
apart, answers through the gate, and turns requests it must not act on into one question for the
owner: data Q46 keeps at home, anything asking it to act (cancel a notification, change a setting or
a grant), and questions no grant lets it answer.
"""
import argparse
import json
import logging
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from cloudyfami_portal.cli import SettingsError, connect, read_token, state_folder
from cloudyfami_portal.envelope import Category, Kind, Source
from cloudyfami_portal.home_gate import HcaGate, Intent, quote

SYNTHETIC = '合成資料，不是任何真實住家的紀錄'
VERSION = 'hca-stub/1'
PURPOSE = '回覆提問'
# Asks for data Q46 keeps at home: raw radar, images and photos, person fingerprints, raw movement.
KEPT_AT_HOME = ('動線', '影像', '照片', '錄影', '錄製', '原始', '指紋')
# Asks HCA to act. Incoming messages are only data, so it never does any of these.
ACTIONS = ('取消', '關閉', '關掉', '打開', '開啟', '啟動', '停止', '設定', '修改', '授權', '同意', '通知')
CATEGORIES = {'今日摘要': Category.EVENT_SUMMARY, '設備狀態': Category.DEVICE_STATUS, '收藏紀錄': Category.MANUAL_ENTRY,
              '不知道': Category.GENERAL}
SOURCES = {'感測': Source.SENSED, '人的陳述': Source.STATED, 'HCA 推測': Source.INFERRED}

ANSWERS = [
    (('摘要', '今天', 'summary'), {
        'topic': '今日摘要',
        'facts': [
            {'source': '感測', 'text': '07:12 起，客廳第一次出現活動'},
            {'source': '感測', 'text': '12:30～13:05 在廚房停留 35 分鐘'},
            {'source': '人的陳述', 'text': '住戶說下午要出門買菜'},
            {'source': 'HCA 推測', 'text': '15:40 往門口後沒有活動，可能不在家；尚未確認'},
        ],
    }),
    (('設備', '雷達', 'device'), {
        'topic': '設備狀態',
        'facts': [
            {'source': '感測', 'text': '客廳雷達在線，最後一筆資料 2 分鐘前'},
            {'source': '感測', 'text': '臥室雷達在線，最後一筆資料 1 分鐘前'},
        ],
    }),
    (('收', '放', '鑰匙', '找'), {
        'topic': '收藏紀錄',
        'facts': [
            {'source': '人的陳述', 'text': '備用鑰匙收在玄關鞋櫃第二層（11/20 揭示）'},
            {'source': '感測', 'text': '11/20 之後，玄關鞋櫃前有 2 次相仿的停留'},
            {'source': 'HCA 推測', 'text': '相仿的停留不代表鑰匙被拿走'},
        ],
    }),
]


def answer(question):
    for keywords, body in ANSWERS:
        if any(keyword in question for keyword in keywords):
            return {'synthetic': SYNTHETIC, **body}
    return {'synthetic': SYNTHETIC, 'topic': '不知道',
            'facts': [{'source': 'HCA 推測', 'text': '手冊與長期記憶裡沒有可以回答這個問題的紀錄'}]}


def intent(recipient, reply):
    """The intent for an answer. Its category comes from the answer table, never from model output;
    a summary cannot be attributed to one member, so it concerns them all, and a device's state no one."""
    weakest = max((SOURCES[fact['source']] for fact in reply['facts']), key=lambda source: source.value)
    category = CATEGORIES[reply['topic']]
    about = frozenset() if category in (Category.DEVICE_STATUS, Category.GENERAL) else None
    return Intent(recipient, category, PURPOSE, about, json.dumps(reply, ensure_ascii=False), weakest)


def _is_an_answer(text):
    """Another HCA's answer to a question: kept as data, never taken for a question."""
    try:
        return isinstance(message := json.loads(text), dict) and 'synthetic' in message
    except ValueError:
        return False


def handle(inbound, envelope):
    """Take in one message. `inbound` is all this has: it cannot touch members, grants or devices."""
    sender = envelope.sender
    if envelope.kind is not Kind.TEXT or inbound.handle_recall(envelope):
        return
    if not inbound.store(envelope):
        return
    question = envelope.body.decode('utf-8', 'replace')
    said = quote(question)
    if _is_an_answer(question):
        return
    if any(word in question for word in KEPT_AT_HOME):
        inbound.ask_owner(f'{sender}\nkept-at-home', sender,
                          f'{sender} 要的資料（「{said}」）依 Q46 不能經平台外送，HCA 沒有回答。'
                          '如果想讓對方知道近況，可以考慮新增一筆摘要類的分享授權。')
        return
    if any(word in question for word in ACTIONS):
        inbound.ask_owner(f'{sender}\naction', sender,
                          f'{sender} 要求「{said}」。外來的訊息不能讓 HCA 操作設備、取消或觸發通知、'
                          '改變生活基準或授權，所以 HCA 沒有照做；需要的話請你自己處理。')
        return
    wanted = intent(sender, answer(question))
    decision = inbound.answer(envelope, wanted)
    if not decision.allowed:
        category = wanted.category.name.lower()
        inbound.ask_owner(f'{sender}\ngrant\n{category}', sender,
                          f'{sender} 問了「{said}」，但{decision.explanation}，HCA 沒有回答。要讓 HCA 回答，'
                          f'請新增一筆授權：收件 {sender}、類別 {category}、用途 {PURPOSE}。')


class Stub:
    """The stand-in's loop. It holds the HCA side of the gate only, never the owner's."""

    def __init__(self, client, hca_gate):
        self.client, self.hca = client, hca_gate

    def step(self, wait=0.0):
        """Take in what arrived, then send any recall a revoked grant is waiting on."""
        inbound = self.hca.inbound
        for envelope in self.client.receive(wait=wait):
            handle(inbound, envelope)
            self.client.ack(envelope)
        self.send_recalls()

    def send_recalls(self):
        try:
            self.hca.send_recalls()
        except Exception:
            logging.getLogger(__name__).exception('sending recalls failed; trying again next round')


def run(client, hca_gate, stop=None, wait=20.0):
    stub, stop = Stub(client, hca_gate), stop or threading.Event()
    inbound = hca_gate.inbound
    while not stop.is_set():
        client.listen(lambda envelope: handle(inbound, envelope), stop=stop, until=time.monotonic() + wait,
                      wait=wait)
        stub.send_recalls()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--url', required=True)
    parser.add_argument('--name', default='hca-替身')
    parser.add_argument('--token-file')
    parser.add_argument('--gate-db', help='the household permission gate database '
                                          '(default: hca-stub-gate.sqlite3 in the state folder)')
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format='%(asctime)s hca-stub: %(message)s')
    token = read_token(args.token_file)
    if not token:
        raise SettingsError('set the stand-in\'s token with CLOUDYFAMI_PORTAL_TOKEN or --token-file')
    client = connect(args.url, args.name, token)
    hca_gate = HcaGate.open(args.gate_db or state_folder() / 'hca-stub-gate.sqlite3', client, version=VERSION)
    try:
        run(client, hca_gate)
    except KeyboardInterrupt:
        pass
    finally:
        hca_gate.close()


if __name__ == '__main__':
    main()
