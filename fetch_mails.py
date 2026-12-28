#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从企业邮箱 IMAP 拉取邮件，生成/更新 mails.json 供运管系统读取与分类标记。

凭据全部来自环境变量（GitHub Actions Secrets），不进入前端代码：
  IMAP_HOST        必填，如 imap.exmail.qq.com / imap.qiye.163.com
  IMAP_PORT        默认 993
  IMAP_USER        必填，邮箱账号
  IMAP_PASS        必填，邮箱密码或授权码
  IMAP_FOLDER      默认 INBOX
  IMAP_SSL         默认 1；设为 0 时使用 STARTTLS
  IMAP_SEARCH_DAYS 默认 30；设为 0 表示拉取全部
  MAIL_MAX         默认 300
"""
import os
import sys
import json
import re
import html
import hashlib
import imaplib
import email
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT_PATH = os.path.join(ROOT, 'mails.json')
CST = timezone(timedelta(hours=8))

# 分类关键词（按优先级从上到下匹配邮件主题；主题未命中归「其他」，前端 index.html 使用同一套规则）
CATEGORY_RULES = [
    ('项目汇报', ['周报', '月报', '年报', '季报', '日报', '周汇报', '月汇报',
                 '实施进展汇报', '进展汇报', '述职']),
    ('设备报修', ['电脑', '打印机', '显示器', '键盘', '鼠标', '开机', '蓝屏', '死机',
                 '硬件', '维修', '换机', '笔记本', '主机', '报修', '投影', '复印机', '扫描仪', 'UPS']),
    ('账号权限', ['账号', '帐号', '密码', '权限', '登录', '登陆', '开通', '停用', '解锁',
                 '重置', '单点登录', '域账号', 'AD账号', '邮箱容量', '共享邮箱']),
    ('软件故障', ['无法显示', '打不开', '无法访问', '报错', '崩溃', '故障', '异常', '软件',
                 '安装', '卸载', '升级', 'Office', 'VPN', '杀毒', '浏览器', '钉钉', '企业微信',
                 'Excel', 'Word', '系统更新', '许可证', '工单号']),
    ('网络问题', ['断网', '连不上', '网速', 'WiFi', 'WIFI', '无线', '网线', 'IP地址',
                 '交换机', '路由器', '外网访问', '无法连接', '网络故障']),
    ('通知审批', ['通知', '公告', '会议', '审批', '报销', '请假', '排班', '制度', '签到',
                 '统计表', '填报', '截止', '周报', '例会', '提醒', '推送', '数据修改单',
                 '调整单', '结算', '合同', '概要', '申请', '审核', '方案', '清单', '月报',
                 '计划', '资料收集', '动态']),
]
CATEGORY_DEFAULT = '其他'

# 发件人过滤规则（按邮箱地址精确匹配，不区分大小写）
EXCLUDED_SENDERS = {'cathay-noreply@e.cathaypacific.com', 'news@e.cathaypacific.com'}  # 直接过滤，不入库
IGNORED_SENDERS = {'health@fsg.com.cn', 'info@fsg.com.cn', 'notice@qiye.163.com'}  # 入库但默认状态为「已忽略」


def sender_addr(s):
    """从 '"名称" <addr@example.com>' 中提取纯邮箱地址"""
    m = re.search(r'<([^>]+)>', s or '')
    return (m.group(1) if m else (s or '')).strip().lower()


def addr_list(s):
    """提取字符串中所有邮箱地址（小写）"""
    return [a.lower() for a in re.findall(r'[\w.+-]+@[\w.-]+', s or '')]


def recipient_type(to, cc, self_addr):
    """区分发给我的 / 抄给我的 / 其他（群组或密送）"""
    me = (self_addr or '').strip().lower()
    if me and me in addr_list(to):
        return '收件'
    if me and me in addr_list(cc):
        return '抄送'
    return '其他'

# 脱敏：避免邮件正文中的密钥被提交到公开仓库（同时防止 GitHub Secret Scanning 拦截）
SECRET_PATTERNS = [
    re.compile(r'sk-[A-Za-z0-9_-]{20,}'),
    re.compile(r'gh[pousr]_[A-Za-z0-9]{30,}'),
    re.compile(r'github_pat_[A-Za-z0-9_]{30,}'),
    re.compile(r'AKIA[0-9A-Z]{16}'),
]


def redact_secrets(s):
    if not s:
        return s
    for p in SECRET_PATTERNS:
        s = p.sub('[REDACTED]', s)
    return s


def decode_hdr(s):
    if not s:
        return ''
    try:
        return str(make_header(decode_header(s)))
    except Exception:
        return str(s)


def safe_decode(raw, charset):
    if not raw:
        return ''
    enc = (charset or 'utf-8').strip().lower()
    if enc in ('gb2312', 'gbk', 'iso-8859-1', 'us-ascii', 'unknown-8bit'):
        enc = 'gb18030'
    try:
        return raw.decode(enc, errors='replace')
    except (LookupError, TypeError):
        try:
            return raw.decode('utf-8', errors='replace')
        except Exception:
            return ''


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.skip += 1
        elif tag in ('p', 'div', 'br', 'tr', 'li', 'h1', 'h2', 'h3'):
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in ('script', 'style') and self.skip > 0:
            self.skip -= 1
        elif tag in ('p', 'div', 'tr', 'li'):
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def html_to_text(s):
    p = _TextExtractor()
    try:
        p.feed(s)
    except Exception:
        return html.unescape(re.sub(r'<[^>]+>', ' ', s))
    text = ''.join(p.parts)
    text = html.unescape(text)
    text = re.sub(r'[ \t\xa0]+', ' ', text)
    text = re.sub(r'\n\s*\n+', '\n', text)
    return text.strip()


def extract_body(msg):
    plain, rich = [], []
    parts = []
    if msg.is_multipart():
        parts = [p for p in msg.walk()]
    else:
        parts = [msg]
    for p in parts:
        ct = p.get_content_type()
        cd = str(p.get('Content-Disposition') or '')
        if 'attachment' in cd.lower():
            continue
        if ct not in ('text/plain', 'text/html'):
            continue
        try:
            raw = p.get_payload(decode=True) or b''
        except Exception:
            continue
        text = safe_decode(raw, p.get_content_charset())
        (plain if ct == 'text/plain' else rich).append(text)
    if plain:
        return '\n'.join(plain).strip()
    if rich:
        return html_to_text('\n'.join(rich))
    return ''


def fmt_date(val):
    try:
        dt = parsedate_to_datetime(val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CST)
        return dt.astimezone(CST).strftime('%Y/%m/%d %H:%M')
    except Exception:
        return ''


def auto_category(subject, body=None):
    text = subject or ''
    for cat, keywords in CATEGORY_RULES:
        for kw in keywords:
            if kw.lower() in text.lower():
                return cat
    return CATEGORY_DEFAULT


def make_mid(msg, from_addr, subject, date_str):
    mid = decode_hdr(msg.get('Message-ID') or '').strip()
    if mid:
        return mid.strip('<>')[:160]
    seed = '|'.join([from_addr, subject, date_str]).encode('utf-8', errors='replace')
    return 'H_' + hashlib.sha1(seed).hexdigest()[:20]


def load_existing():
    if not os.path.exists(OUT_PATH):
        return []
    try:
        with open(OUT_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def merge_records(fetched, existing):
    """以 _mid 为键合并：源字段取新邮件，人工分类/状态/标签/备注等保留本地值。"""
    old = {str(r.get('_mid') or ''): r for r in existing if isinstance(r, dict) and r.get('_mid')}
    fetched = [r for r in fetched if sender_addr(r.get('from', '')) not in EXCLUDED_SENDERS]
    merged = []
    for rec in fetched:
        prev = old.get(rec['_mid'])
        # 已合并的重复组：保留合并信息，避免再次拉取时丢失
        if prev and (prev.get('_dup_count') or prev.get('_dup_dates')):
            rec['_dup_count'] = prev.get('_dup_count') or rec.get('_dup_count') or 1
            rec['_dup_dates'] = prev.get('_dup_dates') or rec.get('_dup_dates') or []
        manual = bool(prev and prev.get('_marked'))
        if prev:
            for k in ('category_manual', 'status', 'tag', 'note', 'star', 'read'):
                if k in prev:
                    rec[k] = prev[k]
            if rec.get('category_manual'):
                rec['category'] = prev.get('category') or auto_category(rec['subject'], rec['body'])
            else:
                rec['category'] = auto_category(rec['subject'], rec['body'])
            if '_imported' in prev:
                rec['_imported'] = prev['_imported']
            if '_marked' in prev:
                rec['_marked'] = prev['_marked']
            if '_edited' in prev:
                rec['_edited'] = prev['_edited']
        else:
            rec['category'] = auto_category(rec['subject'], rec['body'])
            rec['category_manual'] = False
            rec['status'] = '待处理'
            rec['tag'] = ''
            rec['note'] = ''
            rec['star'] = False
            rec['read'] = False
            rec['_marked'] = False
            rec['_imported'] = datetime.now(CST).strftime('%Y/%m/%d %H:%M')
        if sender_addr(rec.get('from', '')) in IGNORED_SENDERS and not manual:
            rec['status'] = '已忽略'
        if rec.get('recv_type') == '抄送' and not manual:
            rec['status'] = '已忽略'
        merged.append(rec)
    # 保留本次未拉取到的历史邮件（搜索窗口外的旧邮件、人工录入、已合并行），
    # 否则一次只拉最近 7 天就会把更早的历史全部丢掉
    fetched_ids = {r['_mid'] for r in merged}
    for r in existing:
        if isinstance(r, dict) and r.get('_mid') and r['_mid'] not in fetched_ids:
            if sender_addr(r.get('from', '')) not in EXCLUDED_SENDERS:
                merged.append(r)
    merged.sort(key=lambda r: str(r.get('date') or ''), reverse=True)
    return merged


def mail_group_key(r):
    """同一封邮件内容的分组键：主题 + 发件人（忽略大小写与多余空白）"""
    return (re.sub(r'\s+', ' ', str(r.get('subject') or '')).strip().lower(),
            re.sub(r'\s+', '', str(r.get('from') or '')).lower())


def group_duplicate_mails(records):
    """按「主题+发件人」合并重复邮件：
    - 保留最新一封（日期最大）作为代表行
    - 记录重复次数 _dup_count 与全部时间 _dup_dates（最新的在前）
    - 代表性字段取最新一封，状态取组内最优（待处理>处理中>已完结>已忽略），人工标记/备注合并保留
    """
    groups = {}
    order = []
    for r in records:
        if not isinstance(r, dict):
            continue
        k = mail_group_key(r)
        if k not in groups:
            groups[k] = []
            order.append(k)
        groups[k].append(r)
    out = []
    for k in order:
        arr = groups[k]
        arr.sort(key=lambda x: str(x.get('date') or ''), reverse=True)  # 最新在前
        head = dict(arr[0])
        dup_dates = [str(x.get('date') or '') for x in arr if str(x.get('date') or '')]
        # 若组内已有「人工改过状态」的记录（非默认待处理，或显式标记为人工改过），以人工状态为准
        manual_status = next((x for x in arr if x.get('_edited') is True and x.get('status')), None) \
            or next((x for x in arr if x.get('_marked') and x.get('status') and x.get('status') != '待处理'), None)
        if manual_status:
            head['status'] = manual_status['status']
        else:
            pri = {'待处理': 0, '处理中': 1, '已完结': 2, '已忽略': 3}
            best = min(arr, key=lambda x: pri.get(x.get('status'), 9))
            if best.get('status'):
                head['status'] = best.get('status')
        if any(x.get('_marked') for x in arr):
            head['_marked'] = True
        if any(x.get('_edited') for x in arr):
            head['_edited'] = True
        # 合并标签/备注/分类人工标记
        tags = [x.get('tag') for x in arr if x.get('tag')]
        if tags:
            head['tag'] = tags[0]
        notes = []
        for x in arr:
            n = x.get('note')
            if n and n not in notes:
                notes.append(n)
        if notes:
            head['note'] = '\n'.join(notes)
        manual_cat = next((x.get('category') for x in arr if x.get('category_manual')), None)
        if manual_cat:
            head['category'] = manual_cat
            head['category_manual'] = True
        if any(x.get('star') for x in arr):
            head['star'] = True
        if any(x.get('read') for x in arr):
            head['read'] = True
        # 抄送组统一按「已忽略」处理；若已有明确的人工状态（_marked 且非默认待处理），保留人工值
        if head.get('recv_type') == '抄送' and not manual_status:
            head['status'] = '已忽略'
        # 累加各组原有的合并计数与历史时间，避免多次合并后计数被低估
        total_cnt = 0
        all_dates = []
        for x in arr:
            total_cnt += int(x.get('_dup_count') or 1)
            ds = x.get('_dup_dates') or ([x.get('date')] if x.get('date') else [])
            for d in ds:
                if d and d not in all_dates:
                    all_dates.append(d)
        all_dates.sort(key=lambda d: str(d), reverse=True)
        head['_dup_count'] = max(total_cnt, len(arr))
        head['_dup_dates'] = all_dates or dup_dates
        out.append(head)
    out.sort(key=lambda x: str(x.get('date') or ''), reverse=True)
    return out


def connect_imap():
    host = os.environ.get('IMAP_HOST', '').strip()
    user = os.environ.get('IMAP_USER', '').strip()
    pwd = os.environ.get('IMAP_PASS', '')
    if not (host and user and pwd):
        raise RuntimeError('未配置 IMAP_HOST / IMAP_USER / IMAP_PASS，请在 GitHub Actions Secrets 中设置')
    port = int(os.environ.get('IMAP_PORT') or '993')
    use_ssl = os.environ.get('IMAP_SSL', '1').strip() != '0'
    if use_ssl:
        conn = imaplib.IMAP4_SSL(host, port)
    else:
        conn = imaplib.IMAP4(host, port)
        conn.starttls()
    conn.login(user, pwd)
    return conn


def fetch_mails():
    conn = connect_imap()
    try:
        folder = os.environ.get('IMAP_FOLDER') or 'INBOX'
        status, _ = conn.select(folder, readonly=True)
        if status != 'OK':
            raise RuntimeError('无法选择邮箱文件夹: ' + folder)
        days = int(os.environ.get('IMAP_SEARCH_DAYS') or '30')
        criteria = 'ALL' if days <= 0 else '(SINCE "%s")' % (datetime.now(CST) - timedelta(days=days)).strftime('%d-%b-%Y')
        status, data = conn.search(None, criteria)
        if status != 'OK':
            raise RuntimeError('搜索邮件失败')
        ids = (data[0] or b'').split()
        limit = int(os.environ.get('MAIL_MAX') or '300')
        ids = ids[-limit:]
        records = []
        for mid_bytes in reversed(ids):
            try:
                status, msg_data = conn.fetch(mid_bytes, '(RFC822)')
                if status != 'OK' or not msg_data or not msg_data[0]:
                    continue
                raw = msg_data[0][1]
                msg = email.message_from_bytes(raw)
                frm = decode_hdr(msg.get('From'))
                to = decode_hdr(msg.get('To'))
                cc = decode_hdr(msg.get('Cc'))
                subject = decode_hdr(msg.get('Subject')) or '(无主题)'
                date_str = fmt_date(msg.get('Date'))
                body = extract_body(msg)
                rec = {
                    '_mid': make_mid(msg, frm, subject, date_str),
                    'message_id': decode_hdr(msg.get('Message-ID') or ''),
                    'from': frm,
                    'to': to,
                    'cc': cc,
                    'recv_type': recipient_type(to, cc, os.environ.get('IMAP_USER', '')),
                    'subject': redact_secrets(subject),
                    'date': date_str,
                    'snippet': redact_secrets(re.sub(r'\s+', ' ', body)[:200]),
                    'body': redact_secrets(body[:1200]),
                }
                records.append(rec)
            except Exception as exc:
                print('跳过一封解析失败的邮件:', exc, file=sys.stderr)
        return records
    finally:
        try:
            conn.close()
        except Exception:
            pass
        try:
            conn.logout()
        except Exception:
            pass


def main():
    if not (os.environ.get('IMAP_HOST') and os.environ.get('IMAP_USER') and os.environ.get('IMAP_PASS')):
        print('IMAP Secrets 未配置，跳过拉取，保留现有 mails.json')
        return 0
    fetched = fetch_mails()
    existing = load_existing()
    merged = merge_records(fetched, existing)
    merged = group_duplicate_mails(merged)
    with open(OUT_PATH, 'w', encoding='utf-8') as f:
        json.dump(merged, f, ensure_ascii=False, separators=(',', ':'))
        f.write('\n')
    print('邮件拉取完成：本次 %d 封，累计 %d 封' % (len(fetched), len(merged)))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        print('邮件拉取失败: %s' % exc, file=sys.stderr)
        sys.exit(1)
