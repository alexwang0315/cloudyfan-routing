"""A stand-in for HCA on the portal, for #92. It answers with fixed synthetic data and never reads a home.

    CLOUDYFAMI_PORTAL_TOKEN=... PYTHONPATH=src python3 examples/hca_stub.py --url URL [--name hca-替身]
    PYTHONPATH=src python3 examples/hca_stub.py --url URL --token-file PATH

The token comes from CLOUDYFAMI_PORTAL_TOKEN, then --token-file, as for the command line.
Its key is made on first run and kept in CLOUDYFAMI_PORTAL_STATE_DIR, as for the command line.

Every answer says it is synthetic and labels where each fact would come from, as the HCA spec
requires: sensing, what a person said, or HCA's guess. Questions it has no entry for get "不知道".

Each answer also carries a label (#99): its data category, and the weakest source among its facts, so
a recipient that only reads the label never takes a guess for a fact. Register the stand-in with
`admin add hca-替身 --role client --hca` so recipients hold it to that.
"""
import argparse
import json
import logging
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from cloudyfami_portal.cli import SettingsError, connect, read_token
from cloudyfami_portal.envelope import Category, Label, Provenance, Source

SYNTHETIC = '合成資料，不是任何真實住家的紀錄'
VERSION = 'hca-stub/1'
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


def label(reply):
    weakest = max((SOURCES[fact['source']] for fact in reply['facts']), key=lambda source: source.value)
    return Label(CATEGORIES[reply['topic']], Provenance(weakest, int(time.time()), VERSION))


def run(client, stop=None, wait=20.0):
    def handle(envelope):
        if envelope.kind.name != 'TEXT':
            return
        reply = answer(envelope.body.decode('utf-8', 'replace'))
        client.reply(envelope, envelope.sender, json.dumps(reply, ensure_ascii=False), label=label(reply))

    client.listen(handle, stop=stop or threading.Event(), wait=wait)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--url', required=True)
    parser.add_argument('--name', default='hca-替身')
    parser.add_argument('--token-file')
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format='%(asctime)s hca-stub: %(message)s')
    token = read_token(args.token_file)
    if not token:
        raise SettingsError('set the stand-in\'s token with CLOUDYFAMI_PORTAL_TOKEN or --token-file')
    try:
        run(connect(args.url, args.name, token))
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
