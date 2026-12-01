"""A compute worker on the portal that answers with a local model behind an Ollama-style API.

    PYTHONPATH=src python3 examples/ollama_worker.py --url URL --model qwen2.5:3b \
        [--name scout-compute] [--token-file PATH] [--ollama http://127.0.0.1:11434] [--vendor scout]

The token comes from CLOUDYFAMI_PORTAL_TOKEN, then --token-file, as for the command line.
Its key is made on first run and kept in CLOUDYFAMI_PORTAL_STATE_DIR, as for the command line.

It answers every compute request, including care data, because the model runs in the household.
It costs nothing, so the cost ceiling does not matter here. If the model cannot be reached, the
asker gets an "error" reply saying so instead of waiting. See docs/compute.md.
"""
import argparse
import json
import logging
import re
import sys
from pathlib import Path
from urllib import error, request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from cloudyfami_portal.cli import SettingsError, connect, read_token
from cloudyfami_portal.compute import ComputeReply, serve

THINKING = re.compile(r'<think>.*?</think>', re.DOTALL)


def ask_ollama(base_url, model, compute_request, *, timeout=300.0):
    messages = ([{'role': 'system', 'content': compute_request.system}] if compute_request.system else []) + [
        {'role': 'user', 'content': compute_request.prompt}]
    payload = {'model': model, 'messages': messages, 'stream': False,
               'options': {'num_predict': compute_request.max_output_tokens}}
    req = request.Request(base_url.rstrip('/') + '/api/chat', data=json.dumps(payload).encode('utf-8'),
                          headers={'Content-Type': 'application/json'}, method='POST')
    with request.urlopen(req, timeout=timeout) as response:
        data = json.loads(response.read())
    return THINKING.sub('', data['message']['content']).strip()


def handler(base_url, model, vendor):
    def handle(compute_request, envelope):
        try:
            text = ask_ollama(base_url, model, compute_request)
        except (error.URLError, OSError, ValueError, KeyError) as problem:
            return ComputeReply(envelope.id, 'error', model=f'{vendor}:{model}',
                                reason=f'本機模型沒有回應：{problem}')
        return ComputeReply(envelope.id, 'ok', text=text, model=f'{vendor}:{model}', cost_usd=0.0)

    return handle


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--url', required=True, help='portal URL')
    parser.add_argument('--name', default='scout-compute', help='this worker\'s name on the portal')
    parser.add_argument('--ollama', default='http://127.0.0.1:11434', help='Ollama-style API base URL')
    parser.add_argument('--model', required=True)
    parser.add_argument('--vendor', default='scout', help='vendor part of the "vendor:model" name in replies')
    parser.add_argument('--token-file')
    args = parser.parse_args()
    token = read_token(args.token_file)
    if not token:
        raise SettingsError('set the worker\'s token with CLOUDYFAMI_PORTAL_TOKEN or --token-file')
    logging.basicConfig(level=logging.INFO, format='%(asctime)s ollama-worker: %(message)s')
    try:
        serve(connect(args.url, args.name, token), handler(args.ollama, args.model, args.vendor))
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
