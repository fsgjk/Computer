#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把飞书看板导出的最新 CSV 增量同步到 itops.json，并被 sync_itops_feishu.py 复用。

用法：
    python3 sync_itops.py [CSV路径]
不传路径时，自动取 /root/uploads 下最新的「IT运维清单看板*.csv」。

同步规则（按 No. 作为主键，保守不覆盖人工内容）：
- 新 No.：新增记录，生成 _uid=IT_<No 4位>、_ts=提出时间毫秒
- 已有 No.：只补本地为空的字段（页面上已填/已改的内容一律不覆盖）
- 本地有、数据源里没有的 No.：保留不删
- 同步后按 _ts 降序保存
"""
import csv
import glob
import json
import os
import re
import sys
from datetime import datetime

OUT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'itops.json')

FIELDS = [
    'No.', '提出人', '提出时间', '类型', '总类', '分类', '问题描述', '问题原因+处理方案',
    '邮件供应商日期', '软件单号', '故障等级', '是否完结', '工时（天）', '响应时间（分）',
    '响应耗时（分）', '完成时间', '完成耗时（分）', '备注', '父记录',
]


def parse_ts(s):
    if not s:
        return 0
    t = str(s).strip().replace('：', ':').replace('／', '/').replace('-', '/')
    m = re.match(r'^(\d{4})/(\d{1,2})/(\d{1,2})(?:\D+(\d{1,2}):(\d{1,2}))?', t)
    if not m:
        return 0
    try:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hh = int(m.group(4)) if m.group(4) else 0
        mm = int(m.group(5)) if m.group(5) else 0
        return int(datetime(y, mo, d, hh, mm).timestamp() * 1000)
    except Exception:
        return 0


def normalize_time(s):
    """与页面清洗规则一致：有时间的规范成 YYYY/MM/DD HH:mm；只有日期的保持原样"""
    if not s:
        return s
    t = str(s).strip().replace('：', ':').replace('；', ':').replace(';', ':').replace('／', '/').replace('-', '/')
    t = re.sub(r'\s+', ' ', t).strip()
    slash = re.match(r'^(\d{4}/\d{1,2}/\d{1,2})\s+(\d{1,2})/(\d{1,2})$', t)
    if slash:
        t = slash.group(1) + ' ' + slash.group(2) + ':' + slash.group(3)
    elif ':' not in t:
        return str(s).strip()
    m = re.match(r'^(\d{4})/(\d{1,2})/(\d{1,2})\s*[:T]?\s*(\d{1,2})\s*:\s*(\d{1,2})', t)
    if not m:
        m2 = re.match(r'^(\d{4})/(\d{1,2})/\s*(\d{1,2})?\s*[:T]?\s*(\d{1,2})\s*:\s*(\d{1,2})', t)
        if not m2:
            return str(s).strip()
        m = m2
    try:
        y, mo, d, hh, mm = (int(m.group(i)) for i in (1, 2, 3, 4, 5))
        datetime(y, mo, d, hh, mm)
        return '%04d/%02d/%02d %02d:%02d' % (y, mo, d, hh, mm)
    except Exception:
        return str(s).strip()


TIME_FIELDS = {'提出时间'}


def find_csv():
    pats = ['/root/uploads/*/*IT运维*.csv', '/root/uploads/*IT运维*.csv', '/workspace/*IT运维*.csv']
    files = []
    for p in pats:
        files.extend(glob.glob(p))
    if not files:
        return None
    return max(files, key=os.path.getmtime)


def load_csv(path):
    with open(path, encoding='utf-8-sig', newline='') as f:
        rows = list(csv.reader(f))
    if not rows:
        return []
    header = [h.strip() for h in rows[0]]
    idx = {h: i for i, h in enumerate(header)}
    out = []
    for r in rows[1:]:
        if not any(str(x).strip() for x in r):
            continue
        rec = {}
        for k in FIELDS:
            i = idx.get(k)
            rec[k] = (r[i].strip() if i is not None and i < len(r) else '')
        for h, i in idx.items():
            if h not in rec and i < len(r):
                rec[h] = r[i].strip()
        if rec.get('No.') or rec.get('问题描述'):
            out.append(rec)
    return out


def sync_records(incoming, out_path=None):
    """把 incoming 记录增量合并进 itops.json，返回 (新增数, 补空数, 无变化数, 总数)"""
    out_path = out_path or OUT_PATH
    old = json.load(open(out_path, encoding='utf-8')) if os.path.exists(out_path) else []
    by_no = {}
    for r in old:
        no = str(r.get('No.') or '').strip()
        if no:
            by_no[no] = r
    used_uid = {r.get('_uid') for r in old if r.get('_uid')}

    added = updated = unchanged = 0
    for rec in incoming:
        no = str(rec.get('No.') or '').strip()
        if not no:
            continue
        cur = by_no.get(no)
        if cur is None:
            newrec = {k: rec.get(k, '') for k in FIELDS}
            newrec['提出时间'] = normalize_time(newrec.get('提出时间', ''))
            for k, v in rec.items():
                if k not in newrec:
                    newrec[k] = v
            uid = 'IT_%04d' % int(no) if no.isdigit() else 'IT_' + re.sub(r'\W', '', no)
            if uid in used_uid:
                uid = uid + '_' + re.sub(r'\W', '', no)
            used_uid.add(uid)
            newrec['_uid'] = uid
            newrec['_ts'] = parse_ts(newrec.get('提出时间')) or int(datetime.now().timestamp() * 1000)
            old.append(newrec)
            by_no[no] = newrec
            added += 1
        else:
            # 已有记录：只补本地为空的字段，绝不覆盖页面上已填/已改的内容
            changed = False
            for k in FIELDS:
                nv = str(rec.get(k) or '').strip()
                ov = str(cur.get(k) or '').strip()
                if k in TIME_FIELDS:
                    nv = normalize_time(nv)
                if ov != '' or nv == '':
                    continue
                cur[k] = nv
                changed = True
            if changed:
                cur['_ts'] = parse_ts(cur.get('提出时间')) or cur.get('_ts') or 0
                updated += 1
            else:
                unchanged += 1

    old.sort(key=lambda r: (r.get('_ts') or 0), reverse=True)
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(old, f, ensure_ascii=False, separators=(',', ':'))
        f.write('\n')
    return added, updated, unchanged, len(old)


def main():
    csv_path = sys.argv[1] if len(sys.argv) > 1 else find_csv()
    if not csv_path or not os.path.exists(csv_path):
        print('未找到 IT 运维清单 CSV 文件，请传入路径：python3 sync_itops.py <csv>')
        return 1
    print('使用数据源：', csv_path)
    incoming = load_csv(csv_path)
    print('CSV 记录数：', len(incoming))
    added, updated, unchanged, total = sync_records(incoming)
    print('同步完成：新增 %d 条，补空 %d 条，无变化 %d 条，当前共 %d 条' % (added, updated, unchanged, total))
    return 0


if __name__ == '__main__':
    sys.exit(main())
