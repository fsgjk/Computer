#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通过飞书开放平台 API 拉取「IT运维清单看板」多维表格最新记录，增量同步到 itops.json。

所需环境变量（GitHub Actions Secrets / 本地 shell 均可）：
  FEISHU_APP_ID       飞书自建应用 App ID（cli_xxx）
  FEISHU_APP_SECRET   飞书自建应用 App Secret
  FEISHU_WIKI_TOKEN   可选，默认 U9JUwDD74iWWgzk787Ucmihenic（看板的 wiki token）
  FEISHU_APP_TOKEN    可选，已知多维表格 app_token 时直接传它，省去 wiki 解析
  FEISHU_TABLE_ID     可选，默认 tbl19tLFk5dorz4i

用法：
  python3 sync_itops_feishu.py            # 拉取并增量同步
  python3 sync_itops_feishu.py --dry-run  # 只打印解析结果，不写文件

同步策略与 sync_itops.py 一致：按 No. 匹配，新记录新增，老记录只补空字段，
不覆盖页面上人工改过的内容（页面编辑优先）。
"""
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sync_itops import FIELDS, sync_records  # noqa: E402

BASE = 'https://open.feishu.cn/open-apis'
CST = timezone(timedelta(hours=8))

WIKI_TOKEN = os.environ.get('FEISHU_WIKI_TOKEN') or 'U9JUwDD74iWWgzk787Ucmihenic'
TABLE_ID = os.environ.get('FEISHU_TABLE_ID') or 'tbl19tLFk5dorz4i'
APP_TOKEN = os.environ.get('FEISHU_APP_TOKEN') or ''

DATE_FIELDS = {'提出时间', '响应时间（分）', '完成时间', '邮件供应商日期'}
TIME_ONLY_FIELDS = {'提出时间', '响应时间（分）', '完成时间'}


def get_token():
    app_id = os.environ.get('FEISHU_APP_ID', '').strip()
    app_secret = os.environ.get('FEISHU_APP_SECRET', '').strip()
    if not (app_id and app_secret):
        raise RuntimeError('未配置 FEISHU_APP_ID / FEISHU_APP_SECRET')
    r = requests.post(BASE + '/auth/v3/tenant_access_token/internal',
                      json={'app_id': app_id, 'app_secret': app_secret}, timeout=30)
    j = r.json()
    if j.get('code') != 0:
        raise RuntimeError('获取 tenant_access_token 失败: %s' % j)
    return j['tenant_access_token']


def resolve_app_token(access_token):
    """把 wiki token 解析为多维表格的 app_token（obj_token）"""
    if APP_TOKEN:
        return APP_TOKEN
    r = requests.get(BASE + '/wiki/v2/spaces/get_node',
                     headers={'Authorization': 'Bearer ' + access_token},
                     params={'token': WIKI_TOKEN}, timeout=30)
    j = r.json()
    if j.get('code') == 0 and j.get('data', {}).get('node', {}).get('obj_token'):
        return j['data']['node']['obj_token']
    # 兜底：wiki token 本身可能就是一个 bitable app_token
    print('wiki 解析失败，尝试直接使用 wiki token 作为 app_token：', j.get('msg'))
    return WIKI_TOKEN


def fmt_ms(ms, with_time=True):
    dt = datetime.fromtimestamp(int(ms) / 1000, CST)
    if with_time:
        return dt.strftime('%Y/%m/%d %H:%M')
    return dt.strftime('%Y/%m/%d')


def cell_to_text(field, val):
    """把飞书多维表格单元格值转换为纯文本"""
    if val is None:
        return ''
    if isinstance(val, bool):
        return '是' if val else '否'
    if isinstance(val, (int, float)):
        if field in DATE_FIELDS and val > 10 ** 11:
            return fmt_ms(val, with_time=(field in TIME_ONLY_FIELDS))
        return str(int(val)) if float(val).is_integer() else str(val)
    if isinstance(val, str):
        s = val.strip()
        # 字符串里若是毫秒时间戳也转换
        if field in DATE_FIELDS and s.isdigit() and int(s) > 10 ** 11:
            return fmt_ms(int(s), with_time=(field in TIME_ONLY_FIELDS))
        return s
    if isinstance(val, list):
        parts = []
        for it in val:
            if isinstance(it, dict):
                parts.append(str(it.get('text') or it.get('name') or it.get('value') or ''))
            else:
                parts.append(cell_to_text(field, it))
        return ''.join(p for p in parts if p).strip()
    if isinstance(val, dict):
        if 'value' in val and isinstance(val['value'], list):
            return cell_to_text(field, val['value'])
        if 'text' in val:
            return str(val.get('text') or '').strip()
        if 'link' in val:
            return str(val.get('link') or '').strip()
        if 'name' in val:
            return str(val.get('name') or '').strip()
    return str(val).strip()


def fetch_records(access_token, app_token):
    """分页拉取多维表格全部记录"""
    items = []
    page_token = ''
    while True:
        params = {'page_size': 500}
        if page_token:
            params['page_token'] = page_token
        r = requests.get(BASE + '/bitable/v1/apps/%s/tables/%s/records' % (app_token, TABLE_ID),
                         headers={'Authorization': 'Bearer ' + access_token}, params=params, timeout=60)
        j = r.json()
        if j.get('code') != 0:
            raise RuntimeError('拉取记录失败: %s' % j)
        data = j.get('data', {})
        items.extend(data.get('items') or [])
        if not data.get('has_more'):
            break
        page_token = data.get('page_token') or ''
        if not page_token:
            break
    return items


def normalize_records(items):
    out = []
    for it in items:
        fields = it.get('fields') or {}
        rec = {}
        for k, v in fields.items():
            rec[k] = cell_to_text(k, v)
        # 保证标准列都在
        for k in FIELDS:
            rec.setdefault(k, '')
        if rec.get('No.') or rec.get('问题描述'):
            out.append(rec)
    return out


def main():
    dry = '--dry-run' in sys.argv
    token = get_token()
    app_token = resolve_app_token(token)
    print('app_token:', app_token, 'table:', TABLE_ID)
    items = fetch_records(token, app_token)
    print('拉取记录数：', len(items))
    incoming = normalize_records(items)
    print('规范化记录数：', len(incoming))
    if incoming:
        sample = incoming[-1]
        print('样例：', json.dumps({k: sample.get(k) for k in ('No.', '提出时间', '问题描述', '是否完结')}, ensure_ascii=False))
    if dry:
        return 0
    added, updated, unchanged, total = sync_records(incoming)
    print('同步完成：新增 %d 条，补空 %d 条，无变化 %d 条，当前共 %d 条' % (added, updated, unchanged, total))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        print('飞书同步失败：%s' % exc, file=sys.stderr)
        sys.exit(1)
