"""기간별(주·월·분기) 리포트 생성.

일별 파일(`data/{date}.json`)과 3년 일봉(`data/history/{code}.json`), 지수·환율
(`data/index_history.json`), 주 마감 뉴스 캐시(`data/period_news_cache.json`)만 읽어서
`data/periods/{weekly,monthly,quarterly}.json` 과 `data/periods/index.json` 을 만든다.

원칙
- 일별 뷰의 파일은 건드리지 않는다. 필요한 지표·재료는 읽은 뒤 여기서 다시 계산한다.
  (예전 일별 파일에는 P0 지표·today_materials 가 없어서, 히스토리와 뉴스 제목으로 복원한다.)
- 지표는 그 날짜까지만 쓴다(`compute_history_metrics(as_of=...)`) — 미래 데이터가 새지 않는다.
- D+1~D+5 성적은 `data/history/{code}.json` 의 그 뒤 일봉으로 실제 계산한다. 봉이 모자라면
  0건은 '진행 중(pending)', 1~4건은 '미확정(partial)'으로 남기고 승률·평균에서 뺀다.

usage (직접 실행은 backfill_periods.py 를 쓴다)
  import periods; periods.rebuild_recent('20261211')   # 매일 실행: 최근 주·월·분기만
  periods.rebuild_all()                                 # 전체 백필
"""
import json
import os
from datetime import datetime, timedelta

import holidays

import stock_tracker as st

DATA_DIR = 'data'
PERIOD_DIR = os.path.join(DATA_DIR, 'periods')
INDEX_HISTORY = os.path.join(DATA_DIR, 'index_history.json')
NEWS_CACHE = os.path.join(DATA_DIR, 'period_news_cache.json')

INDEX_NAMES = ('코스피', '코스닥', '원/달러')
INDEX_SYMBOLS = {'코스피': 'KS11', '코스닥': 'KQ11', '원/달러': 'USD/KRW'}

# 성적표·랭킹에서 한 화면에 들어가는 양만 남긴다.
WEEK_REPEATS_MAX = 24
WEEK_CANDLES_MAX = 24
WEEK_MATERIALS_MAX = 8
MONTH_MOVERS_MAX = 15
MONTH_TOP_MAX = 10
TRAIT_TOP = 15
FOLLOW_DAYS = 5

# 분기 적중률을 재는 지표. (키, 라벨, 판정 함수)
INDICATORS = [
    ('candle150', '150억봉', lambda m: bool(m.get('is_150b'))),
    ('candle500', '500억봉', lambda m: bool(m.get('is_500b'))),
    ('cross224', '224일선 돌파', lambda m: m.get('cross224_d') == 0),
    ('cross100', '100일선 돌파', lambda m: m.get('cross100_d') == 0),
    ('stage4', '정배열 4단계+', lambda m: (m.get('trend_stage') or 0) >= 4),
    ('geogam', '거감음봉', lambda m: m.get('geogam_d') == 0),
    ('rsi30', 'RSI 30 이하', lambda m: (m.get('rsi14') is not None and m['rsi14'] <= 30)),
]
SIGNAL_DEDUPE_DAYS = 4      # 같은 종목·같은 지표가 연달아 뜨면 한 번만 센다


# ── 작은 도우미 ─────────────────────────────────────────────────────────────
def _read_json(path, default=None):
    if not os.path.exists(path):
        return default
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(st._json_safe(payload), f, ensure_ascii=False, separators=(',', ':'),
                  allow_nan=False)


def _pct(new, old):
    if new is None or old in (None, 0):
        return None
    return round((float(new) - float(old)) / float(old) * 100, 2)


def _date(s):
    return datetime.strptime(str(s), '%Y%m%d').date()


def _dash(s):
    return f"{str(s)[:4]}-{str(s)[4:6]}-{str(s)[6:8]}"


def _short(stamp):
    return f"{int(str(stamp)[4:6])}/{int(str(stamp)[6:8])}"


def _num(v):
    return None if v is None else round(float(v), 2)


def load_dates():
    """data/dates.json → 오래된 순 거래일 목록."""
    dates = _read_json(os.path.join(DATA_DIR, 'dates.json'), []) or []
    return sorted(str(d) for d in dates)


# ── 기간 묶음 ───────────────────────────────────────────────────────────────
def week_key(stamp):
    iso = _date(stamp).isocalendar()
    return f'{iso[0]}-W{iso[1]:02d}'


def month_key(stamp):
    return f'{str(stamp)[:4]}-{str(stamp)[4:6]}'


def quarter_key(stamp):
    month = int(str(stamp)[4:6])
    return f'{str(stamp)[:4]}Q{(month - 1) // 3 + 1}'


def _week_group_label(days):
    a, b = _short(days[0]), _short(days[-1])
    return a if a == b else f'{a}~{b}'


def _month_label(key):
    return f'{key[:4]}년 {int(key[5:7])}월'


def _quarter_label(key):
    return f'{key[:4]}년 {key[-1]}분기'


def _last_trading_weekday(end_date, kr_holidays):
    """기간 끝(일요일/말일)에서 뒤로 가며 마지막 평일(공휴일 제외)을 찾는다."""
    d = end_date
    for _ in range(10):
        if d.weekday() < 5 and d not in kr_holidays:
            return d
        d -= timedelta(days=1)
    return end_date


