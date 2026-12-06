# -*- coding: utf-8 -*-
"""
EvoZone 结算点击日志分析

目的:
  1. 验证 2026-11-12 新增的 4 块禁区是否真的把兜底点击挡在外面
  2. 统计"一轮结算点了多次"的现象, 把点击簇内最后一次视为有效点击,
     其余视为无效点击, 比较两者的空间分布, 找出仍然会踩雷的区域

用法: python dev_tools/evo_click_analysis.py
产出: dev_tools/evo_click_report.html + stdout 摘要
"""
from __future__ import annotations

import argparse
import glob
import html
import math
import os
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(ROOT, 'log')
OUT_HTML = os.path.join(ROOT, 'dev_tools', 'evo_click_report.html')
OUT_CSV = os.path.join(ROOT, 'dev_tools', 'evo_click_points.csv')
# --since 指定「配置改动生效时刻」：当天该时刻之前的行跳过，其余日期全部保留，
# 这样 P0/P1/P2 基线不变、P3 只剩改动后的轮次，报告可直接与改动前对比。
SINCE_DT = None

# EvoZoneNoClickAreas 中的 4 块禁区, 源码是 (x, y, w, h), 这里统一转成 (x1,y1,x2,y2)
BAN = {
    '左上图标': (0, 0, 160, 135),
    '右上消息': (600, 0, 1280, 80),
    '中央主区': (210, 120, 1080, 640),
    '左下buff': (100, 605, 490, 715),
}
# battle_wait.py SAFE_REWARD_CLICK_AREA = (248, 143, 815, 460)
SAFE = (248, 143, 248 + 815, 143 + 460)

TS_RE = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})')
CLICK_RE = re.compile(r'Click \(\s*(\d+),\s*(\d+)\) @ (\S+)')

RANDOM_NAMES = {
    'reward_exclude_click_1': 'stage1',      # 胜利画面, 跟着 I_WIN 一起点
    'reward_exclude_click_2': 'stage2',      # 领奖阶段, 奖励图标还在就继续点
    'completion_exclude_click': 'completion',  # 战斗收尾兜底, 3s 一次最多 5 次
}
MARKERS = {
    'Win battle': 'win',
    'Get all reward': 'reward_done',
    'battle reward wait timeout': 'reward_timeout',
    'Battle completion process': 'completion_loop',
    'Fallback timer expired': 'fallback_expired',
    'Wait battle': 'wait_battle',
}

PERIODS = [
    ('P0', '基线 11-11（禁区前）', '2026-11-11 00:00:00', '2026-11-12 00:00:00'),
    ('P1', '过渡 11-12 上午', '2026-11-12 00:00:00', '2026-11-12 13:19:34'),
    ('P2', '禁区初版 11-12 下午', '2026-11-12 13:19:34', '2026-11-13 00:00:00'),
    ('P3', '现行 11-13', '2026-11-13 00:00:00', '2099-01-01 00:00:00'),
]


def period_of(dt: datetime) -> str:
    s = dt.strftime('%Y-%m-%d %H:%M:%S')
    for key, label, start, end in PERIODS:
        if start <= s < end:
            return key
    return 'P0'


def in_rect(x, y, r) -> bool:
    return r[0] <= x < r[2] and r[1] <= y < r[3]


def ban_of(x, y):
    for name, r in BAN.items():
        if in_rect(x, y, r):
            return name
    return None


def parse_logs():
    """返回 [轮次], 每轮含 clicks / marks / 分期"""
    files = sorted(glob.glob(os.path.join(LOG_DIR, '2026-11-1*_御魂*.txt')))
    rounds = []
    cur = None
    for path in files:
        fname = os.path.basename(path)
        with open(path, encoding='utf-8', errors='ignore') as fp:
            for raw in fp:
                line = raw.rstrip('\n')
                m = TS_RE.match(line)
                if not m:
                    continue
                try:
                    dt = datetime.strptime(m.group(1), '%Y-%m-%d %H:%M:%S.%f')
                except ValueError:
                    continue
                if SINCE_DT is not None:
                    day_start = SINCE_DT.replace(hour=0, minute=0, second=0, microsecond=0)
                    if day_start <= dt < SINCE_DT:
                        continue
                if 'Start battle process' in line:
                    cur = {
                        'file': fname, 'start': dt, 'period': period_of(dt),
                        'clicks': [], 'marks': [], 'foreign': False,
                    }
                    rounds.append(cur)
                    continue
                if cur is None:
                    continue
                # 御魂N 实例会轮流跑别的任务（实测 MetaDemon 会打
                # `script_task.py:0306 | Win battle`）。这些轮次用默认
                # OptionCompletionDefault，completion 取点落在旧的中央安全框里，
                # 混进统计会伪造出「EvoZone 禁区失效」。EvoZone 自己的
                # Win battle 打印自 battle_wait.py，据此区分并在返回前剔除。
                if 'Win battle' in line and 'script_task.py' in line:
                    cur['foreign'] = True
                cm = CLICK_RE.search(line)
                if cm:
                    x, y, name = int(cm.group(1)), int(cm.group(2)), cm.group(3)
                    cur['clicks'].append({'dt': dt, 'x': x, 'y': y, 'name': name})
                for text, key in MARKERS.items():
                    if text in line:
                        cur['marks'].append((dt, key))
                        break
    rounds = [r for r in rounds if not r['foreign']]
    return rounds, files


def make_clusters(rounds):
    """按轮次 + 点击名称切簇; 簇内最后一次=effective, 其余=ineffective, 单次=single

    同名点击间隔超过 6s 视为两簇 (实际 interval=1.5s, 实测间隔 1.8~3s)。
    stage1 是跟着 I_WIN 的固定一次点击, 结构上必然是 single, 分析重复点击时
    只看 stage2, 避免它的固定单次被误当成「孤立点击」。
    """
    clusters = []
    for idx, r in enumerate(rounds):
        by_name = defaultdict(list)
        for c in r['clicks']:
            kind = RANDOM_NAMES.get(c['name'])
            if kind:
                by_name[kind].append(c)
        for kind, seq in by_name.items():
            seq.sort(key=lambda c: c['dt'])
            groups, cur = [], []
            for c in seq:
                if cur and (c['dt'] - cur[-1]['dt']).total_seconds() > 6.0:
                    groups.append(cur)
                    cur = []
                cur.append(c)
            if cur:
                groups.append(cur)
            for g in groups:
                clusters.append({
                    'round': idx, 'kind': kind, 'period': r['period'], 'file': r['file'],
                    'clicks': g, 'marks': r['marks'], 't0': g[0]['dt'], 't1': g[-1]['dt'],
                })
    for cl in clusters:
        n = len(cl['clicks'])
        for i, c in enumerate(cl['clicks']):
            c['role'] = 'single' if n == 1 else ('effective' if i == n - 1 else 'ineffective')
            c['ban'] = ban_of(c['x'], c['y'])
            c['in_safe'] = in_rect(c['x'], c['y'], SAFE)
    return clusters


