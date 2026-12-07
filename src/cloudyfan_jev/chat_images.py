"""對話通道的圖片（ADR 0050 決定 1，附照片第二段）。

對接格式（平台對話串 12-08 定，HCA 那一側照同一份）：``messages[i].content`` 可以是字串（照舊），或一串內容：
``{"type": "text", "text": "…"}`` 與 ``{"type": "image", "media_type": "image/jpeg|image/png|image/webp",
"data": "<base64>"}``。圖片只能出現在 ``user`` 訊息；一次最多 ``MAX_IMAGES`` 張；每張解碼後不超過
``MAX_IMAGE_BYTES``。不合格回固定的錯誤代碼，不呼叫模型、記 0 元。

估價依據（Anthropic 官方 Vision 文件，2026-12-08 查）：影像以 28×28 像素一格計 token；Claude 4.7 以後的模型
（MRC 用的 Haiku 5.5、Sonnet 5.5、Fable 5.2 都是）屬高解析度一級，長邊最多 2,576 像素、每張最多 4,784 個
視覺 token，超過就先縮圖。所以送出前每張一律以 ``IMAGE_TOKEN_CEILING`` 計入輸入上限，不必解碼量尺寸；
base64 本身不計入位元組。

隱私：圖片內容（base64）不寫進日誌、帳本或稽核紀錄。帳本的意向檔存的是 ``redact`` 之後的訊息：每張圖只留
媒體類型、位元組數與 SHA-256。
"""
import base64
import binascii
import hashlib
import json

MAX_IMAGES = 4
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MEDIA_TYPES = ('image/jpeg', 'image/png', 'image/webp')
IMAGE_TOKEN_CEILING = 4784  # 高解析度一級每張的視覺 token 上限（官方 Vision 文件）

IMAGE_UNSUPPORTED = 'image_unsupported'
IMAGE_TOO_LARGE = 'image_too_large'
IMAGE_TOO_MANY = 'image_too_many'


class ImageError(ValueError):
    """不合格的圖片內容。``code`` 是對接格式定的錯誤代碼，訊息是白話原因（不含圖片內容）。"""

    def __init__(self, code, reason):
        super().__init__(reason)
        self.code = code


def _signature_ok(media_type, raw):
    if media_type == 'image/jpeg':
        return raw[:3] == b'\xff\xd8\xff'
    if media_type == 'image/png':
        return raw[:8] == b'\x89PNG\r\n\x1a\n'
    return raw[:4] == b'RIFF' and raw[8:12] == b'WEBP'


def _is_image(block):
    return isinstance(block, dict) and block.get('type') == 'image'


def _decoded(block, index):
    media_type, data = block.get('media_type'), block.get('data')
    if media_type not in MEDIA_TYPES or not isinstance(data, str) or set(block) - {'type', 'media_type', 'data'}:
        raise ImageError(IMAGE_UNSUPPORTED, f'第 {index} 張圖片格式不支援（只收 {"、".join(MEDIA_TYPES)}）')
    if len(data) > (MAX_IMAGE_BYTES * 4) // 3 + 4:
        raise ImageError(IMAGE_TOO_LARGE, f'第 {index} 張圖片超過 {MAX_IMAGE_BYTES // (1024 * 1024)} MiB')
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise ImageError(IMAGE_UNSUPPORTED, f'第 {index} 張圖片的 base64 無法解碼') from None
    if len(raw) > MAX_IMAGE_BYTES:
        raise ImageError(IMAGE_TOO_LARGE, f'第 {index} 張圖片超過 {MAX_IMAGE_BYTES // (1024 * 1024)} MiB')
    if not raw or not _signature_ok(media_type, raw):
        raise ImageError(IMAGE_UNSUPPORTED, f'第 {index} 張圖片的內容不是 {media_type}')
    return raw


def check(messages):
    """檢查對話訊息裡的圖片；合格回傳（張數, 解碼後總位元組數），不合格丟 ``ImageError``。
    內容是字串的訊息照舊；內容是一串的，只能有 text 與 image 兩種。"""
    count = total = 0
    for message in messages:
        content = message.get('content') if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if _is_image(block):
                count += 1
                if message.get('role') != 'user':
                    raise ImageError(IMAGE_UNSUPPORTED, '圖片只能放在 user 訊息')
                if count > MAX_IMAGES:
                    raise ImageError(IMAGE_TOO_MANY, f'一次最多 {MAX_IMAGES} 張圖片')
                total += len(_decoded(block, count))
            elif not (isinstance(block, dict) and block.get('type') == 'text' and isinstance(block.get('text'), str)
                      and set(block) == {'type', 'text'}):
                raise ImageError(IMAGE_UNSUPPORTED, '內容只能是 text 或 image')
    return count, total


def has_images(messages):
    return any(isinstance(m, dict) and isinstance(m.get('content'), list) and any(map(_is_image, m['content']))
               for m in messages)


def redact(messages):
    """存檔用：每張圖的 base64 換成媒體類型、位元組數與 SHA-256（``omitted``）。其他內容原樣。"""
    def block(item):
        if not _is_image(item) or 'data' not in item:
            return item
        raw = base64.b64decode(item['data'])
        return {'type': 'image', 'media_type': item.get('media_type'), 'omitted': True, 'bytes': len(raw),
                'sha256': hashlib.sha256(raw).hexdigest()}
    return [{**m, 'content': [block(b) for b in m['content']]} if isinstance(m.get('content'), list) else m
            for m in messages]


def image_count(messages):
    return sum(1 for m in messages if isinstance(m.get('content'), list) for b in m['content'] if _is_image(b))


def ceiling_input_tokens(messages, extra=None):
    """估價用的輸入上限：圖片以外的內容照舊以位元組計（一個位元組至多一個 token），每張圖加
    ``IMAGE_TOKEN_CEILING``。原始訊息與 ``redact`` 後的訊息算出相同結果。``extra`` 是一起送出的其他內容（例如工具）。"""
    stripped = [{**m, 'content': [b for b in m['content'] if not _is_image(b)]}
                if isinstance(m.get('content'), list) else m for m in messages]
    body = stripped if extra is None else {'messages': stripped, **extra}
    encoded = json.dumps(body, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    return len(encoded) + image_count(messages) * IMAGE_TOKEN_CEILING