def _period_meta(kind, key, days, last_date, kr_holidays):
    start, end = days[0], days[-1]
    if kind == 'weekly':
        end_cal = _date(start) + timedelta(days=6 - _date(start).weekday())
        label = _week_group_label(days)
    elif kind == 'monthly':
        end_cal = (_date(start).replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        label = _month_label(key)
    else:
        q_end_month = ((_date(start).month - 1) // 3 + 1) * 3
        end_cal = (_date(start).replace(month=q_end_month, day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        label = _quarter_label(key)
    expected_last = _last_trading_weekday(end_cal, kr_holidays)
    return {
        'key': key,
        'label': label,
        'start': start,
        'end': end,
        'days': len(days),
        'in_progress': _date(last_date) < expected_last,
    }


def group_dates(dates):
    """거래일 목록 → {'weekly': {key: [days]}, 'monthly': {...}, 'quarterly': {...}}"""
    out = {'weekly': {}, 'monthly': {}, 'quarterly': {}}
    for stamp in dates:
        out['weekly'].setdefault(week_key(stamp), []).append(stamp)
        out['monthly'].setdefault(month_key(stamp), []).append(stamp)
        out['quarterly'].setdefault(quarter_key(stamp), []).append(stamp)
    return out


def _kr_holidays(dates):
    years = sorted({int(str(d)[:4]) for d in dates})
    found = set()
    for y in years:
        try:
            found |= set(holidays.SouthKorea(years=y).keys())
        except Exception:
            pass
    return found


# ── 지수·환율 시계열 ────────────────────────────────────────────────────────
def load_index_history():
    payload = _read_json(INDEX_HISTORY, {}) or {}
    series = {}
    for item in payload.get('series') or []:
        rows = sorted(([str(r[0]), float(r[1])] for r in item.get('rows') or [] if len(r) >= 2))
        series[item.get('name')] = {'rows': rows, 'map': {r[0]: r[1] for r in rows}}
    return series


def delete_index_history():
    """지수를 다시 받을 때(백필) 기존 파일을 지운다."""
    if os.path.exists(INDEX_HISTORY):
        os.remove(INDEX_HISTORY)


INDEX_START_FLOOR = '2026-03-02'   # 예전 고정 시작일 — 이보다 늦어지지 않게 하한으로만 쓴다
INDEX_START_PAD_DAYS = 60          # 가장 오래된 거래일보다 앞서 받을 일수
INDEX_START_FALLBACK_DAYS = 365    # dates.json 이 없을 때 end 에서 거슬러 받을 일수


def default_index_start(end=None):
    """지수·환율 시계열 시작일을 데이터 범위에서 동적 계산한다.

    dates.json 의 가장 오래된 거래일 - 60일, 단 '2026-03-02' 보다 늦지 않게
    min(계산값, '2026-03-02'). dates.json 이 비어 있으면 end 1년 전.
    """
    end_key = str(end or st.get_trading_day()).replace('-', '')
    dates = load_dates()
    if dates:
        start = _date(dates[0]) - timedelta(days=INDEX_START_PAD_DAYS)
    else:
        start = _date(end_key) - timedelta(days=INDEX_START_FALLBACK_DAYS)
    floor = _date(INDEX_START_FLOOR.replace('-', ''))
    return min(start, floor).strftime('%Y-%m-%d')


def fetch_index_history(start=None, end=None, symbols=None):
    """fdr 에서 코스피·코스닥·원/달러 일별 종가를 받아 data/index_history.json 에 저장한다.

    start 를 주지 않으면 data/dates.json 의 가장 오래된 거래일 60일 전부터 받는다
    (기간 리포트 첫 주의 전주 종가가 필요해서다). 단 예전 고정값 '2026-03-02' 보다
    늦어지지 않게 min(...) 으로 묶고, dates.json 이 없으면 end 1년 전부터 받는다.
    """
    import FinanceDataReader as fdr
    end = end or st.get_trading_day()
    if start is None:
        start = default_index_start(end)
    existing = load_index_history()
    series = []
    for name in INDEX_NAMES:
        symbol = INDEX_SYMBOLS[name]
        rows = {r[0]: r[1] for r in (existing.get(name, {}).get('rows') or [])}
        try:
            df = fdr.DataReader(symbol, start, end.replace('-', ''))
        except Exception as e:
            print(f'  지수 조회 실패 ({symbol}): {type(e).__name__}: {e}')
            df = None
        if df is not None and len(df):
            for idx, r in df.iterrows():
                try:
                    close = float(r.get('Close'))
                except (TypeError, ValueError):
                    continue
                if close <= 0:
                    continue
                stamp = idx.strftime('%Y-%m-%d') if hasattr(idx, 'strftime') else str(idx)[:10]
                rows[stamp] = round(close, 2)
        series.append({'name': name, 'symbol': symbol,
                       'rows': [[k, rows[k]] for k in sorted(rows)]})
        print(f'  {name}({symbol}) {len(rows)}일')
    payload = {'updated': end.replace('-', ''), 'series': series}
    _write_json(INDEX_HISTORY, payload)
    return payload


def update_index_history(indices, date_str):
    """매일 실행에서 오늘 지수 종가를 index_history 에 이어 붙인다(네트워크 없음)."""
    if not indices:
        return
    payload = _read_json(INDEX_HISTORY, None)
    if not payload:
        return
    stamp = _dash(date_str)
    by_name = {item.get('name'): item for item in payload.get('series') or []}
    changed = False
    for idx in indices:
        name = idx.get('name')
        close = idx.get('close')
        if name not in by_name or close is None:
            continue
        item = by_name[name]
        rows = {str(r[0]): float(r[1]) for r in item.get('rows') or [] if len(r) >= 2}
        if rows.get(stamp) != float(close):
            rows[stamp] = round(float(close), 2)
            item['rows'] = [[k, rows[k]] for k in sorted(rows)]
            changed = True
    if changed:
        payload['updated'] = str(date_str)
        _write_json(INDEX_HISTORY, payload)


# ── 주 마감 뉴스 캐시 ──────────────────────────────────────────────────────
def load_news_cache():
    return _read_json(NEWS_CACHE, {}) or {}


def save_news_cache(cache):
    _write_json(NEWS_CACHE, cache)


# ── 본체 ────────────────────────────────────────────────────────────────────
class Builder:
    """일별 파일·히스토리·지수를 한 번만 읽어 기간 리포트를 계산한다."""

    def __init__(self, dates=None):
        self.dates = dates or load_dates()
        self.day_files = {}
        self.hist = {}
        self.metric_cache = {}
        self.material_cache = {}
        self.index = load_index_history()
        self.news_cache = load_news_cache()
        self.kr_holidays = _kr_holidays(self.dates)
        self.groups = group_dates(self.dates)

    # ── 원천 데이터 ──
    def day(self, date_str):
        if date_str not in self.day_files:
            self.day_files[date_str] = _read_json(os.path.join(DATA_DIR, f'{date_str}.json'), {}) or {}
        return self.day_files[date_str]

    def stocks(self, date_str):
        return self.day(date_str).get('stocks') or []

    def history(self, code):
        code = str(code)
        if code in self.hist:
            return self.hist[code]
        data = st._read_history(code)
        if not data or not data.get('rows'):
            self.hist[code] = None
            return None
        rows = data['rows']
        self.hist[code] = {'rows': rows, 'idx': {str(r[0]): i for i, r in enumerate(rows)},
                           'name': data.get('name')}
        return self.hist[code]

    def metrics(self, code, date_str):
        """그 날짜까지의 일봉으로 계산한 카드 지표(미래 데이터 없음)."""
        key = (str(code), str(date_str))
        if key in self.metric_cache:
            return self.metric_cache[key]
        h = self.history(code)
        value = None
        if h:
            value = st.compute_history_metrics(h['rows'], as_of=_dash(date_str))
        self.metric_cache[key] = value
        return value

    def materials(self, date_str, stock):
        """그날 뉴스에서 뽑은 재료. 예전 파일처럼 today_materials 가 없으면 제목에서 다시 뽑는다."""
        if 'today_materials' in stock and stock.get('today_materials') is not None:
            return list(stock.get('today_materials') or [])
        key = (str(date_str), str(stock.get('code')))
        if key not in self.material_cache:
            titles = [n.get('title') for n in (stock.get('news') or [])]
            self.material_cache[key] = st.extract_materials(titles, stock.get('name'))
        return self.material_cache[key]

    def close_at(self, code, date_str):
        """히스토리에서 그 날짜(또는 그 이전 마지막 거래일)의 종가."""
        h = self.history(code)
        if not h:
            return None, None
        i = h['idx'].get(_dash(date_str))
        if i is None:
            prior = [d for d in h['idx'] if d <= _dash(date_str)]
            if not prior:
                return None, None
            i = h['idx'][max(prior)]
        return float(h['rows'][i][4]), h['rows'][i][0]

    def index_close(self, name, date_str):
        series = self.index.get(name)
        if not series or not series['rows']:
            return None, None
        rows = series['rows']
        target = _dash(date_str)
        exact = series['map'].get(target)
        if exact is not None:
            return exact, target
        prior = [r for r in rows if r[0] <= target]
        if not prior:
            return None, None
        return prior[-1][1], prior[-1][0]

    def prev_trading_day(self, date_str):
        """dates.json 에서 그 날짜 바로 앞 거래일."""
        try:
            i = self.dates.index(str(date_str))
        except ValueError:
            return None
        return self.dates[i - 1] if i > 0 else None

    # ── D+1 ~ D+5 ──
    def follow(self, code, base_date, base_close=None):
        """신호일 종가 → D+1..D+5 최고 수익률·종가 수익률. 봉이 모자라면 진행 중/미확정."""
        h = self.history(code)
        stat = {'status': 'missing', 'n': 0, 'max': None, 'max_date': None,
                'last': None, 'last_date': None, 'd5': None, 'base_close': None}
        if not h:
            return stat
        i = h['idx'].get(_dash(base_date))
        if i is None:
            return stat
        base = float(base_close) if base_close else float(h['rows'][i][4])
        if base <= 0:
            return stat
        future = h['rows'][i + 1: i + 1 + FOLLOW_DAYS]
        stat['base_close'] = int(round(base))
        if not future:
            stat['status'] = 'pending'
            return stat
        rets = []
        highs = []
        for r in future:
            try:
                close = float(r[4])
                high = float(r[2])
            except (TypeError, ValueError, IndexError):
                continue
            rets.append((str(r[0]), round((close - base) / base * 100, 2)))
            highs.append((str(r[0]), round((high - base) / base * 100, 2)))
        if not rets:
            stat['status'] = 'pending'
            return stat
        best = max(highs, key=lambda x: x[1])
        stat['max'], stat['max_date'] = best[1], best[0]
        stat['last'], stat['last_date'] = rets[-1][1], rets[-1][0]
        for n, (d, v) in enumerate(rets, start=1):
            stat[f'd{n}'] = v
        stat['d5'] = rets[4][1] if len(rets) >= FOLLOW_DAYS else None
        stat['n'] = len(rets)
        stat['status'] = 'done' if len(rets) >= FOLLOW_DAYS else 'partial'
        return stat

    # ── 지수 요약(주·월·분기 공통) ──
    def index_block(self, days, base_date=None):
        base_date = base_date or self.prev_trading_day(days[0])
        out = []
        for name in INDEX_NAMES:
            first, first_date = self.index_close(name, days[0])
            last, last_date = self.index_close(name, days[-1])
            base = None
            base_used = None
            if base_date:
                base, base_used = self.index_close(name, base_date)
            if base is None:
                base, base_used = first, first_date
            inside = [r for r in (self.index.get(name, {}).get('rows') or []) if days[0] <= r[0].replace('-', '') <= days[-1]]
            closes = [r[1] for r in inside] or ([first] if first else [])
            changes = [self._day_change(name, d) for d in days]
            changes = [c for c in changes if c is not None]
            out.append({
                'name': name,
                'symbol': INDEX_SYMBOLS.get(name),
                'base': base,
                'base_date': base_used,
                'first': first,
                'first_date': first_date,
                'last': last,
                'last_date': last_date,
                'pct': _pct(last, base),
                'min': min(closes) if closes else None,
                'max': max(closes) if closes else None,
                'up': len([c for c in changes if c > 0]),
                'down': len([c for c in changes if c < 0]),
                'spark': [[r[0].replace('-', ''), r[1]] for r in inside],
            })
        return out

    def _day_change(self, name, date_str):
        cur, _ = self.index_close(name, date_str)
        prev_day = self.prev_trading_day(date_str)
        if not prev_day:
            return None
        prev, _ = self.index_close(name, prev_day)
        return _pct(cur, prev)

    # ── 재료 집계 ──
    def material_rank(self, days, limit=WEEK_MATERIALS_MAX, only_rising=True):
        counts = {}
        for date_str in days:
            for s in self.stocks(date_str):
                change = s.get('change')
                if only_rising and not (change is not None and float(change) > 0):
                    continue
                for label in dict.fromkeys(self.materials(date_str, s)):
                    item = counts.setdefault(label, {'label': label, 'days': set(), 'stocks': {},
                                                     'best': None})
                    item['days'].add(date_str)
                    prev = item['stocks'].get(str(s.get('code')))
                    chg = float(change) if change is not None else 0.0
                    if prev is None or chg > prev['change']:
                        item['stocks'][str(s.get('code'))] = {
                            'code': str(s.get('code')), 'name': s.get('name'),
                            'change': round(chg, 2), 'date': date_str}
        items = []
        for item in counts.values():
            tops = sorted(item['stocks'].values(), key=lambda x: -x['change'])
            items.append({
                'label': item['label'],
                'days': len(item['days']),
                'stocks': len(item['stocks']),
                'top': tops[:3],
            })
        items.sort(key=lambda x: (-x['days'], -x['stocks'], x['label']))
        return items[:limit]

    # ── 주별 ──
    def build_week(self, key):
        days = self.groups['weekly'][key]
        meta = _period_meta('weekly', key, days, self.dates[-1], self.kr_holidays)
        market = self.market_block(days, 'weekly')
        materials = self.material_rank(days)
        repeats = self.week_repeats(days)
        candles = self.week_candles(days)
        score = _score(repeats + candles)
        return {
            **meta,
            'market': market,
            'materials': materials,
            'repeats': repeats[:WEEK_REPEATS_MAX],
            'repeats_total': len(repeats),
            'candles': candles[:WEEK_CANDLES_MAX],
            'candles_total': len(candles),
            'score': score,
        }

    def market_block(self, days, kind='weekly'):
        """기간 시황 카드 — 지수·환율 기간 등락 + 자동 요약 3~4줄 + (주별만) 마감 뉴스."""
        indices = self.index_block(days)
        news = self.week_news(days) if kind == 'weekly' else []
        noun = {'weekly': '주간', 'monthly': '월간', 'quarterly': '분기'}[kind]
        lines = []
        kospi = next((i for i in indices if i['name'] == '코스피'), None)
        kosdaq = next((i for i in indices if i['name'] == '코스닥'), None)
        fx = next((i for i in indices if i['name'] == '원/달러'), None)
        if kospi and kospi['pct'] is not None:
            lines.append(
                f"코스피 {_fmt(kospi['last'], 2)} ({kospi['pct']:+.2f}%) · "
                f"코스닥 {_fmt(kosdaq['last'] if kosdaq else None, 2)}"
                f" ({(kosdaq or {}).get('pct') or 0:+.2f}%) · "
                f"원/달러 {_fmt(fx['last'] if fx else None, 2)}"
                f" ({(fx or {}).get('pct') or 0:+.2f}%)")
            up = kospi['up'] or 0
            down = kospi['down'] or 0
            lines.append(f"코스피 {len(days)}거래일 중 상승 {up}일 · 하락 {down}일, "
                         f"기간 최고 {_fmt(kospi['max'], 2)} · 최저 {_fmt(kospi['min'], 2)}")
        mats = self.material_rank(days, limit=4)
        if mats:
            lines.append('주도 재료: ' + ' · '.join(f"{m['label']} {m['days']}일·{m['stocks']}종목" for m in mats))
        movers = self.movers(days)
        if movers:
            lines.append(f"{noun} 상승 상위: " + ', '.join(f"{m['name']} {m['change']:+.1f}%" for m in movers[:3]))
        return {'indices': indices, 'lines': lines, 'news': news}

    def week_news(self, days):
        """그 주 마지막 거래일의 마감 시황 뉴스. 일별 파일 → 캐시 순으로 본다."""
        last_day = days[-1]
        ms = (self.day(last_day).get('market_summary') or {})
        news = ms.get('news') or []
        if not news:
            cached = self.news_cache.get(last_day) or []
            news = cached
        out = []
        for n in news[:4]:
            out.append({'title': n.get('title'), 'url': n.get('url'),
                        'pub': n.get('pub'), 'date': last_day})
        return out

    def movers(self, days):
        """그 기간에 잡힌 종목의 기간 등락률(직전 기간 마지막 거래일 종가 대비).
        히스토리가 없으면 그 기간 첫 등장일 종가로 계산한다."""
        base_date = self.prev_trading_day(days[0])
        seen = {}
        for date_str in days:
            for s in self.stocks(date_str):
                seen.setdefault(str(s.get('code')), s)
        out = []
        for code, s in seen.items():
            close, _ = self.close_at(code, days[-1])
            if close is None:
                close = s.get('price')
            base = None
            if base_date:
                base, _ = self.close_at(code, base_date)
            if base is None:
                first = next((x for x in days if any(str(t.get('code')) == code for t in self.stocks(x))), days[0])
                base, _ = self.close_at(code, first)
                if base is None:
                    base = next((t.get('price') for t in self.stocks(first) if str(t.get('code')) == code), None)
            pct = _pct(close, base)
            if pct is None:
                continue
            out.append({'code': code, 'name': s.get('name'), 'change': pct})
        out.sort(key=lambda x: -x['change'])
        return out

    def week_repeats(self, days):
        appear = {}
        for date_str in days:
            for s in self.stocks(date_str):
                appear.setdefault(str(s.get('code')), []).append((date_str, s))
        base_date = self.prev_trading_day(days[0])
        rows = []
        for code, items in appear.items():
            if len(items) < 2:
                continue
            items.sort(key=lambda x: x[0])
            first_day, first_stock = items[0]
            mats = []
            for date_str, s in items:
                for m in self.materials(date_str, s):
                    if m not in mats:
                        mats.append(m)
            close, _ = self.close_at(code, days[-1])
            base, _ = self.close_at(code, base_date) if base_date else (None, None)
            if base is None:
                base = first_stock.get('price')
            stat = self.follow(code, first_day)
            rows.append({
                'code': code,
                'name': first_stock.get('name'),
                'market': first_stock.get('market'),
                'count': len(items),
                'first_date': first_day,
                'dates': [d for d, _ in items],
                'materials': mats[:3],
                'changes': [round(float(s.get('change') or 0), 2) for _, s in items],
                'best_day': max([round(float(s.get('change') or 0), 2) for _, s in items] or [0]),
                'week_pct': _pct(close, base),
                'kind': '반복',
                'stat': stat,
            })
        rows.sort(key=lambda r: (-r['count'], -(r['week_pct'] or -999)))
        return rows

    def week_candles(self, days):
        rows = []
        for date_str in days:
            for s in self.stocks(date_str):
                m = self.metrics(s.get('code'), date_str)
                if not m or not (m.get('is_150b') or m.get('is_500b')):
                    continue
                kind = '500억봉' if m.get('is_500b') else '150억봉'
                stat = self.follow(s.get('code'), date_str)
                rows.append({
                    'code': str(s.get('code')),
                    'name': s.get('name'),
                    'market': s.get('market'),
                    'date': date_str,
                    'kind': kind,
                    'amount': m.get('candle_amount'),
                    'change': round(float(s.get('change') or 0), 2),
                    'kind_label': kind,
                    'stat': stat,
                })
        rows.sort(key=lambda r: (-(r['stat'].get('max') if r['stat'].get('max') is not None else -999), r['date']))
        return rows

    # ── 월별 ──
    def build_month(self, key):
        days = self.groups['monthly'][key]
        meta = _period_meta('monthly', key, days, self.dates[-1], self.kr_holidays)
        market = self.market_block(days, 'monthly')
        rotation = self.month_rotation(days)
        movers = self.month_movers(days)
        top = self.month_top(days)
        traits = self.month_traits(days, movers)
        return {
            **meta,
            'market': market,
            'rotation': rotation,
            'movers': movers[:MONTH_MOVERS_MAX],
            'top': top,
            'traits': traits,
        }

    def month_rotation(self, days):
        """월 안에서 주차별 주도 재료가 어떻게 옮겨갔는지."""
        buckets = {}
        order = []
        for date_str in days:
            wk = week_key(date_str)
            if wk not in buckets:
                buckets[wk] = []
                order.append(wk)
            buckets[wk].append(date_str)
        out = []
        for wk in order:
            wk_days = buckets[wk]
            mats = self.material_rank(wk_days, limit=3)
            out.append({
                'week': wk,
                'label': _week_group_label(wk_days),
                'days': wk_days,
                'top': mats,
            })
        return out

    def month_movers(self, days):
        base_date = self.prev_trading_day(days[0])
        seen = {}
        counts = {}
        for date_str in days:
            for s in self.stocks(date_str):
                code = str(s.get('code'))
                seen.setdefault(code, (date_str, s))
                counts[code] = counts.get(code, 0) + 1
        rows = []
        for code, (first_day, s) in seen.items():
            close, _ = self.close_at(code, days[-1])
            base, _ = self.close_at(code, base_date) if base_date else (None, None)
            if close is None or base is None:
                continue
            pct = _pct(close, base)
            if pct is None:
                continue
            mats = []
            for date_str in days:
                for stk in self.stocks(date_str):
                    if str(stk.get('code')) != code:
                        continue
                    for m in self.materials(date_str, stk):
                        if m not in mats:
                            mats.append(m)
            rows.append({'code': code, 'name': s.get('name'), 'pct': pct,
                         'count': counts.get(code, 0), 'first_date': first_day,
                         'materials': mats[:3]})
        rows.sort(key=lambda r: -r['pct'])
        return rows

    def month_top(self, days):
        """한 달 내내 이름을 올린 종목 TOP 10 — 등장 횟수, 주요 재료, 대표 수익률(월간)."""
        counts, info, mats = {}, {}, {}
        base_date = self.prev_trading_day(days[0])
        for date_str in days:
            for s in self.stocks(date_str):
                code = str(s.get('code'))
                counts[code] = counts.get(code, 0) + 1
                info.setdefault(code, s)
                bucket = mats.setdefault(code, [])
                for m in self.materials(date_str, s):
                    if m not in bucket:
                        bucket.append(m)
        rows = []
        for code, n in counts.items():
            s = info[code]
            close, _ = self.close_at(code, days[-1])
            base, _ = self.close_at(code, base_date) if base_date else (None, None)
            rows.append({'code': code, 'name': s.get('name'), 'count': n,
                         'materials': mats.get(code, [])[:3],
                         'pct': _pct(close, base)})
        rows.sort(key=lambda r: (-r['count'], -(r['pct'] if r['pct'] is not None else -999)))
        top = rows[:MONTH_TOP_MAX]
        for i, r in enumerate(top, start=1):
            r['rank'] = i
        return top

    def month_traits(self, days, movers):
        """그 달 잘 간 종목들이 공통으로 갖고 있던 조건을 실제 값으로 센다."""
        # 월 안에서의 D+3~D+5 성과 상위(150억·500억봉 신호 기준)
        signals = []
        for date_str in days:
            for s in self.stocks(date_str):
                m = self.metrics(s.get('code'), date_str)
                if not m or not (m.get('is_150b') or m.get('is_500b')):
                    continue
                stat = self.follow(s.get('code'), date_str)
                if stat['status'] not in ('done', 'partial'):
                    continue
                signals.append({'code': str(s.get('code')), 'name': s.get('name'),
                                'date': date_str, 'max': stat['max'], 'last': stat['last'],
                                'status': stat['status'], 'n': stat['n'], 'd5': stat.get('d5')})
        signals.sort(key=lambda x: -(x['max'] or -999))
        d5_pick = []
        seen = set()
        for sig in signals:
            if sig['code'] in seen:
                continue
            seen.add(sig['code'])
            d5_pick.append(sig)
            if len(d5_pick) >= 10:
                break

        def cohort(members, key, label):
            mktcap_buckets = [[1000, 3000, '1,000~3,000억'], [3000, 10000, '3,000~1만억'],
                              [10000, 50000, '1만~5만억'], [50000, None, '5만억+']]
            mc = [{'label': b[2], 'n': 0} for b in mktcap_buckets]
            above = below = unknown = 0
            stages = {'0~2단계': 0, '3~5단계': 0, '6단계': 0, '판정불가': 0}
            ma_states = {}
            materials = {}
            for code, first_day in members:
                s = next((x for x in self.stocks(first_day) if str(x.get('code')) == code), None)
                if not s:
                    continue
                cap = s.get('mktcap')
                if cap:
                    for i, (lo, hi, _label) in enumerate(mktcap_buckets):
                        if cap >= lo and (hi is None or cap < hi):
                            mc[i]['n'] += 1
                            break
                m = self.metrics(code, first_day)
                if m and m.get('ma224') and s.get('price'):
                    if float(s['price']) >= m['ma224']:
                        above += 1
                    else:
                        below += 1
                elif m and m.get('ma224'):
                    close, _ = self.close_at(code, first_day)
                    if close and close >= m['ma224']:
                        above += 1
                    else:
                        below += 1
                else:
                    unknown += 1
                if m and m.get('trend_stage') is not None:
                    stage = m['trend_stage']
                    stages['0~2단계' if stage <= 2 else ('3~5단계' if stage <= 5 else '6단계')] += 1
                else:
                    stages['판정불가'] += 1
                if m and m.get('ma_state'):
                    ma_states[m['ma_state']] = ma_states.get(m['ma_state'], 0) + 1
                for mat in self.materials(first_day, s):
                    materials[mat] = materials.get(mat, 0) + 1
            n = len(members)
            top_mats = [{'label': k, 'n': v, 'pct': round(v / n * 100, 1) if n else 0}
                        for k, v in sorted(materials.items(), key=lambda kv: -kv[1])[:5]]
            top_states = [{'label': k, 'n': v, 'pct': round(v / n * 100, 1) if n else 0}
                          for k, v in sorted(ma_states.items(), key=lambda kv: -kv[1])[:4]]
            return {
                'key': key, 'label': label, 'n': n,
                'mktcap': [{'label': b['label'], 'n': b['n'],
                            'pct': round(b['n'] / n * 100, 1) if n else 0} for b in mc],
                'ma224': {'above': above, 'below': below, 'unknown': unknown,
                          'above_pct': round(above / n * 100, 1) if n else 0},
                'stage': [{'label': k, 'n': v, 'pct': round(v / n * 100, 1) if n else 0}
                          for k, v in stages.items()],
                'ma_state': top_states,
                'materials': top_mats,
            }

        gain_members = []
        for m in movers[:TRAIT_TOP]:
            first = next((x for x in self.stocks(m['first_date']) if str(x.get('code')) == m['code']), None)
            if first:
                gain_members.append((m['code'], m['first_date']))
        d5_members = [(s['code'], s['date']) for s in d5_pick]
        all_members = []
        seen_all = set()
        for date_str in days:
            for s in self.stocks(date_str):
                code = str(s.get('code'))
                if code in seen_all:
                    continue
                seen_all.add(code)
                all_members.append((code, date_str))

        cohorts = [
            cohort(gain_members, 'gain', f'월간 상승 상위 {len(gain_members)}종목'),
            cohort(d5_members, 'd5', f'150·500억봉 뒤 D+3~D+5 성과 상위 {len(d5_members)}종목'),
            cohort(all_members, 'all', f'이 달 전체 {len(all_members)}종목(기준선)'),
        ]
        return {'cohorts': cohorts, 'signals': signals[:12],
                'notes': self._trait_notes(cohorts)}

    def _trait_notes(self, cohorts):
        by = {c['key']: c for c in cohorts}
        gain, all_c = by.get('gain'), by.get('all')
        notes = []
        if gain and all_c and gain['n']:
            if gain['ma224']['above_pct'] > all_c['ma224']['above_pct'] + 5:
                notes.append(f"상승 상위는 224일선 위 비중이 {gain['ma224']['above_pct']:.0f}%로 "
                             f"이 달 전체({all_c['ma224']['above_pct']:.0f}%)보다 높았다 — 추세 위 종목이 강했다.")
            elif gain['ma224']['above_pct'] < all_c['ma224']['above_pct'] - 5:
                notes.append(f"상승 상위는 224일선 아래 비중이 높았다(위 {gain['ma224']['above_pct']:.0f}% vs "
                             f"전체 {all_c['ma224']['above_pct']:.0f}%) — 장기선 아래 반등 자리가 먹혔다.")
            if gain['materials']:
                notes.append('상승 상위 공통 재료 1위: '
                             + ', '.join(f"{m['label']} {m['pct']:.0f}%" for m in gain['materials'][:2]))
            top_cap = max(gain['mktcap'], key=lambda x: x['n'])
            if top_cap['n']:
                notes.append(f"시가총액은 {top_cap['label']} 구간이 {top_cap['n']}종목({top_cap['pct']:.0f}%)으로 가장 많았다.")
        return notes

    # ── 분기별 ──
    def build_quarter(self, key):
        days = self.groups['quarterly'][key]
        meta = _period_meta('quarterly', key, days, self.dates[-1], self.kr_holidays)
        market = self.quarter_market(days)
        signals = self.quarter_signals(days)
        indicators = _indicator_stats(signals)
        by_month = {}
        for sig in signals:
            by_month.setdefault(month_key(sig['date']), []).append(sig)
        month_rows = {m['key']: m for m in market.get('months') or []}
        for mk, sigs in by_month.items():
            stats = [s for s in _indicator_stats(sigs) if s['done'] >= 3]
            stats.sort(key=lambda s: -(s['win_rate'] if s['win_rate'] is not None else -1))
            best = stats[0] if stats else None
            if mk in month_rows:
                month_rows[mk]['best_indicator'] = best['label'] if best else None
                month_rows[mk]['best_win_rate'] = best['win_rate'] if best else None
                month_rows[mk]['best_n'] = best['done'] if best else 0
        return {
            **meta,
            'market': market,
            'top_materials': self.material_rank(days, limit=3),
            'indicators': indicators,
            'regime_notes': self._regime_notes(market, indicators),
        }

    def quarter_market(self, days):
        market = self.market_block(days, 'quarterly')
        months = []
        by_month = {}
        for d in days:
            by_month.setdefault(month_key(d), []).append(d)
        for mk, mdays in sorted(by_month.items()):
            idx = self.index_block(mdays)
            k = next((i for i in idx if i['name'] == '코스피'), None)
            q = next((i for i in idx if i['name'] == '코스닥'), None)
            f = next((i for i in idx if i['name'] == '원/달러'), None)
            mats = self.material_rank(mdays, limit=1)
            pct = (k or {}).get('pct')
            months.append({
                'key': mk,
                'label': f'{int(mk[5:7])}월',
                'days': len(mdays),
                'kospi_pct': pct,
                'kosdaq_pct': (q or {}).get('pct'),
                'fx_pct': (f or {}).get('pct'),
                'top_material': mats[0]['label'] if mats else None,
                'regime': '상승장' if (pct or 0) > 2 else ('하락장' if (pct or 0) < -2 else '혼조'),
            })
        market['months'] = months
        return market

    def quarter_signals(self, days):
        """분기 안 지표별 신호와 D+1~D+5 성적(같은 종목·지표가 연달아 뜨면 한 번만)."""
        signals = []
        last_fired = {}
        for date_str in days:
            di = self.dates.index(date_str)
            for s in self.stocks(date_str):
                code = str(s.get('code'))
                m = self.metrics(code, date_str)
                if not m:
                    continue
                for ikey, ilabel, check in INDICATORS:
                    try:
                        fired = bool(check(m))
                    except Exception:
                        fired = False
                    if not fired:
                        continue
                    prev = last_fired.get((code, ikey))
                    if prev is not None and di - prev <= SIGNAL_DEDUPE_DAYS:
                        continue
                    last_fired[(code, ikey)] = di
                    stat = self.follow(code, date_str)
                    signals.append({'indicator': ikey, 'label': ilabel, 'code': code,
                                    'name': s.get('name'), 'date': date_str,
                                    'status': stat['status'], 'max': stat['max'],
                                    'last': stat['last'], 'd5': stat['d5'],
                                    'n': stat['n']})
        return signals

    def _regime_notes(self, market, indicators):
        notes = []
        months = market.get('months') or []
        if months:
            ups = [m for m in months if m['regime'] == '상승장']
            downs = [m for m in months if m['regime'] == '하락장']
            if ups:
                notes.append('상승장: ' + ', '.join(f"{m['label']} {m['kospi_pct']:+.2f}%" for m in ups))
            if downs:
                notes.append('하락장: ' + ', '.join(f"{m['label']} {m['kospi_pct']:+.2f}%" for m in downs))
        good = [i for i in indicators if i['done'] >= 5 and i['win_rate'] is not None]
        if good:
            best = max(good, key=lambda i: i['win_rate'])
            worst = min(good, key=lambda i: i['win_rate'])
            notes.append(f"표본 5건 이상 지표 중 승률 1위 {best['label']} {best['win_rate']:.0f}%"
                         f"(D+5 종가 기준), 최하위 {worst['label']} {worst['win_rate']:.0f}%")
        best_month = max(months, key=lambda m: m['kospi_pct'] or -999) if months else None
        if best_month and best_month.get('top_material'):
            notes.append(f"{best_month['label']} 코스피 {best_month['kospi_pct']:+.2f}% · 주도 재료 {best_month['top_material']}")
        return notes


def _fmt(v, digits=2):
    if v is None:
        return '—'
    return f'{float(v):,.{digits}f}'


def _score(rows):
    done = [r for r in rows if r['stat']['status'] in ('done', 'partial')]
    wins = [r for r in done if (r['stat'].get('last') or 0) > 0]
    maxes = [r['stat']['max'] for r in done if r['stat'].get('max') is not None]
    lasts = [r['stat']['last'] for r in done if r['stat'].get('last') is not None]
    best = max(done, key=lambda r: r['stat'].get('max') or -999) if done else None
    return {
        'rows': len(rows),
        'done': len([r for r in rows if r['stat']['status'] == 'done']),
        'partial': len([r for r in rows if r['stat']['status'] == 'partial']),
        'pending': len([r for r in rows if r['stat']['status'] == 'pending']),
        'missing': len([r for r in rows if r['stat']['status'] == 'missing']),
        'win_rate': round(len(wins) / len(done) * 100, 1) if done else None,
        'avg_max': round(sum(maxes) / len(maxes), 2) if maxes else None,
        'avg_last': round(sum(lasts) / len(lasts), 2) if lasts else None,
        'best': ({'name': best['name'], 'code': best['code'], 'max': best['stat'].get('max'),
                  'date': best['stat'].get('max_date')} if best else None),
    }


def _indicator_stats(signals):
    out = []
    for ikey, ilabel, _check in INDICATORS:
        rows = [s for s in signals if s['indicator'] == ikey]
        done = [r for r in rows if r['status'] in ('done', 'partial')]
        full = [r for r in rows if r['status'] == 'done']
        wins = [r for r in done if (r.get('last') or 0) > 0]
        maxes = [r['max'] for r in done if r.get('max') is not None]
        lasts = [r['last'] for r in done if r.get('last') is not None]
        d5s = [r['d5'] for r in full if r.get('d5') is not None]
        best = max(done, key=lambda r: r['max'] or -999) if done else None
        out.append({
            'key': ikey, 'label': ilabel,
            'n': len(rows),
            'stocks': len({r['code'] for r in rows}),
            'done': len(done), 'full': len(full),
            'pending': len([r for r in rows if r['status'] == 'pending']),
            'win_rate': round(len(wins) / len(done) * 100, 1) if done else None,
            'avg_max': round(sum(maxes) / len(maxes), 2) if maxes else None,
            'avg_last': round(sum(lasts) / len(lasts), 2) if lasts else None,
            'avg_d5': round(sum(d5s) / len(d5s), 2) if d5s else None,
            'best': ({'name': best['name'], 'code': best['code'], 'date': best['date'],
                      'max': best['max']} if best else None),
        })
    return out


# ── 파일 쓰기 ───────────────────────────────────────────────────────────────
# 주 하나가 25KB라서 한 파일에 다 넣으면 750KB가 된다. 모바일에서 기간을 고를 때 필요한
# 한 기간만 받도록 기간별로 파일을 나누고, 목록·비교용 요약은 index.json 에 모은다.
PERIOD_SUBDIR = {'weekly': 'weekly', 'monthly': 'monthly', 'quarterly': 'quarterly'}


def _period_path(kind, key):
    return os.path.join(PERIOD_DIR, PERIOD_SUBDIR[kind], f'{key}.json')


def _summary(payload):
    """index.json 에 넣을 한 줄 요약(기간 목록·분기 비교표용)."""
    market = payload.get('market') or {}
    by = {i.get('name'): i for i in market.get('indices') or []}
    out = {
        'kospi_pct': (by.get('코스피') or {}).get('pct'),
        'kosdaq_pct': (by.get('코스닥') or {}).get('pct'),
        'fx_pct': (by.get('원/달러') or {}).get('pct'),
        'kospi_last': (by.get('코스피') or {}).get('last'),
    }
    return out


def build_index_file(builder=None, last_date=None, summaries=None):
    builder = builder or Builder()
    dates = builder.dates
    if not dates:
        return None
    last = last_date or dates[-1]
    index = {'updated': str(last), 'last_date': str(last)}
    for kind in ('weekly', 'monthly', 'quarterly'):
        entries = []
        for key, days in builder.groups[kind].items():
            entry = _period_meta(kind, key, days, last, builder.kr_holidays)
            cached = _read_json(_period_path(kind, key), None)
            summary = None
            if cached:
                summary = _summary(cached)
            entry.update(summary or {})
            if kind == 'quarterly' and cached:
                best = None
                for ind in cached.get('indicators') or []:
                    if ind.get('done', 0) >= 3 and ind.get('win_rate') is not None:
                        if best is None or ind['win_rate'] > best['win_rate']:
                            best = ind
                entry['best_indicator'] = best['label'] if best else None
                entry['best_win_rate'] = best['win_rate'] if best else None
                mats = [m for m in (cached.get('top_materials') or [])]
                entry['top_material'] = mats[0]['label'] if mats else None
            entries.append(entry)
        entries.sort(key=lambda e: e['key'], reverse=True)
        index[kind] = entries
    _write_json(os.path.join(PERIOD_DIR, 'index.json'), index)
    return index


def update_index_history_from_days(builder=None):
    """index_history 가 비어 있으면 일별 파일의 market_summary 지수로 채운다(있는 날짜만)."""
    builder = builder or Builder()
    series = {name: {} for name in INDEX_NAMES}
    for date_str in builder.dates:
        ms = builder.day(date_str).get('market_summary') or {}
        for idx in ms.get('indices') or []:
            if idx.get('name') in series and idx.get('close') is not None:
                series[idx['name']][_dash(date_str)] = round(float(idx['close']), 2)
    payload = {'updated': builder.dates[-1] if builder.dates else '',
               'series': [{'name': n, 'symbol': INDEX_SYMBOLS[n],
                           'rows': [[k, v] for k, v in sorted(series[n].items())]} for n in INDEX_NAMES]}
    _write_json(INDEX_HISTORY, payload)
    return payload


def rebuild(kinds=('weekly', 'monthly', 'quarterly'), keys=None, builder=None, log=True):
    """기간 파일을 만들거나 갱신한다. keys 를 주면 그 기간 파일만 다시 쓴다."""
    builder = builder or Builder()
    if not builder.dates:
        print('기간 리포트: 거래일 데이터가 없어 건너뜀')
        return {}
    last = builder.dates[-1]
    written = {}
    for kind in kinds:
        targets = keys.get(kind) if keys else list(builder.groups[kind].keys())
        for key in targets or []:
            if key not in builder.groups[kind]:
                continue
            if kind == 'weekly':
                payload = builder.build_week(key)
            elif kind == 'monthly':
                payload = builder.build_month(key)
            else:
                payload = builder.build_quarter(key)
            _write_json(_period_path(kind, key), payload)
            written.setdefault(kind, {})[key] = payload
            if log:
                print(f"  ✓ {kind} {key} ({payload['start']}~{payload['end']}, "
                      f"{payload['days']}거래일{', 진행 중' if payload['in_progress'] else ''})")
    build_index_file(builder, last)
    return written


def recent_keys(dates, span=2):
    """최근 span개의 서로 다른 주·월·분기 키(방금 끝난 기간까지 마무리하려고 2개)."""
    out = {'weekly': [], 'monthly': [], 'quarterly': []}
    if not dates:
        return out
    for kind, fn in (('weekly', week_key), ('monthly', month_key), ('quarterly', quarter_key)):
        for d in reversed(dates):
            k = fn(d)
            if k not in out[kind]:
                out[kind].append(k)
            if len(out[kind]) >= span:
                break
    return out


def rebuild_recent(date_str=None, span=2, log=True):
    """매일 실행용: 최근 주·월·분기만 다시 계산해 합친다(전체 재계산은 백필에서)."""
    dates = load_dates()
    if date_str and str(date_str) not in dates:
        dates = sorted(set(dates) | {str(date_str)})
    keys = recent_keys(dates, span=span)
    builder = Builder(dates)
    return rebuild(builder=builder, keys=keys, log=log)


def rebuild_all(log=True):
    return rebuild(log=log)