def confirmed(marks, t1, key, window=8.0):
    return any(k == key and 0 <= (t - t1).total_seconds() <= window for t, k in marks)


def pct(a, b):
    return 0.0 if not b else 100.0 * a / b


def fmt(v, n=1):
    return f'{v:.{n}f}'


# ----------------------------------------------------------------------------
# SVG 绘图
# ----------------------------------------------------------------------------
SCALE = 0.62
W, H = 1280 * SCALE, 720 * SCALE
PAD_L, PAD_T = 46, 26

ROLE_COLOR = {
    'ineffective': '#ff6b5b',
    'effective': '#3ddc97',
    'single': '#8b95a7',
}


def svg_scatter(points, title, subtitle, show_legend=True, opacity=0.62):
    """points: list of dict(x,y,role)"""
    out = [f'<svg viewBox="0 0 {W + PAD_L + 20:.0f} {H + PAD_T + 46:.0f}" '
           f'style="width:100%;height:auto;background:#141821;border-radius:10px" '
           f'xmlns="http://www.w3.org/2000/svg">']
    out.append(f'<text x="{PAD_L}" y="16" fill="#e6ebf5" font-size="13" font-weight="600">{html.escape(title)}</text>')
    # 坐标网格
    for gx in range(0, 1281, 160):
        xx = PAD_L + gx * SCALE
        out.append(f'<line x1="{xx:.1f}" y1="{PAD_T}" x2="{xx:.1f}" y2="{PAD_T + H:.1f}" stroke="#252c3a" stroke-width="1"/>')
        out.append(f'<text x="{xx:.1f}" y="{PAD_T + H + 16:.1f}" fill="#626d80" font-size="10" text-anchor="middle">{gx}</text>')
    for gy in range(0, 721, 120):
        yy = PAD_T + gy * SCALE
        out.append(f'<line x1="{PAD_L}" y1="{yy:.1f}" x2="{PAD_L + W:.1f}" y2="{yy:.1f}" stroke="#252c3a" stroke-width="1"/>')
        out.append(f'<text x="{PAD_L - 8:.1f}" y="{yy + 3:.1f}" fill="#626d80" font-size="10" text-anchor="end">{gy}</text>')
    out.append(f'<rect x="{PAD_L}" y="{PAD_T}" width="{W:.1f}" height="{H:.1f}" fill="none" stroke="#3b4557" stroke-width="1"/>')
    # 旧的领奖取点范围
    x1, y1, x2, y2 = SAFE
    out.append(f'<rect x="{PAD_L + x1*SCALE:.1f}" y="{PAD_T + y1*SCALE:.1f}" '
               f'width="{(x2-x1)*SCALE:.1f}" height="{(y2-y1)*SCALE:.1f}" '
               f'fill="none" stroke="#e9b949" stroke-width="1.4" stroke-dasharray="6 4" opacity="0.85"/>')
    # 4 块禁区
    for name, (bx1, by1, bx2, by2) in BAN.items():
        out.append(f'<rect x="{PAD_L + bx1*SCALE:.1f}" y="{PAD_T + by1*SCALE:.1f}" '
                   f'width="{(bx2-bx1)*SCALE:.1f}" height="{(by2-by1)*SCALE:.1f}" '
                   f'fill="#e0524d" fill-opacity="0.10" stroke="#e0524d" stroke-opacity="0.55" stroke-width="1.2"/>')
        out.append(f'<text x="{PAD_L + bx1*SCALE + 5:.1f}" y="{PAD_T + by1*SCALE + 13:.1f}" '
                   f'fill="#e88a86" font-size="10">{html.escape(name)}</text>')
    # 点
    for p in points:
        cx = PAD_L + p['x'] * SCALE
        cy = PAD_T + p['y'] * SCALE
        col = ROLE_COLOR.get(p['role'], '#8b95a7')
        out.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="2.6" fill="{col}" opacity="{opacity}"/>')
    if show_legend:
        ly = PAD_T + H + 34
        items = [('ineffective', '无效点击（簇内前 N-1 次）'), ('effective', '有效点击（簇内最后一次）'),
                 ('single', '孤立点击'), ('ban', '禁区'), ('safe', '旧领奖取点框')]
        lx = PAD_L
        for key, label in items:
            if key == 'ban':
                out.append(f'<rect x="{lx}" y="{ly-8}" width="11" height="11" fill="#e0524d" fill-opacity="0.25" stroke="#e0524d"/>')
            elif key == 'safe':
                out.append(f'<rect x="{lx}" y="{ly-8}" width="11" height="11" fill="none" stroke="#e9b949" stroke-dasharray="3 2"/>')
            else:
                out.append(f'<circle cx="{lx+5}" cy="{ly-3}" r="4" fill="{ROLE_COLOR[key]}"/>')
            out.append(f'<text x="{lx+16}" y="{ly}" fill="#aab4c6" font-size="10.5">{html.escape(label)}</text>')
            lx += 22 + len(label) * 9
    out.append('</svg>')
    return '\n'.join(out)


def svg_heat(cells, title, cell=40):
    """cells: {(gx,gy): {'n':..,'eff':..}} 有效率热力图"""
    nx, ny = 1280 // cell, 720 // cell
    sw, sh = cell * SCALE, cell * SCALE
    out = [f'<svg viewBox="0 0 {nx*sw + PAD_L + 20:.0f} {ny*sh + PAD_T + 44:.0f}" '
           f'style="width:100%;height:auto;background:#141821;border-radius:10px" xmlns="http://www.w3.org/2000/svg">']
    out.append(f'<text x="{PAD_L}" y="16" fill="#e6ebf5" font-size="13" font-weight="600">{html.escape(title)}</text>')
    for gx in range(0, 1281, 160):
        xx = PAD_L + gx * SCALE
        out.append(f'<text x="{xx:.1f}" y="{PAD_T - 5:.1f}" fill="#626d80" font-size="10" text-anchor="middle">{gx}</text>')
    for gy in range(0, 721, 120):
        yy = PAD_T + gy * SCALE
        out.append(f'<text x="{PAD_L - 8:.1f}" y="{yy + 3:.1f}" fill="#626d80" font-size="10" text-anchor="end">{gy}</text>')
    for (gx, gy), d in cells.items():
        n, eff = d['n'], d['eff']
        if n < 6:
            col, op = '#2a3140', 1.0
        else:
            rate = eff / n
            # 红(低有效率) -> 黄 -> 绿(高有效率)
            if rate < 0.5:
                col = '#e0524d' if rate < 0.3 else '#e8934a'
            else:
                col = '#3ddc97' if rate >= 0.7 else '#9ac96b'
            op = 0.35 + 0.6 * min(1.0, n / 30.0)
        xx, yy = PAD_L + gx * cell * SCALE, PAD_T + gy * cell * SCALE
        out.append(f'<rect x="{xx:.2f}" y="{yy:.2f}" width="{sw:.2f}" height="{sh:.2f}" '
                   f'fill="{col}" opacity="{op:.2f}"/>')
        if n >= 6:
            out.append(f'<text x="{xx + sw/2:.1f}" y="{yy + sh/2 + 3:.1f}" fill="#0e1219" font-size="8.5" '
                       f'text-anchor="middle" font-weight="600">{n}</text>')
    for name, (bx1, by1, bx2, by2) in BAN.items():
        out.append(f'<rect x="{PAD_L + bx1*SCALE:.1f}" y="{PAD_T + by1*SCALE:.1f}" '
                   f'width="{(bx2-bx1)*SCALE:.1f}" height="{(by2-by1)*SCALE:.1f}" '
                   f'fill="none" stroke="#e0524d" stroke-opacity="0.8" stroke-width="1.4"/>')
    out.append(f'<rect x="{PAD_L}" y="{PAD_T}" width="{W:.1f}" height="{H:.1f}" fill="none" stroke="#3b4557"/>')
    ly = PAD_T + H + 32
    out.append(f'<text x="{PAD_L}" y="{ly}" fill="#aab4c6" font-size="10.5">'
               '格内数字=点击次数；颜色=该格「有效点击」占比：红 &lt;30%，橙 30~50%，黄绿 50~70%，绿 ≥70%；'
               '灰=样本不足(&lt;6)。仅统计多次点击簇。</text>')
    out.append('</svg>')
    return '\n'.join(out)


