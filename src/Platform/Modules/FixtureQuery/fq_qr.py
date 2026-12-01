#!/usr/bin/env python3
# fq_qr.py：二维码生成。仅用 reportlab QrCodeWidget + PIL 绘制（零新依赖），并用 zxingcpp 自检解码文本。

import argparse
import contextlib
import io
import json
import os
import sys
import traceback

from PIL import Image, ImageDraw
from reportlab.graphics.barcode.qr import QrCodeWidget

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass


class QrError(Exception):
    def __init__(self, cn, en=''):
        super().__init__(cn)
        self.cn = cn
        self.en = en


def run(args):
    text, out, S, B = args.text, args.out, args.box, args.border
    q = QrCodeWidget(text)
    q.qr.make()                       # 关键：调用后 modules 才填充
    modules = q.qr.modules
    n = q.qr.getModuleCount()
    w = (n + 2 * B) * S
    im = Image.new('RGB', (w, w), 'white')
    d = ImageDraw.Draw(im)
    for y, row in enumerate(modules):
        for x, v in enumerate(row):
            if v:
                d.rectangle([(x + B) * S, (y + B) * S,
                             (x + B) * S + S - 1, (y + B) * S + S - 1], fill='black')
    parent = os.path.dirname(os.path.abspath(out))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    im.save(out, 'PNG')

    # 自检：解码文本必须与入参一致；失败要能报出来
    try:
        import zxingcpp
        res = zxingcpp.read_barcode(im)
        decoded = res.text if res is not None else None
        if decoded != text:
            raise RuntimeError(f'decode mismatch: {decoded!r} != {text!r}')
    except Exception as e:
        raise QrError('二维码生成失败，请稍后重试。', str(e))

    return {'success': True, 'out': out, 'text': text, 'modules': n, 'size': [w, w]}


def build_parser():
    p = argparse.ArgumentParser(description='夹具查询二维码生成')
    p.add_argument('--text', required=True, help='二维码内容（URL）')
    p.add_argument('--out', required=True, help='输出 png 路径')
    p.add_argument('--box', type=int, default=14, help='单模块像素')
    p.add_argument('--border', type=int, default=4, help='静区模块数')
    return p


def main():
    args = build_parser().parse_args()
    sink = io.StringIO()
    try:
        with contextlib.redirect_stdout(sink):
            result = run(args)
    except QrError as e:
        result = {'success': False, 'error': e.cn, 'detail': e.en or traceback.format_exc()}
    except Exception:
        result = {'success': False, 'error': '二维码生成失败，请稍后重试。', 'detail': traceback.format_exc()}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
