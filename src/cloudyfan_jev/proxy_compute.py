"""代測算力端（ADR 0042、#130）：機房強主機到位前，在平台上代替它的本機算力端。

白話：它在平台上是另一個客戶端（例如 ``proxy-compute``），登記進 MRC 設定的 ``local``，所以 MRC 把照護題
（``care``）照正式路徑派給它；它再把題目交給 OpenRouter 的開源模型作答。等強主機到位，只換它背後的模型，
MRC 與提問端都不用改。

它就是一個只有一格模型的 ``ComputeService``，差別只在收到的題目一律當成自己的雲端題：MRC 轉來的題目都是
``prefer=local``、``max_cost_usd=0``（本機算力端對住戶不收費），代測算力端改用自己的付費總額度
（``--spend-cap``）；每題上限（``--per-request-max``）預設不設，要擋時才給（使用者 2026-12-04：以答出題目為主，
金額上限是不常啟動的限制）。收據與帳本在自己的 ``--root``。
花費照實寫在回覆，MRC 那邊記 0 並在派工紀錄註明（費用由代測算力端自己記帳）。

研究模式專用（ADR 0042 決定四）：題目會送到 OpenRouter。啟動要明示 ``--confirm-paid``。
"""
import argparse
from dataclasses import dataclass, replace
from decimal import Decimal
import logging
from pathlib import Path

from .portal_compute import (DEFAULT_ADMINS, ComputeService, build_service, connect_portal, load_config,
                             load_quality_rules, log, portal, serve)
from .vendors import ANTHROPIC, OPENROUTER

DEFAULT_PER_REQUEST_MAX_USD = None  # 不設每題上限，只受付費總額度限制


@dataclass
class ProxyService(ComputeService):
    """把每一題改寫成自己的雲端題再照 ``ComputeService`` 的規則作答（路徑一、只有設定檔裡的那一格）。"""
    per_request_max_usd: Decimal | None = DEFAULT_PER_REQUEST_MAX_USD

    def _own(self, request):
        cap = self.spend_cap_usd if self.per_request_max_usd is None else self.per_request_max_usd
        return replace(request, data_class='general', prefer='cloud', max_cost_usd=float(cap), overrides=None)

    def handle(self, request, envelope):
        return super().handle(self._own(request), envelope)

    def handle_chat(self, chat, envelope):
        return super().handle_chat(self._own(chat), envelope)


def build_proxy(portal_client, cloud, root, *, spend_cap_usd, per_request_max_usd=DEFAULT_PER_REQUEST_MAX_USD,
                **keys):
    """組出代測算力端：``cloud`` 只用來自設定檔的雲端模型，不接本機模型（它自己就是本機算力端）。"""
    service = build_service(portal_client, (), cloud, root, spend_cap_usd=spend_cap_usd, **keys)
    proxy = ProxyService(**{name: getattr(service, name) for name in ComputeService.__dataclass_fields__},
                         per_request_max_usd=None if per_request_max_usd is None else Decimal(str(per_request_max_usd)))
    if proxy.client is not None:
        proxy.client.bounded_unknown = lambda intent: proxy.intent_ceiling(intent) is not None
    return proxy


def main(argv=None):
    parser = argparse.ArgumentParser(description='代測算力端：登記成 MRC 的本機算力端，背後用 OpenRouter 開源模型')
    parser.add_argument('--portal', required=True, help='平台網址')
    parser.add_argument('--name', default='proxy-compute', help='在平台上的名稱（MRC 設定的 local.worker）')
    parser.add_argument('--config', required=True, help='模型設定檔（與 MRC 同格式，只用 cloud 的開源先答那一格）')
    parser.add_argument('--root', required=True, help='自己的收據與帳本資料夾（不要和 MRC 共用）')
    parser.add_argument('--spend-cap', required=True, help='付費總額度（美元）的初始值；之後以存檔的設定為準')
    parser.add_argument('--per-request-max', help='每題最壞花費上限（美元）；不給就不設，只受付費總額度限制')
    parser.add_argument('--confirm-paid', action='store_true', help='必加：使用者已當次同意付費與上限')
    parser.add_argument('--admin', action='append', help=f'能改設定的平台客戶端，預設 {"、".join(DEFAULT_ADMINS)}')
    for vendor in (OPENROUTER, ANTHROPIC):
        parser.add_argument(f'--{vendor}-key-file')
        parser.add_argument(f'--{vendor}-env-file')
        parser.add_argument(f'--{vendor}-env-name', default=vendor.upper() + '_API_KEY')
    parser.add_argument('--token-file', help='平台發給它的憑證檔；也可用環境變數 CLOUDYFAMI_PORTAL_TOKEN')
    args = parser.parse_args(argv)
    if not args.confirm_paid:
        parser.error('代測算力端會付費呼叫 OpenRouter，需要 --confirm-paid（使用者當次同意並給上限）')
    from .pilot import key_from_args
    portal()
    from cloudyfami_portal.cli import read_token
    token = read_token(args.token_file)
    if not token:
        parser.error('需要平台憑證：CLOUDYFAMI_PORTAL_TOKEN 或 --token-file')
    root = Path(args.root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    config = load_config(args.config)
    cloud = tuple(m for m in config.cloud if m.role == 'open_first')
    if not cloud:
        parser.error('設定檔的 cloud 要有開源先答（open_first）那一格')
    client = connect_portal(args.portal, args.name, token, root)
    proxy = build_proxy(client, cloud, root, spend_cap_usd=Decimal(args.spend_cap),
                        per_request_max_usd=None if args.per_request_max is None else Decimal(args.per_request_max),
                        openrouter_key=key_from_args(args, OPENROUTER), anthropic_key=key_from_args(args, ANTHROPIC),
                        quality_rules=load_quality_rules(args.config))
    logging.basicConfig(level=logging.INFO, format='%(asctime)s proxy-compute: %(message)s')
    logging.getLogger('httpx').setLevel(logging.WARNING)  # 改由 _log_call 照實際廠商記錄
    proxy.admins = tuple(args.admin or DEFAULT_ADMINS)
    proxy.settings_path = root / 'settings.json'
    proxy.load()
    proxy.quality.path = root / 'quality.json'
    proxy.quality.load()
    log.info('serving as %s: %s, per request %s, spend cap US$%s', args.name, cloud[0].address,
             '不設上限' if proxy.per_request_max_usd is None else f'US${proxy.per_request_max_usd}', proxy.spend_cap_usd)
    try:
        serve(client, proxy)
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