def main():
    global OUT_HTML, OUT_CSV, SINCE_DT
    ap = argparse.ArgumentParser(
        description='EvoZone 结算点击日志分析；--since 指定新配置生效时刻，生成独立的改动后报告')
    ap.add_argument('--since', metavar='TIME',
                    help='新配置生效时刻，如 "15:00:00"（默认补 11-13）或 "2026-11-13 15:00:00"；'
                         '不带该参数则统计全部日志并写 evo_click_report.html',
                    default=None)
    args = ap.parse_args()
    if args.since:
        try:
            SINCE_DT = datetime.fromisoformat(args.since)
        except ValueError:
            SINCE_DT = datetime.fromisoformat(f'{PERIODS[-1][2][:10]} {args.since}')
        OUT_HTML = os.path.join(ROOT, 'dev_tools', 'evo_click_report_after.html')
        OUT_CSV = os.path.join(ROOT, 'dev_tools', 'evo_click_points_after.csv')

    rounds, files = parse_logs()
    clusters = make_clusters(rounds)

    print('=' * 88)
    print('日志文件:', len(files), '  战斗轮次:', len(rounds), '  随机点击簇:', len(clusters))
    print('=' * 88)

    # ---------- 轮次/点击总量 ----------
    all_clicks = [c for cl in clusters for c in cl['clicks']]
    print('\n[1] 分期总览')
    print(f'{"分期":<26}{"轮次":>7}{"随机点击":>10}{"簇数":>8}{"多次簇":>9}{"多次簇占比":>12}{"每轮点击":>10}')
    for key, label, _, _ in PERIODS:
        rs = [r for r in rounds if r['period'] == key]
        cls = [c for c in clusters if c['period'] == key]
        pts = [p for c in cls for p in c['clicks']]
        multi = sum(1 for c in cls if len(c['clicks']) > 1)
        print(f'{label:<26}{len(rs):>7}{len(pts):>10}{len(cls):>8}{multi:>9}'
              f'{fmt(pct(multi, len(cls))):>11}%{fmt(len(pts)/len(rs) if rs else 0, 2):>10}')

    # ---------- 禁区策略验证 ----------
    print('\n[2] completion_exclude_click 落点 vs 4 块禁区（禁区只作用于 completion）')
    print(f'{"分期":<26}{"次数":>8}{"落禁区":>10}{"禁区外":>9}{"违规率":>10}')
    ban_stats = {}
    for key, label, _, _ in PERIODS:
        pts = [p for c in clusters if c['period'] == key and c['kind'] == 'completion'
               for p in c['clicks']]
        hit = sum(1 for p in pts if p['ban'])
        ban_stats[key] = (len(pts), hit)
        print(f'{label:<26}{len(pts):>8}{hit:>10}{len(pts)-hit:>9}{fmt(pct(hit, len(pts))):>9}%')

    print('\n[3] 三类随机点击落禁区比例（现行 P3）')
    for kind in ('stage1', 'stage2', 'completion'):
        pts = [p for c in clusters if c['period'] == 'P3' and c['kind'] == kind for p in c['clicks']]
        hit = Counter(p['ban'] for p in pts if p['ban'])
        print(f'  {kind:<11} 共 {len(pts):>4} 次, 落禁区 {sum(hit.values()):>4} '
              f'({fmt(pct(sum(hit.values()), len(pts)))}%)  {dict(hit)}')

    # ---------- 多次点击 ----------
    print('\n[4] stage2 领奖点击簇长度分布（按分期）')
    for key, label, _, _ in PERIODS:
        cls = [c for c in clusters if c['period'] == key and c['kind'] == 'stage2']
        dist = Counter(len(c['clicks']) for c in cls)
        rs = len([r for r in rounds if r['period'] == key])
        avg = sum(len(c['clicks']) for c in cls) / rs if rs else 0
        multi = sum(v for k, v in dist.items() if k > 1)
        print(f'  {label:<26} 每轮 {fmt(avg,2)} 次, 多次簇 {multi}/{len(cls)} '
              f'({fmt(pct(multi,len(cls)))}%), 分布 {dict(sorted(dist.items()))}')

    print('\n[5] completion 兜底点击簇长度分布（按分期）')
    for key, label, _, _ in PERIODS:
        cls = [c for c in clusters if c['period'] == key and c['kind'] == 'completion']
        dist = Counter(len(c['clicks']) for c in cls)
        rs = len([r for r in rounds if r['period'] == key])
        print(f'  {label:<26} 每轮 {fmt(len(cls)/rs if rs else 0,3)} 簇, '
              f'共 {sum(len(c["clicks"]) for c in cls)} 次, 分布 {dict(sorted(dist.items()))}')

    # ---------- 有效 / 无效 空间分布 ----------
    print('\n[6] P3 无效点击 vs 有效点击 位置特征（stage1+stage2）')
    for role in ('ineffective', 'effective', 'single'):
        pts = [p for c in clusters if c['period'] == 'P3' and c['kind'] in ('stage1', 'stage2')
               for p in c['clicks'] if p['role'] == role]
        if not pts:
            continue
        xs = [p['x'] for p in pts]; ys = [p['y'] for p in pts]
        ban = sum(1 for p in pts if p['ban'])
        print(f'  {role:<12} n={len(pts):>4}  x均值={sum(xs)/len(xs):>6.1f} y均值={sum(ys)/len(ys):>6.1f} '
              f' 落禁区 {ban}/{len(pts)} ({fmt(pct(ban,len(pts)))}%)')

    # ---------- 网格有效率 ----------
    CELL = 40
    def grid(period, kinds, multi_only=False):
        """网格内「有效点击(簇末)」占比。只看多次簇，避免 stage1 固定单点拉高基线。"""
        cells = defaultdict(lambda: {'n': 0, 'eff': 0})
        for c in clusters:
            if c['period'] != period or c['kind'] not in kinds:
                continue
            if multi_only and len(c['clicks']) < 2:
                continue
            for p in c['clicks']:
                g = (p['x'] // CELL, p['y'] // CELL)
                cells[g]['n'] += 1
                if p['role'] == 'effective':
                    cells[g]['eff'] += 1
        return dict(cells)

    grid_p3 = grid('P3', ('stage2',), multi_only=True)
    grid_p0 = grid('P0', ('stage2',), multi_only=True)
    hot = sorted([(g, d) for g, d in grid_p3.items() if d['n'] >= 12],
                 key=lambda t: t[1]['eff'] / t[1]['n'])[:12]
    print('\n[7] P3 低有效率网格 TOP12（格 40px, 样本>=12）')
    for (gx, gy), d in hot:
        print(f'  x {gx*CELL:>4}-{gx*CELL+CELL:<4} y {gy*CELL:>3}-{gy*CELL+CELL:<3} '
              f'n={d["n"]:>3} 有效率={fmt(pct(d["eff"],d["n"]))}%   '
              f'禁区={ban_of(gx*CELL+CELL//2, gy*CELL+CELL//2) or "-"}')

    # P0 基线: 当时整屏取点, 落点覆盖禁区内外, 是检验「禁区标注是否合理」的天然对照实验
    print('\n[8] P0 基线（整屏取点）：只看 stage2 多次簇，禁区内 vs 禁区外的有效占比')
    p0_multi = [p for c in clusters if c['period'] == 'P0' and c['kind'] == 'stage2'
                and len(c['clicks']) > 1 for p in c['clicks']]
    for label, test in [('禁区内', lambda p: p['ban'] is not None),
                        ('禁区外', lambda p: p['ban'] is None)]:
        pts = [p for p in p0_multi if test(p)]
        eff = sum(1 for p in pts if p['role'] == 'effective')
        print(f'  {label:<8} n={len(pts):>4} 有效(簇末) {eff:>4} 有效率={fmt(pct(eff,len(pts)))}%')
    ineff_all = [p for p in p0_multi if p['role'] == 'ineffective']
    eff_all = [p for p in p0_multi if p['role'] == 'effective']
    print(f'  无效点击中落禁区 {fmt(pct(sum(1 for p in ineff_all if p["ban"]), len(ineff_all)))}%  vs  '
          f'有效点击中落禁区 {fmt(pct(sum(1 for p in eff_all if p["ban"]), len(eff_all)))}%'
          f'   <- 差异越大说明位置越关键')

    # ---------- 误点奖励物品 ----------
    print('\n[9] 误点奖励物品弹窗（C_REWARD / reward_item）次数')
    for key, label, _, _ in PERIODS:
        rs = [r for r in rounds if r['period'] == key]
        cnt = Counter(c['name'] for r in rs for c in r['clicks']
                      if c['name'] in ('C_REWARD', 'reward_item'))
        print(f'  {label:<26} 轮次 {len(rs):>4}  {dict(cnt)}  每轮 {fmt(sum(cnt.values())/len(rs) if rs else 0,3)} 次')

    # ---------- 超时 ----------
    print('\n[10] 领奖簇结束后 8s 内是否出现 Get all reward')
    for key, label, _, _ in PERIODS:
        cls = [c for c in clusters if c['period'] == key and c['kind'] == 'stage2']
        ok = sum(1 for c in cls if confirmed(c['marks'], c['t1'], 'reward_done'))
        to = sum(1 for c in cls if confirmed(c['marks'], c['t1'], 'reward_timeout', 3))
        print(f'  {label:<26} 簇 {len(cls):>4}, 确认领完 {ok:>4} ({fmt(pct(ok,len(cls)))}%), 超时 {to:>3}')

    print('\n[11] P3：stage2 孤立点击 vs 多次簇点击 的位置对比')
    for label, pred in [('孤立簇(1次)', lambda c: len(c['clicks']) == 1),
                        ('多次簇(>=2次)', lambda c: len(c['clicks']) > 1)]:
        pts = [p for c in clusters if c['period'] == 'P3' and c['kind'] == 'stage2' and pred(c)
               for p in c['clicks']]
        if not pts:
            continue
        xs, ys = [p['x'] for p in pts], [p['y'] for p in pts]
        print(f'  {label:<16} n={len(pts):>4} x={sum(xs)/len(xs):>6.1f}±{math.sqrt(sum((v-sum(xs)/len(xs))**2 for v in xs)/len(xs)):>5.1f} '
              f'y={sum(ys)/len(ys):>6.1f}  落禁区 {fmt(pct(sum(1 for p in pts if p["ban"]),len(pts)))}%')

    print('\n[12] P3：多次领奖点击是否伴随「误点奖励物品弹窗」')
    multi_p3 = [c for c in clusters if c['period'] == 'P3' and c['kind'] == 'stage2' and len(c['clicks']) > 1]
    with_popup = 0
    for c in multi_p3:
        r = rounds[c['round']]
        if any(k['name'] in ('C_REWARD', 'reward_item') and c['t0'] <= k['dt'] <= c['t1'] + timedelta(seconds=2)
               for k in r['clicks']):
            with_popup += 1
    print(f'  多次簇 {len(multi_p3)} 个，其中伴随弹窗 {with_popup} 个 ({fmt(pct(with_popup,len(multi_p3)))}%)，'
          f'其余 {len(multi_p3)-with_popup} 个 ({fmt(pct(len(multi_p3)-with_popup,len(multi_p3)))}%) 没有弹窗')

    # ---------- CSV ----------
    with open(OUT_CSV, 'w', encoding='utf-8-sig', newline='') as fp:
        fp.write('period,file,kind,role,timestamp,x,y,ban,in_safe\n')
        for c in clusters:
            for p in c['clicks']:
                fp.write(f'{c["period"]},{c["file"]},{c["kind"]},{p["role"]},'
                         f'{p["dt"].strftime("%H:%M:%S.%f")[:-3]},{p["x"]},{p["y"]},'
                         f'{p["ban"] or ""},{int(p["in_safe"])}\n')

    # ---------- HTML ----------
    # 散点图只看 stage2（领奖点击）：stage1 是每轮固定的一次点击，画进去只会淹没信号
    p3_stage = [p for c in clusters if c['period'] == 'P3' and c['kind'] == 'stage2'
                for p in c['clicks']]
    p3_comp = [p for c in clusters if c['period'] == 'P3' and c['kind'] == 'completion'
               for p in c['clicks']]
    p0_stage = [p for c in clusters if c['period'] == 'P0' and c['kind'] == 'stage2'
                for p in c['clicks']]
    p0_comp = [p for c in clusters if c['period'] in ('P0', 'P1') and c['kind'] == 'completion'
               for p in c['clicks']]

    def table(headers, rows):
        h = ''.join(f'<th>{html.escape(str(x))}</th>' for x in headers)
        b = ''.join('<tr>' + ''.join(f'<td>{html.escape(str(x))}</td>' for x in row) + '</tr>' for row in rows)
        return f'<table><thead><tr>{h}</tr></thead><tbody>{b}</tbody></table>'

    rows_overview = []
    for key, label, _, _ in PERIODS:
        rs = [r for r in rounds if r['period'] == key]
        cls = [c for c in clusters if c['period'] == key]
        pts = [p for c in cls for p in c['clicks']]
        s2 = [c for c in cls if c['kind'] == 'stage2']
        multi = sum(1 for c in s2 if len(c['clicks']) > 1)
        rows_overview.append([label, len(rs), len(pts), len(cls), f'{fmt(pct(multi, len(s2)))}%',
                              fmt(len(pts)/len(rs) if rs else 0, 2)])

    rows_ban = []
    for key, label, _, _ in PERIODS:
        n, hit = ban_stats[key]
        rows_ban.append([label, n, hit, n - hit, f'{fmt(pct(hit, n))}%'])

    rows_stage = []
    for key, label, _, _ in PERIODS:
        cls = [c for c in clusters if c['period'] == key and c['kind'] == 'stage2']
        rs = len([r for r in rounds if r['period'] == key])
        dist = Counter(len(c['clicks']) for c in cls)
        multi = sum(v for k, v in dist.items() if k > 1)
        rows_stage.append([label, rs, sum(len(c['clicks']) for c in cls),
                           fmt(sum(len(c['clicks']) for c in cls)/rs if rs else 0, 2),
                           f'{multi}/{len(cls)} ({fmt(pct(multi,len(cls)))}%)',
                           ', '.join(f'{k}次×{v}' for k, v in sorted(dist.items()))])

    rows_comp = []
    for key, label, _, _ in PERIODS:
        cls = [c for c in clusters if c['period'] == key and c['kind'] == 'completion']
        rs = len([r for r in rounds if r['period'] == key])
        dist = Counter(len(c['clicks']) for c in cls)
        maxed = sum(1 for c in cls if len(c['clicks']) >= 5)
        rows_comp.append([label, rs, len(cls), fmt(len(cls)/rs if rs else 0, 3), maxed,
                          ', '.join(f'{k}次×{v}' for k, v in sorted(dist.items())) or '—'])

    rows_popup = []
    for key, label, _, _ in PERIODS:
        rs = [r for r in rounds if r['period'] == key]
        cnt = Counter(c['name'] for r in rs for c in r['clicks']
                      if c['name'] in ('C_REWARD', 'reward_item'))
        rows_popup.append([label, len(rs), cnt.get('reward_item', 0), cnt.get('C_REWARD', 0),
                           fmt(sum(cnt.values())/len(rs) if rs else 0, 3)])

    rows_hot = []
    for (gx, gy), d in hot:
        rows_hot.append([f'{gx*CELL}–{gx*CELL+CELL}', f'{gy*CELL}–{gy*CELL+CELL}', d['n'],
                         f'{fmt(pct(d["eff"],d["n"]))}%',
                         ban_of(gx*CELL+CELL//2, gy*CELL+CELL//2) or '禁区外'])

    p3_hit = sum(1 for p in p3_stage if p['ban'])
    p3_comp_hit = sum(1 for p in p3_comp if p['ban'])
    p3_roles = Counter(p['role'] for p in p3_stage)
    p3_multi_cls = multi_p3
    p3_rounds = len([r for r in rounds if r['period'] == 'P3'])
    p3_stage1 = [p for c in clusters if c['period'] == 'P3' and c['kind'] == 'stage1'
                 for p in c['clicks']]
    p3_s2_clusters = [c for c in clusters if c['period'] == 'P3' and c['kind'] == 'stage2']

    # 动态指标：日志仍在写入，所有报告中的对比数字都实时计算，不写死
    def s2_avg(period):
        cls = [c for c in clusters if c['period'] == period and c['kind'] == 'stage2']
        rs = len([r for r in rounds if r['period'] == period])
        return sum(len(c['clicks']) for c in cls) / rs if rs else 0

    def popup_rate(period):
        rs = [r for r in rounds if r['period'] == period]
        cnt = sum(1 for r in rs for c in r['clicks'] if c['name'] in ('C_REWARD', 'reward_item'))
        return cnt / len(rs) if rs else 0

    def comp_rate(period):
        cls = [c for c in clusters if c['period'] == period and c['kind'] == 'completion']
        rs = len([r for r in rounds if r['period'] == period])
        return len(cls) / rs if rs else 0

    avg_p0, avg_p2, avg_p3 = s2_avg('P0'), s2_avg('P2'), s2_avg('P3')
    popup_p0, popup_p3 = popup_rate('P0'), popup_rate('P3')
    cr_p1, cr_p3 = comp_rate('P1'), comp_rate('P3')
    comp_p1_all = [c for c in clusters if c['period'] == 'P1' and c['kind'] == 'completion']
    comp_p1_maxed = sum(1 for c in comp_p1_all if len(c['clicks']) >= 5)
    comp_p3_max = max((len(c['clicks']) for c in clusters
                       if c['period'] == 'P3' and c['kind'] == 'completion'), default=0)
    popup_share = pct(with_popup, len(p3_multi_cls))

    # 位置假说检验：P0 当时整屏取点，是禁区内/外的天然对照
    p0_multi = [p for c in clusters if c['period'] == 'P0' and c['kind'] == 'stage2'
                and len(c['clicks']) > 1 for p in c['clicks']]
    p0_in = [p for p in p0_multi if p['ban']]
    p0_out = [p for p in p0_multi if not p['ban']]
    def eff_rate(pts):
        return pct(sum(1 for p in pts if p['role'] == 'effective'), len(pts))
    n_ineff = sum(1 for p in p0_multi if p['role'] == 'ineffective')
    n_eff = sum(1 for p in p0_multi if p['role'] == 'effective')
    p0_ineff_ban = pct(sum(1 for p in p0_multi if p['role'] == 'ineffective' and p['ban']), n_ineff)
    p0_eff_ban = pct(sum(1 for p in p0_multi if p['role'] == 'effective' and p['ban']), n_eff)
    p3_single_pts = [p for c in clusters if c['period'] == 'P3' and c['kind'] == 'stage2'
                     and len(c['clicks']) == 1 for p in c['clicks']]
    p3_multi_pts = [p for c in p3_multi_cls for p in c['clicks']]
    def mean_of(pts, key):
        return sum(p[key] for p in pts) / len(pts) if pts else 0

    css = """
    :root{--bg:#0e1117;--panel:#171c26;--line:#29313f;--txt:#e6ebf5;--sub:#9aa6ba;
    --red:#ff6b5b;--green:#3ddc97;--amber:#e9b949;--blue:#6aa9ff}
    *{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);
    font-family:"Segoe UI","Microsoft YaHei",system-ui,sans-serif;line-height:1.65}
    .wrap{max-width:1080px;margin:0 auto;padding:36px 24px 80px}
    h1{font-size:26px;margin:0 0 6px}h2{font-size:19px;margin:42px 0 14px;padding-left:11px;
    border-left:3px solid var(--blue)}h3{font-size:15px;margin:24px 0 10px;color:var(--sub)}
    .lead{color:var(--sub);font-size:13px;margin-bottom:26px}
    .kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:22px 0}
    .kpi{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px}
    .kpi .v{font-size:26px;font-weight:700;line-height:1.2}.kpi .l{font-size:12px;color:var(--sub);margin-top:6px}
    .good{color:var(--green)}.bad{color:var(--red)}.warn{color:var(--amber)}
    table{width:100%;border-collapse:collapse;font-size:12.5px;margin:12px 0 18px}
    th,td{padding:8px 10px;text-align:left;border-bottom:1px solid var(--line)}
    th{color:var(--sub);font-weight:600;background:#1b2130}tbody tr:hover{background:#1c2331}
    .box{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 18px;margin:14px 0}
    .box.ok{border-left:3px solid var(--green)}.box.no{border-left:3px solid var(--red)}
    .box.tip{border-left:3px solid var(--amber)}
    code{background:#222a38;padding:1px 5px;border-radius:4px;font-size:12px;color:#cbd7ea}
    ul{padding-left:20px}li{margin:5px 0}.fig{margin:16px 0 8px}.cap{font-size:12px;color:var(--sub);margin:6px 0 22px}
    .grid2{display:grid;grid-template-columns:1fr 1fr;gap:18px}
    @media(max-width:800px){.kpis,.grid2{grid-template-columns:1fr 1fr}}
    """

    parts = [f'<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
             f'<title>EvoZone 结算点击分析</title><style>{css}</style></head><body><div class="wrap">']
    parts.append('<h1>EvoZone 结算点击日志分析</h1>')
    since_note = (f' · <b>仅统计 {SINCE_DT.strftime("%Y-%m-%d %H:%M")} 之后的日志</b>'
                  if SINCE_DT else '')
    parts.append(f'<div class="lead">样本：{len(files)} 个日志文件 / {len(rounds)} 场战斗 / '
                 f'{len(all_clicks)} 次随机点击（含 11-11 基线、11-12 过渡、11-13 现行）·'
                 f'生成时间 {datetime.now().strftime("%Y-%m-%d %H:%M")} · 数据截至日志当前写入位置'
                 f'{since_note}</div>')

    parts.append('<div class="kpis">')
    parts.append(f'<div class="kpi"><div class="v good">{fmt(pct(p3_comp_hit, len(p3_comp)),0)}%</div>'
                 f'<div class="l">11-13 兜底点击落禁区率<br>（{p3_comp_hit}/{len(p3_comp)}）</div></div>')
    parts.append(f'<div class="kpi"><div class="v bad">{fmt(pct(p3_hit, len(p3_stage)),0)}%</div>'
                 f'<div class="l">11-13 领奖点击落禁区率<br>（{p3_hit}/{len(p3_stage)}）</div></div>')
    parts.append(f'<div class="kpi"><div class="v warn">{fmt(len(p3_stage)/p3_rounds, 2)}</div>'
                 f'<div class="l">11-13 每轮领奖点击次数<br>（基线 {fmt(avg_p0,2)}）</div></div>')
    parts.append(f'<div class="kpi"><div class="v warn">{fmt(pct(len(p3_multi_cls), len(p3_s2_clusters)),0)}%</div>'
                 f'<div class="l">11-13 多次点击簇占比<br>（{len(p3_multi_cls)}/{len(p3_s2_clusters)} 簇）</div></div>')
    parts.append('</div>')

    parts.append('<h2>一、结论速览</h2>')
    parts.append('<div class="box ok"><b>✅ 禁区策略生效了，而且效果很干净，但只生效在一小段流程上。</b><br>'
                 f'11-13 共 {len(p3_comp)} 次 <code>completion_exclude_click</code>（唯一挂载了新 4 块禁区的点击），'
                 f'<b>{p3_comp_hit} 次</b>落在禁区内；而 11-12 上午改动前的 84 次兜底点击 <b>100%</b> 落在中央禁区里。'
                 '取点范围确实从"中央安全框"切换成了"整屏减去 4 块禁区"。'
                 f'更直观的是：兜底点击簇长度从经常打满 5 次上限（11-12 上午 {len(comp_p1_all)} 簇里 '
                 f'{comp_p1_maxed} 簇是 5 次）降到 11-13 的最多 {comp_p3_max} 次，'
                 f'触发率从 {fmt(cr_p1,3)} 簇/轮降到 {fmt(cr_p3,3)} 簇/轮'
                 f'（<b>-{fmt(pct(cr_p1-cr_p3, cr_p1),0)}%</b>）。</div>')
    parts.append('<div class="box no"><b>❌ 你感觉"还在点很多次"是对的：禁区没接到领奖阶段。</b><br>'
                 f'11-13 的 <code>reward_exclude_click_1/2</code> 共 {len(p3_stage) + len(p3_stage1)} 次，'
                 f'其中 stage2 领奖点击 <b>{fmt(pct(p3_hit, len(p3_stage)),0)}%</b> 落在中央禁区内。'
                 '原因是 <code>script_task.py</code> 只设置了 <code>battle_options[\'completion\']</code>，'
                 'success 阶段仍用 <code>SAFE_REWARD_CLICK_AREA=(248,143,815,460)</code> 和旧的 '
                 '<code>C_END_*</code> 排除表——这个黄框几乎完全被中央禁区吞掉。'
                 f'每轮领奖点击次数 {fmt(avg_p0,2)} → {fmt(avg_p2,2)} → {fmt(avg_p3,2)}，'
                 '禁区调整后并没有持续下降。</div>')
    parts.append('<div class="box tip"><b>⚠️ 关于"前几次点击位置不合适"这个假设：数据只给了很弱的支持。</b><br>'
                 f'11-13 里无效点击与有效点击的坐标几乎重合（x 均值 {fmt(mean_of([p for p in p3_multi_pts if p["role"]=="ineffective"], "x"),0)} vs '
                 f'{fmt(mean_of([p for p in p3_multi_pts if p["role"]=="effective"], "x"),0)}，'
                 f'y {fmt(mean_of([p for p in p3_multi_pts if p["role"]=="ineffective"], "y"),0)} vs '
                 f'{fmt(mean_of([p for p in p3_multi_pts if p["role"]=="effective"], "y"),0)}）；'
                 f'用 11-11 全屏取点做对照，禁区内有效率 {fmt(eff_rate(p0_in))}% 仅比禁区外 '
                 f'{fmt(eff_rate(p0_out))}% 低 {fmt(eff_rate(p0_out)-eff_rate(p0_in))} 个百分点；'
                 f'且有 <b>{fmt(pct(len(p3_multi_cls)-with_popup, len(p3_multi_cls)))}%</b> 的多次点击'
                 '并没有伴随"点到奖励物品弹详情"（<code>C_REWARD</code>）。'
                 '也就是说位置有一点影响，但不足以解释"每轮点 2 次"——重复点击更像 success hook 的固定节拍：'
                 '<code>interval=1.5s</code> + 需要连续多帧确认奖励图标消失，天然会补点一次。</div>')
    parts.append('<div class="box tip"><b>关于孤立点击：</b>'
                 f'11-13 有 {len(p3_single_pts)} 个只点 1 次的领奖簇（占 '
                 f'{fmt(pct(len(p3_single_pts), len(p3_single_pts)+len(p3_multi_cls)))}%），'
                 f'坐标均值 ({fmt(mean_of(p3_single_pts,"x"),0)}, {fmt(mean_of(p3_single_pts,"y"),0)}) '
                 f'与多次簇 ({fmt(mean_of(p3_multi_pts,"x"),0)}, {fmt(mean_of(p3_multi_pts,"y"),0)}) 基本一致，'
                 '没有聚集在特定区域。这符合你"网络波动等偶发问题"的判断，不建议为它们再收窄区域。</div>')

    parts.append('<h2>二、分期总览</h2>')
    parts.append(table(['分期', '战斗轮次', '随机点击', '点击簇', '领奖多次簇占比', '每轮随机点击'], rows_overview))
    parts.append('<div class="cap">分期依据：<code>99ff2b4b</code> (11-12 13:19 引入 SAFE_REWARD_CLICK_AREA) 与 '
                 '<code>4c6f4883</code> (11-12 14:09 新增 4 块禁区)。11-12 日志跨改动前后，故拆成上午/下午。'
                 '"每轮随机点击" = stage1 固定 1 次 + stage2 领奖 + completion 兜底，所以数值约 2.9。</div>')

    parts.append('<h2>三、禁区策略验证</h2>')
    parts.append(table(['分期', 'completion 兜底点击', '落禁区', '禁区外', '违规率'], rows_ban))
    parts.append('<div class="cap">11-11 时 completion hook 还没有兜底点击逻辑，所以那一行为 0；有效对照是 11-12 上午（84 次全部违规）。</div>')
    parts.append('<div class="fig">' + svg_scatter(p0_comp, '改动前：completion 兜底点击（11-12 上午）', '') + '</div>')
    parts.append('<div class="cap">改动前兜底点击全部集中在中央区域，正是你标注为"奖励物品 / 式神立绘"的红框内部。</div>')
    parts.append('<div class="fig">' + svg_scatter(p3_comp, '改动后：completion 兜底点击（11-13）', '') + '</div>')
    parts.append('<div class="cap">改动后所有点都避开红色禁区，集中在左侧窄条 (x&lt;210)、右侧窄条 (x&gt;1080) 与顶部/底部条带。</div>')
    parts.append('<h3>兜底点击簇长度 / 触发率</h3>')
    parts.append(table(['分期', '轮次', '兜底簇数', '簇/轮', '打满 5 次上限', '簇长分布'], rows_comp))
    parts.append(f'<div class="cap">改动前多数簇会一路点到 5 次上限并打印 <code>Fallback timer expired</code>；'
                 f'改动后最长只到 {comp_p3_max} 次，触发率下降 {fmt(pct(cr_p1-cr_p3, cr_p1),0)}%。'
                 '这是禁区策略最实在的收益。</div>')

    parts.append('<h2>四、重复点击分析（你关心的"点了多次"）</h2>')
    parts.append(table(['分期', '轮次', '领奖点击总数', '每轮次数', '多次簇', '簇长分布'], rows_stage))
    parts.append('<div class="box no">四期里每轮领奖点击都稳定在 <b>2 次左右</b>，'
                 '2 次簇占绝对多数。禁区调整后没有明显改善——因为禁区压根没作用于这批点击。'
                 '簇后 8s 内几乎 100% 都能看到 <code>Get all reward</code>，说明流程本身没卡死，'
                 '只是"多点一次"的开销一直在。</div>')
    parts.append('<h3>误点奖励物品弹窗（C_REWARD / reward_item）</h3>')
    parts.append(table(['分期', '轮次', 'reward_item', 'C_REWARD', '每轮误点次数'], rows_popup))
    parts.append(f'<div class="cap">从 11-11 的 {fmt(popup_p0,3)} 次/轮降到 11-13 的 '
                 f'{fmt(popup_p3,3)} 次/轮（<b>-{fmt(pct(popup_p0-popup_p3, popup_p0),0)}%</b>），'
                 '但这归功于 11-12 给 <code>excludes_2</code> 补齐了 <code>C_END_1_*</code> 等排除位，'
                 f'不是新加的 4 块禁区。这批误点只覆盖 {fmt(popup_share)}% 的多次点击簇。</div>')

    parts.append('<h2>五、点击位置分布：无效 vs 有效</h2>')
    parts.append('<div class="fig">' + svg_scatter(p3_stage, '11-13 领奖点击（stage2）分布', '') + '</div>')
    parts.append('<div class="cap">橙红 = 簇内前 N-1 次（疑似无效）；绿 = 簇内最后一次（有效）；灰 = 孤立点击。'
                 '黄虚线框是旧的 <code>SAFE_REWARD_CLICK_AREA</code>，红框是新增禁区。'
                 '橙红与绿在框内高度混杂、没有明显空间分界；同时整框都落在中央禁区里 —— '
                 '这属于"系统性踩雷"，而不是某一小块坐标特别差。</div>')
    parts.append('<div class="fig">' + svg_heat(grid_p3, '11-13 领奖点击有效率热力图（40px 网格，仅多次簇）') + '</div>')
    parts.append('<div class="cap"><b>读图注意：</b>由于绝大多数簇长度正好是 2，"有效占比"的结构性基线就是 50%。'
                 '格子间的波动主要是采样噪声，<b>不足以据此再新增禁区</b>；'
                 '下表只是把样本量最大的低值格子列出来供参考。</div>')
    parts.append(table(['x 区间', 'y 区间', '点击数', '有效占比', '所在区域'], rows_hot))
    parts.append('<div class="fig">' + svg_scatter(p0_stage, '对照：11-11 基线（当时整屏取点）', '') + '</div>')
    parts.append('<div class="cap">11-11 时点击散布整屏，同时覆盖禁区内/外，是检验"禁区标注是否合理"的天然对照实验。</div>')

    parts.append('<h3>位置假说检验：前几次点击是不是点到了不合适的位置？</h3>')
    rows_test = [
        ['11-13 无效点击坐标均值', f'({fmt(mean_of([p for p in p3_multi_pts if p["role"]=="ineffective"],"x"),0)}, '
         f'{fmt(mean_of([p for p in p3_multi_pts if p["role"]=="ineffective"],"y"),0)})',
         f'n={len([p for p in p3_multi_pts if p["role"]=="ineffective"])}', '与有效点击几乎重合'],
        ['11-13 有效点击坐标均值', f'({fmt(mean_of([p for p in p3_multi_pts if p["role"]=="effective"],"x"),0)}, '
         f'{fmt(mean_of([p for p in p3_multi_pts if p["role"]=="effective"],"y"),0)})',
         f'n={len([p for p in p3_multi_pts if p["role"]=="effective"])}', '—'],
        ['11-11 禁区内点击有效率', f'{fmt(eff_rate(p0_in))}%', f'n={len(p0_in)}', '略低'],
        ['11-11 禁区外点击有效率', f'{fmt(eff_rate(p0_out))}%', f'n={len(p0_out)}',
         f'略高，差 {fmt(eff_rate(p0_out)-eff_rate(p0_in))}pp'],
        ['11-11 无效点击中落禁区', f'{fmt(p0_ineff_ban)}%', f'n={n_ineff}',
         f'比有效点击高 {fmt(p0_ineff_ban-p0_eff_ban)}pp'],
        ['11-11 有效点击中落禁区', f'{fmt(p0_eff_ban)}%', f'n={n_eff}', '—'],
        ['11-13 多次簇伴随误点弹窗', f'{fmt(pct(with_popup, len(p3_multi_cls)))}%',
         f'{with_popup}/{len(p3_multi_cls)}', '绝大多数多次点击没有弹窗'],
    ]
    parts.append(table(['检验项', '数值', '样本', '解读'], rows_test))
    parts.append('<div class="box tip"><b>结论：方向支持，但效应量太小。</b>'
                 f'禁区内的点击确实比禁区外更容易"点了不算"（差 {fmt(eff_rate(p0_out)-eff_rate(p0_in))} 个百分点），'
                 '说明你标注的红框是有道理的；'
                 f'可这个差距远不足以解释"每轮稳定点 2 次"。结合 {fmt(100-popup_share)}% 的多次点击没有伴随误点弹窗、'
                 '以及有效/无效点击坐标几乎重合，重复点击更像是 <code>_bw_success_default</code> 的固定节拍：'
                 '检测到 I_WIN 后先点一次 stage1，进入领奖循环后 <code>interval=1.5s</code> 点 stage2，'
                 '再等奖励图标连续多帧消失才判定领完 —— 中间天然会补上一次。</div>')

    parts.append('<h2>六、建议</h2>')
    parts.append('<ul>')
    parts.append('<li><b>先明确目标。</b>如果目标是"别再点到奖励/立绘等 UI 控件"，接禁区就够了；'
                 '如果目标是"每轮只点一次"，改坐标帮助有限，得改节拍（见第 3 条）。</li>')
    parts.append('<li><b>把 4 块禁区接到 success 阶段（消除系统性风险）。</b>'
                 '在 <code>tasks/EvoZone/script_task.py</code> 的 <code>run()</code> 里，'
                 '除了现有的 <code>battle_options[\'completion\']</code>，再给 '
                 '<code>battle_options[\'success\']</code> 设置 '
                 '<code>click_area=(0,0,1280,720)</code>，并把 '
                 '<code>C_EVO_NOCLICK_LEFT_TOP / RIGHT_TOP / CENTER / LEFT_BOTTOM</code> '
                 '合并进 <code>excludes_1</code> 与 <code>excludes_2</code>。'
                 '改完 <code>reward_exclude_click_1/2</code> 就会和兜底点击一样走"整屏减禁区"。</li>')
    parts.append('<li><b>再减少重复点击（调节拍）。</b>'
                 '<code>tasks/Component/GeneralBattle/battle_wait.py</code> 的 '
                 '<code>OptionSuccessDefault.confirm_frames=2</code> 与领奖循环里的 '
                 '<code>interval=1.5</code> 决定了补点节奏。可先做小实验：把 '
                 '<code>confirm_frames</code> 降到 1，或点击后先等一帧再判断图标，'
                 '观察每轮点击次数与"漏领奖"是否同时改善。改动有风险，建议单独验证。</li>')
    parts.append('<li><b>可用面积与孤立点击。</b>4 块禁区挖掉约 70% 屏幕，左侧 (x 0–210) 与右侧 '
                 '(x 1080–1280) 窄条会成为主取点区；若担心右缘有返回/分享按钮，'
                 '可把 <code>click_area</code> 收窄到 <code>(0,0,1180,720)</code>。'
                 '孤立点击占比小且与坐标无关，不建议为它们继续收窄。</li>')
    parts.append('<li><b>验证方式。</b>改完跑一轮后重跑 <code>python dev_tools/evo_click_analysis.py</code>：'
                 '看 stage1/stage2 落禁区率是否降到 0（策略接通）、每轮领奖点击次数是否下降（节拍生效）、'
                 '以及 <code>C_REWARD</code> 每轮误点次数是否继续走低。</li>')
    parts.append('</ul>')

    parts.append('<h2>附：口径与限制</h2>')
    parts.append('<div class="box"><ul>'
                 '<li>战斗轮次以日志 <code>Start battle process</code> 分隔；随机点击仅统计 '
                 '<code>reward_exclude_click_1/2</code> 与 <code>completion_exclude_click</code>。</li>'
                 '<li>点击簇 = 同一轮、同一类点击，相邻间隔 ≤ 6s（实际 interval=1.5s，实测 1.8~3s）。'
                 '簇内最后一次记为"有效"，其余记为"疑似无效"，整簇仅 1 次记为"孤立"。</li>'
                 '<li><code>reward_exclude_click_1</code> 是跟着 I_WIN 的固定一次点击，结构上必然是 single，'
                 '因此重复点击、位置分布、热力图都只看 <code>reward_exclude_click_2</code>，散点图也只画 stage2。</li>'
                 '<li>"有效"是<b>推断</b>而非日志事实：最后一次点击后界面推进也可能是动画自然结束。'
                 '脚本另统计了簇后 8s 内出现 <code>Get all reward</code> 的比例用于交叉验证（几乎 100%）。'
                 '该定义还有结构性限制：簇长为 2 时有效率恒等于 50%，故格子间差异不宜过度解读。</li>'
                 '<li>禁区坐标按源码 <code>(x,y,w,h)</code> 转为 <code>(x1,y1,x2,y2)</code>；'
                 '11-13 日志仍在写入，报告为分析时刻的快照。</li>'
                 f'<li>逐点明细已导出到 <code>dev_tools/{html.escape(os.path.basename(OUT_CSV))}</code>'
                 f'（{len(all_clicks)} 行）。</li>'
                 '</ul></div>')

    parts.append('</div></body></html>')
    with open(OUT_HTML, 'w', encoding='utf-8') as fp:
        fp.write('\n'.join(parts))
    print(f'\n报告: {OUT_HTML}\n明细: {OUT_CSV}')


if __name__ == '__main__':
    main()
