import FinanceDataReader as fdr
import pandas as pd
import requests
from bs4 import BeautifulSoup
from datetime import datetime, timedelta, timezone
import html
import io
import json
import math
import os
import random
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from urllib.parse import quote
import holidays

def get_trading_day(date_str=None):
    """직전 거래일 계산 (공휴일/주말 제외)"""
    kr_holidays = holidays.SouthKorea(years=datetime.today().year)
    
    if date_str:
        d = datetime.strptime(date_str, '%Y%m%d')
    else:
        d = datetime.today()
    
    while d.date().weekday() >= 5 or d.date() in kr_holidays:
        d -= timedelta(days=1)
    
    return d.strftime('%Y%m%d')

# ── 뉴스 수집 ─────────────────────────────────────────────────────────────
# 2026-09-07부터 구글 뉴스 검색 HTML(news.google.com/search)이 자동 요청을
# HTTP 429 + 캡차로 막아 news가 전부 비었다. 그래서 검색 페이지 대신
# (1) 다음 뉴스 검색 → (2) 구글 뉴스 RSS → (3) 빙 뉴스 RSS 순으로 시도한다.
# RSS는 검색 HTML과 달리 봇 차단이 없고, 날짜 범위(after:/before:) 질의도 된다.
NEWS_LIMIT = 3
NEWS_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
    'Accept-Language': 'ko-KR,ko;q=0.9,en;q=0.8',
}


def _news_query(name, date_str=None):
    """기본은 최근 7일 '특징주' 검색. 날짜를 지정하면 그 거래일 전후로 범위를 좁힌다.

    날짜 범위 검색에서는 '특징주'를 붙이면 구글 색인이 거의 결과를 못 주기 때문에
    종목명만 넣고 받은 뒤 제목으로 걸러낸다(get_news의 랭킹).
    """
    if date_str:
        d = datetime.strptime(date_str, '%Y%m%d')
        after = d.strftime('%Y-%m-%d')
        before = (d + timedelta(days=4)).strftime('%Y-%m-%d')
        return f'{name} after:{after} before:{before}'
    return f'{name} 특징주 when:7d'


# 종목명이 들어가도 주식 기사가 아닌 제목(구단·연예 등)은 버린다.
NOISE_WORDS = ('타이거즈', '야구', '축구', '배구', '농구', '아이돌', '드라마', '예능', '영화', '시구', '선수단')
MARKET_WORDS = ('특징주', '급등', '급락', '상한가', '하한가', '강세', '약세', '주가', '실적',
                '목표가', '매수', '매도', '공시', '수주', '증권', '투자', '상승', '하락')


def _title_rank(title):
    """제목이 얼마나 '주가 뉴스'다운지: 특징주 3 > 시세·실적 단어 2 > 나머지 1."""
    if '특징주' in title:
        return 3
    if any(w in title for w in MARKET_WORDS):
        return 2
    return 1


def _clean_title(raw):
    """구글/빙 RSS는 '제목 - 언론사' 형태라 뒤의 언론사명을 떼어낸다."""
    t = html.unescape(str(raw or '')).strip()
    if ' - ' in t:
        head, tail = t.rsplit(' - ', 1)
        if head.strip() and len(tail) <= 25:
            t = head.strip()
    return t


def _news_from_daum(query, name):
    """다음 뉴스 검색. 봇으로 판단되면 캡차 페이지가 오므로 그때는 빈 결과."""
    url = f'https://search.daum.net/search?w=news&q={quote(query)}&DA=NNS&sort=recency'
    res = requests.get(url, headers={**NEWS_HEADERS, 'Referer': 'https://www.daum.net/'}, timeout=10)
    if res.status_code != 200 or 'captcha.search.daum.net' in res.text:
        return []
    soup = BeautifulSoup(res.text, 'html.parser')
    items, seen = [], set()
    for selector in ('a.f_link_b', 'a.item-title', 'div.item-title a', 'ul.c-list-basic li a', 'a[href*="v.daum.net"]'):
        for a in soup.select(selector):
            title = _clean_title(a.get_text(' ', strip=True))
            href = a.get('href', '')
            if not title or not href:
                continue
            if href.startswith('//'):
                href = 'https:' + href
            elif href.startswith('/'):
                href = 'https://search.daum.net' + href
            if href in seen:
                continue
            seen.add(href)
            items.append({'title': title[:80], 'url': href})
    return items


def _news_from_google_rss(query, name):
    url = f'https://news.google.com/rss/search?q={quote(query)}&hl=ko&gl=KR&ceid=KR:ko'
    res = requests.get(url, headers=NEWS_HEADERS, timeout=15)
    if res.status_code != 200:
        return []
    root = ET.fromstring(res.content)
    items, seen = [], set()
    for it in root.findall('.//item'):
        title = _clean_title(it.findtext('title'))
        link = (it.findtext('link') or '').strip()
        if not title or not link or link in seen:
            continue
        seen.add(link)
        items.append({'title': title[:80], 'url': link})
    return items


def _news_from_bing_rss(query, name):
    url = f'https://www.bing.com/news/search?q={quote(query)}&format=RSS&setlang=ko&cc=KR'
    res = requests.get(url, headers=NEWS_HEADERS, timeout=15)
    if res.status_code != 200:
        return []
    root = ET.fromstring(res.content)
    items, seen = [], set()
    for it in root.findall('.//item'):
        title = _clean_title(it.findtext('title'))
        link = (it.findtext('link') or '').strip()
        if not title or not link or link in seen:
            continue
        seen.add(link)
        items.append({'title': title[:80], 'url': link})
    return items


def get_news(name, date_str=None):
    """종목명으로 주가 뉴스 최대 3건. 소스가 막히면 다음 소스로 넘어간다."""
    query = _news_query(name, date_str)
    compact_name = name.replace(' ', '')
    sources = [_news_from_google_rss, _news_from_bing_rss] if date_str else [_news_from_daum, _news_from_google_rss, _news_from_bing_rss]

    collected, seen = [], set()
    for source in sources:
        try:
            found = source(query, name)
        except Exception as e:
            print(f"    뉴스 소스 오류 ({source.__name__}, {name}): {type(e).__name__}: {e}")
            continue
        for item in found:
            title = item['title']
            key = title.replace(' ', '')
            if compact_name not in key or key in seen:
                continue
            if any(w in title for w in NOISE_WORDS):
                continue
            seen.add(key)
            collected.append(item)
        # 시세·실적 기사가 3건 모였으면 더 볼 필요 없다.
        if sum(1 for i in collected if _title_rank(i['title']) >= 2) >= NEWS_LIMIT:
            break

    collected.sort(key=lambda i: -_title_rank(i['title']))  # 같은 순위 안에서는 최신 순서 유지
    return collected[:NEWS_LIMIT]

CACHE_URL = 'https://raw.githubusercontent.com/FinanceData/fdr_krx_data_cache/refs/heads/master/data/listing/krx/{}.csv'
MARKET_IDS = {'KRX': 'ALL', 'KOSPI': 'STK', 'KOSDAQ': 'KSQ', 'KONEX': 'KNX'}


def _read_krx_cache(day):
    """KRX 캐시 CSV(전체 시장) 하나를 읽는다. 그 날짜 파일이 아직 없으면 None."""
    try:
        res = requests.get(CACHE_URL.format(day.strftime('%Y-%m-%d')), timeout=30)
    except requests.RequestException as e:
        print(f"  캐시 조회 실패 ({type(e).__name__}: {e})")
        return None
    if res.status_code == 404:
        return None
    res.raise_for_status()
    df = pd.read_csv(io.StringIO(res.text),
                     dtype={'Code': str, 'Dept': str, 'ChangeCode': str, 'MarketId': str})
    df = df.drop(columns=[c for c in df.columns if str(c).startswith('Unnamed')], errors='ignore')
    if len(df) == 0 or 'Code' not in df.columns:
        return None
    return df


def load_listing(market='KRX', prefer_date=None, lookback=10):
    """종목 목록과 '그 데이터의 실제 기준일'을 함께 돌려준다.

    KRX 일별 캐시 CSV는 장 종료 후에 올라오기 때문에, 장중이나 캐시가 아직 없을 때는
    바로 404가 난다. 그래서 (1) prefer_date가 있으면 그 날짜부터, 없으면 한국 시간 오늘부터
    거슬러 올라가며 실제로 있는 가장 최근 파일을 쓰고, (2) 라벨도 파일 날짜를 그대로 쓴다
    (오늘 날짜로 잘못 적히는 일을 막는다).
    """
    market_id = MARKET_IDS.get(market, 'ALL')
    if prefer_date:
        cursor = datetime.strptime(prefer_date, '%Y%m%d')
    else:
        kst_now = datetime.utcnow() + timedelta(hours=9)
        cursor = datetime(kst_now.year, kst_now.month, kst_now.day)

    for _ in range(lookback):
        if cursor.weekday() < 5:
            raw = _read_krx_cache(cursor)
            if raw is not None:
                df = raw if market_id == 'ALL' else raw[raw['MarketId'] == market_id].reset_index(drop=True)
                if len(df):
                    print(f"  KRX 캐시 {cursor.strftime('%Y-%m-%d')} 사용 ({market} {len(df)}종목)")
                    return df, cursor.strftime('%Y%m%d')
        cursor -= timedelta(days=1)

    # 캐시 CSV 위치가 바뀐 경우를 위한 마지막 수단: FDR 라이브러리에 직접 요청
    print("  최근 KRX 캐시 파일을 찾지 못했습니다 → FinanceDataReader로 직접 조회")
    df = fdr.StockListing(market)
    if df is None or len(df) == 0:
        raise RuntimeError(f"{market} 종목 목록을 불러오지 못했습니다")
    return df, get_trading_day(prefer_date)


def book_candle_codes(df):
    """오늘 책의 150억봉·500억봉 4조건을 만족한 종목 코드 집합(수집 대상 확장용).

    ①거래대금 150억 이상 ②종가 ≥ 시가×1.09 ③고가 ≥ 전일종가×1.15 ④고가 ≥ 저가×1.15.
    거래대금은 카드 배지·차트와 같은 값(종가 × 거래량)을 쓴다. KRX의 Amount(실제 체결
    금액)를 쓰면 경계값에서 카드 배지와 어긋나 '150억봉' 필터에 걸렸는데 배지가 없는
    종목이 생긴다.
    """
    if not all(c in df.columns for c in ('Open', 'High', 'Low')):
        return set()
    pct = df['change_pct'].fillna(0)
    prev = df['price'] / (1 + pct / 100)
    prev = prev.replace([float('inf'), float('-inf')], 0).fillna(0)
    amount = df['price'].fillna(0) * df['volume'].fillna(0)   # 종가 × 거래량(주)
    ok = (
        (amount >= CANDLE_150_EOK)
        & (df['price'] >= df['Open'] * CANDLE_MIN_BODY)
        & (df['High'] >= prev * CANDLE_HIGH_VS_PREV)
        & (df['High'] >= df['Low'] * CANDLE_HIGH_VS_LOW)
    )
    ok = ok.fillna(False)
    return set(df[ok]['code'])


def prepare_listing(kospi, kosdaq):
    """FDR StockListing 결과를 사이트용 컬럼으로 정리.
    - 등락률 컬럼명이 FDR 버전에 따라 'ChagesRatio'(구 오타) / 'ChangesRatio'(수정) 로 달라져 둘 다 처리
    - KRX 원본에는 거래정지 등으로 '-' 같은 숫자 아닌 값이 섞여 들어오므로 숫자로 변환 후 결측은 0 처리
    """
    df = pd.concat([kospi, kosdaq], ignore_index=True)

    df = df.rename(columns={
        'Code': 'code',
        'Name': 'name',
        'Market': 'market',
        'Marcap': 'mktcap',
        'Volume': 'volume',
        'Amount': 'amount',
        'Close': 'price',
    })

    for alt in ('ChangesRatio', 'ChagesRatio'):
        if alt in df.columns and 'change_pct' not in df.columns:
            df = df.rename(columns={alt: 'change_pct'})

    required = ['code', 'name', 'market', 'mktcap', 'volume', 'amount', 'price', 'change_pct']
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise KeyError(f"예상 컬럼이 없습니다: {missing} / 실제 컬럼: {list(df.columns)}")

    for col in ['mktcap', 'volume', 'amount', 'price', 'change_pct']:
        df[col] = pd.to_numeric(df[col], errors='coerce')
    # 150억봉·500억봉 4조건(시가·고가·저가)을 원본 목록에서 바로 판정할 때 쓴다.
    for col in ['Open', 'High', 'Low']:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors='coerce')

    df['mktcap_억'] = (df['mktcap'].fillna(0) / 1e8).astype('int64')
    df['volume_만주'] = (df['volume'].fillna(0) / 1e4).round(1)
    df['amount_억'] = (df['amount'].fillna(0) / 1e8).astype('int64')
    df['change_pct'] = df['change_pct'].fillna(0).round(2)
    df['price'] = df['price'].fillna(0).astype('int64')

    return df


# ── 과거 주가 히스토리(data/history) ────────────────────────────────────────
# 카드/조회 창의 차트는 브라우저에서 외부 API 대신 이 파일을 읽는다.
# 실행마다 3년치를 새로 받으면 느리므로 이미 있는 파일은 마지막 날짜 이후만
# 이어 붙이고, 3년 밖으로 밀려난 행은 버려 최근 3년치만 유지한다.
HISTORY_DIR = os.path.join('data', 'history')
HISTORY_YEARS = 3
HISTORY_LOOKBACK_DAYS = int(365.25 * HISTORY_YEARS)
HISTORY_OVERLAP_DAYS = 5  # 마지막 날 수정치(정정)를 반영하려고 조금 겹쳐서 받는다


def _history_path(code):
    return os.path.join(HISTORY_DIR, f'{code}.json')


def _history_window_start(end):
    return end - timedelta(days=HISTORY_LOOKBACK_DAYS + 7)


def _read_history(code):
    """data/history/{code}.json → dict(code, name, updated, rows). 없거나 깨졌으면 None."""
    path = _history_path(code)
    if not os.path.exists(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get('rows'), list):
        return None
    data['rows'] = [r for r in data['rows'] if isinstance(r, list) and len(r) >= 6]
    return data


def _write_history(code, name, rows, last_date):
    """행이 없으면 파일을 남기지 않는다(빈 파일이 '데이터 있음'으로 보이지 않게)."""
    path = _history_path(code)
    if not rows:
        if os.path.exists(path):
            os.remove(path)
        return None
    os.makedirs(HISTORY_DIR, exist_ok=True)
    payload = {'code': str(code), 'name': str(name), 'updated': str(last_date), 'rows': rows}
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, separators=(',', ':'))
    return payload


def _rows_from_frame(df):
    """FDR 일봉 DataFrame → [[YYYY-MM-DD, 시가, 고가, 저가, 종가, 거래량], ...]"""
    rows = []
    for idx, r in df.iterrows():
        try:
            close = float(r.get('Close'))
        except (TypeError, ValueError):
            continue
        if pd.isna(close) or close <= 0:
            continue

        def num(col):
            try:
                v = float(r.get(col))
            except (TypeError, ValueError):
                return 0
            if pd.isna(v):
                return 0
            return int(round(v))

        stamp = idx.strftime('%Y-%m-%d') if hasattr(idx, 'strftime') else str(idx)[:10]
        rows.append([stamp, num('Open'), num('High'), num('Low'), int(round(close)), num('Volume')])
    return rows


def update_history(code, name, date_str, retries=3):
    """data/history/{code}.json 을 date_str 까지의 최근 3년 일봉으로 맞춘다.

    반환: (상태, 행수). 상태는 ok(이미 최신) / trim(오래된 행 정리) / added(새로 받음)
    / update(이어 붙임) / keep(받기 실패했지만 기존 파일 유지) / fail(데이터 없음).
    """
    end = datetime.strptime(str(date_str), '%Y%m%d')
    window_start = _history_window_start(end)
    window_key = window_start.strftime('%Y-%m-%d')

    existing = _read_history(code)
    rows = existing['rows'] if existing else []
    last = None
    if rows:
        try:
            last = datetime.strptime(rows[-1][0], '%Y-%m-%d')
        except (TypeError, ValueError):
            last = None

    # 이미 그 날짜까지 들어 있으면 네트워크를 쓰지 않고 3년 창만 정리한다.
    if last and last.date() >= end.date():
        trimmed = [r for r in rows if r[0] >= window_key]
        if len(trimmed) != len(rows) or existing.get('name') != str(name):
            _write_history(code, name, trimmed, date_str)
            return 'trim', len(trimmed)
        return 'ok', len(rows)

    fetch_start = (last - timedelta(days=HISTORY_OVERLAP_DAYS)) if last else window_start
    df = None
    for attempt in range(retries):
        try:
            df = fdr.DataReader(code, fetch_start.strftime('%Y-%m-%d'), end.strftime('%Y-%m-%d'))
            break
        except Exception as e:
            print(f"    히스토리 조회 실패 ({code}, {attempt + 1}/{retries}): {type(e).__name__}: {e}")
            time.sleep(1 + attempt)

    if df is None or len(df) == 0:
        if rows:
            return 'keep', len(rows)
        return 'fail', 0

    merged = {r[0]: r for r in rows}
    for r in _rows_from_frame(df):
        merged[r[0]] = r
    out = [merged[k] for k in sorted(merged) if k >= window_key]
    if not out:
        return ('keep' if rows else 'fail'), len(rows)
    _write_history(code, name, out, date_str)
    return ('update' if rows else 'added'), len(out)


def write_history_index(date_str=None):
    """data/history/index.json — 조회 창의 이름→코드 변환·자동완성용 종목 목록."""
    os.makedirs(HISTORY_DIR, exist_ok=True)
    entries = []
    for fn in sorted(os.listdir(HISTORY_DIR)):
        if not fn.endswith('.json') or fn == 'index.json':
            continue
        code = fn[:-5]
        data = _read_history(code)
        if not data or not data['rows']:
            continue
        entries.append({'code': code, 'name': data.get('name') or code})
    entries.sort(key=lambda e: (e['name'], e['code']))
    payload = {'updated': str(date_str or ''), 'stocks': entries}
    with open(os.path.join(HISTORY_DIR, 'index.json'), 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, separators=(',', ':'))
    print(f"✓ data/history/index.json ({len(entries)}종목)")
    return payload


def update_histories(stocks, date_str):
    """그 날 특징주들의 3년 일봉을 받아 data/history에 저장한다."""
    if not stocks:
        return
    print(f"주가 히스토리 갱신 중... ({len(stocks)}개 종목)")
    done = failed = 0
    for i, s in enumerate(stocks):
        status, count = update_history(str(s['code']), s['name'], date_str)
        if status == 'fail':
            failed += 1
        else:
            done += 1
        if status in ('added', 'update', 'trim', 'fail') or (i + 1) % 25 == 0:
            print(f"  [{i+1}/{len(stocks)}] {s['name']} — {status} {count}일")
        time.sleep(0.05)
    write_history_index(date_str)
    print(f"✓ 히스토리 {done}종목 처리 / 실패 {failed}종목")


# ── 히스토리 지표: 이평선/바닥 상태 ────────────────────────────────────────
# 카드·필터·과거 분출 이벤트 판정이 모두 이 규칙 하나를 쓴다.
UPPER_LIMIT_PCT = 29.5          # 상한가급으로 보는 일간 종가 등락률
BIG_VOLUME_SHARES = 10_000_000  # '천만주' 터진 날로 보는 거래량
MA_MIN_ROWS = 120               # 장기 이평선(120일)까지 보려면 120봉이 필요하다
POS_WINDOW = 750                # '위치'를 잴 때 보는 최근 거래일 수(약 3년)

# ── 책(투자의 정석) P0 지표 기준값 ─────────────────────────────────────────
# 150억봉·500억봉 4조건 (p.85~86): 거래대금 + 종가/시가 + 고가/전일종가 + 고가/저가
CANDLE_150_EOK = 150e8          # 150억봉 거래대금 하한 (원)
CANDLE_500_EOK = 500e8          # 500억봉 거래대금 하한 (원)
CANDLE_MIN_BODY = 1.09          # 종가 ≥ 시가 × 1.09
CANDLE_HIGH_VS_PREV = 1.15      # 고가 ≥ 전일 종가 × 1.15
CANDLE_HIGH_VS_LOW = 1.15       # 고가 ≥ 저가 × 1.15
CANDLE_TRACK_DAYS = 2           # 0/1/2일차까지만 추적(3일차 이후는 추적 중단, p.86~88)
RSI_PERIOD = 14                 # RSI 14 (p.89~90)
GEO_SURGE = 5.0                 # 거감음봉 ①전일 대비 거래량 500%↑
GEO_DROP = 0.25                 # 거감음봉 ②당일 거래량 ≤ 전일 25% & 음봉
GEO_MA5_GAP = 0.03              # 거감음봉 ③5일선 이격 3% 이내
TURN_LOOKBACK = 2               # 224·100일선 돌파를 '전환'으로 보는 경과일 (D+0~D+2)


def _pct_from_prev(prev_close, close):
    """전일 종가 대비 등락률(%). 값이 이상하면 None."""
    try:
        prev_close, close = float(prev_close), float(close)
    except (TypeError, ValueError):
        return None
    if prev_close <= 0:
        return None
    return (close / prev_close - 1.0) * 100.0


_DAILY_CHANGE_CACHE = {}


def _daily_change_map(date_str):
    """data/{YYYYMMDD}.json 의 종목코드→KRX 등락률. 파일이 없으면 None.

    KRX 스냅샷 등락률과 FDR 일봉 종가로 계산한 등락률이 0.1~2.5%p 어긋나는 종목이 있어
    (예: 에스피소프트 2026-12-07 KRX +23.67% vs 일봉 +30.4%), 그날 카드에 달린 상한가
    판정과 같은 값을 우선 쓴다. 날짜별로 한 번만 읽는다.
    """
    # 날짜별로 한 번만 읽는다(없는 날짜의 None 도 캐시해 같은 날짜를 반복 조회하지 않는다).
    key = str(date_str)
    if key in _DAILY_CHANGE_CACHE:
        return _DAILY_CHANGE_CACHE[key]
    mapping = None
    path = os.path.join('data', f'{key}.json')
    if os.path.exists(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                payload = json.load(f)
            mapping = {str(s.get('code')): s.get('change')
                       for s in payload.get('stocks') or [] if isinstance(s, dict)}
        except (OSError, ValueError):
            mapping = None
    _DAILY_CHANGE_CACHE[key] = mapping
    return mapping


def _day_change_pct(rows, i, code=None):
    """use[i] 의 그날 등락률: 그날 KRX 파일 값 → 없으면 일봉 종가로 계산."""
    if rows and 0 <= i < len(rows):
        date_key = str(rows[i][0]).replace('-', '')
        daily = _daily_change_map(date_key)
        if daily and str(code) in daily:
            try:
                return float(daily[str(code)])
            except (TypeError, ValueError):
                pass
        if i >= 1:
            return _pct_from_prev(rows[i - 1][4], rows[i][4])
    return None


def count_consecutive_limit_up(rows, as_of=None, today_change=None, code=None):
    """기준일까지 며칠 연속 상한가였는지 센다(상한가가 아니면 0).

    기준일 판정은 카드의 상한가 배지와 같은 값(today_change, KRX 등락률)을 우선 쓰고,
    그 앞 거래일들은 그날 data/{date}.json 의 KRX 등락률을, 그 파일에 없으면 3년 일봉
    (data/history)의 종가/전일 종가로 센다(판정은 하루 단위로 한 소스만 쓴다).
    기준일 봉이 히스토리에 아직 없으면(히스토리 미갱신) 당일 등락률로 1일만 인정한다.
    전일 종가가 없는 신규상장은 그 앞으로 거슬러 셀 봉이 없어 1일을 넘지 않는다.
    """
    use = [r for r in (rows or []) if isinstance(r, list) and len(r) >= 6
           and (as_of is None or str(r[0]) <= str(as_of))]

    if today_change is None:
        if not use:
            return 0
        today_pct = _day_change_pct(use, len(use) - 1, code)
    else:
        try:
            today_pct = float(today_change)
        except (TypeError, ValueError):
            today_pct = None
    if today_pct is None or today_pct < UPPER_LIMIT_PCT:
        return 0

    count = 1
    # 기준일 봉이 히스토리에 있으면 그 앞 봉부터, 없으면 마지막 봉부터 거슬러 센다.
    has_ref_row = bool(use) and (as_of is None or str(use[-1][0]) == str(as_of))
    i = len(use) - 2 if has_ref_row else len(use) - 1
    while i >= 0:
        pct = _day_change_pct(use, i, code)
        if pct is None or pct < UPPER_LIMIT_PCT:
            break
        count += 1
        i -= 1
    return count


def _ma(closes, n):
    return round(sum(closes[-n:]) / n, 2) if len(closes) >= n else None


def _rolling_ma(closes, n):
    """각 날짜의 n일 이동평균(그날까지의 종가 기준). 앞쪽 n-1일은 None."""
    out, total = [None] * len(closes), 0.0
    for i, c in enumerate(closes):
        total += c
        if i >= n:
            total -= closes[i - n]
        if i >= n - 1:
            out[i] = total / n
    return out


def _classify_state(close, ma5, ma20, ma60, ma120, pos):
    """이평선/바닥 상태 판별(위에서부터 먼저 맞는 것 하나).

    바닥권      pos ≤ 25 이고 (종가 ≥ MA20 또는 5·20·60 이격 ≤ 3%)
    이평선 수렴  5·20·60 이격 ≤ 3%  또는  20·60·120 이격 ≤ 5%
    정배열      MA5 > MA20 > MA60 (MA120 있으면 MA60 ≥ MA120)
    조정        pos 30~85, 종가 ≤ MA20×1.02, MA20 > MA60, 종가 ≥ MA120×0.95
    추세 이탈   종가 < MA60 이고 (MA120 없거나 종가 < MA120)
    혼조        위 어디에도 해당 없음
    (이격 = 묶인 이평선 중 최대·최소 차이 ÷ 평균 × 100)
    """
    def spread(*vals):
        vals = [v for v in vals if v]
        if len(vals) < 3:
            return None
        base = sum(vals) / len(vals)
        return (max(vals) - min(vals)) / base * 100 if base else None

    sm = spread(ma5, ma20, ma60)     # 단기·중기 묶음 이격
    ml = spread(ma20, ma60, ma120)   # 중기·장기 묶음 이격
    converge = (sm is not None and sm <= 3.0) or (ml is not None and ml <= 5.0)

    if ma20 and pos <= 25 and (close >= ma20 or converge):
        return '바닥권'
    if converge:
        return '이평선 수렴'
    if ma5 and ma20 and ma60 and ma5 > ma20 > ma60 and (ma120 is None or ma60 >= ma120):
        return '정배열'
    if (ma20 and ma60 and 30 <= pos <= 85 and close <= ma20 * 1.02 and ma20 > ma60
            and (ma120 is None or close >= ma120 * 0.95)):
        return '조정'
    if ma60 and close < ma60 and (ma120 is None or close < ma120):
        return '추세 이탈'
    return '혼조'


def _ma_states(rows, min_rows=MA_MIN_ROWS, window=POS_WINDOW):
    """일봉 각 날짜의 이평선/바닥 상태 리스트(판정 불가한 앞부분은 None)."""
    closes = [float(r[4]) for r in rows]
    highs = [float(r[2]) for r in rows]
    lows = [float(r[3]) for r in rows]
    ma = {n: _rolling_ma(closes, n) for n in (5, 20, 60, 120)}
    states = [None] * len(rows)
    for i in range(min_rows - 1, len(rows)):
        lo_i = max(0, i - window + 1)
        hi, lo = max(highs[lo_i:i + 1]), min(lows[lo_i:i + 1])
        close = closes[i]
        pos = (close - lo) / (hi - lo) * 100 if hi > lo else 0.0
        states[i] = _classify_state(close, ma[5][i], ma[20][i], ma[60][i], ma[120][i], pos)
    return states


def _row_amount(rows, i):
    """i일의 거래대금(원) = 종가 × 거래량.

    예전에는 7번째 값이 없을 때 (고+저+종)/3 × 거래량으로 근사했는데, 그 값이 종가×거래량보다
    몇 % 커서 150억·500억 경계에서 판정이 뒤집혔다(실측 16일: 종가×거래량은 150억을 넘는데
    근사값이 150억 미만). 카드 배지는 이 함수를, 차트는 종가×거래량을 쓰고 있어서 서로도
    어긋났기 때문에 한 가지 식으로 통일한다.
    """
    r = rows[i]
    return float(r[4]) * float(r[5])


def _candle_kind(rows, i):
    """i일이 책의 150억봉·500억봉 4조건을 만족하면 '500억' / '150억', 아니면 None.

    ①거래대금 150억(500억) 이상 ②종가 ≥ 시가×1.09 ③고가 ≥ 전일종가×1.15
    ④고가 ≥ 저가×1.15 — 네 조건을 모두 만족해야 한다(p.85~86).
    """
    if i < 1 or i >= len(rows):
        return None
    prev_close = float(rows[i - 1][4])
    o, h, l, c = (float(rows[i][k]) for k in (1, 2, 3, 4))
    if o <= 0 or prev_close <= 0 or c <= 0:
        return None
    if c < o * CANDLE_MIN_BODY:
        return None
    if h < prev_close * CANDLE_HIGH_VS_PREV:
        return None
    if h < l * CANDLE_HIGH_VS_LOW:
        return None
    amount = _row_amount(rows, i)
    if amount >= CANDLE_500_EOK:
        return '500억'
    if amount >= CANDLE_150_EOK:
        return '150억'
    return None


def _rsi(closes, n=RSI_PERIOD):
    """Wilder RSI. 계산에 필요한 봉이 모자라면 None."""
    if len(closes) < n + 1:
        return None
    gain = loss = 0.0
    for i in range(1, n + 1):
        diff = closes[i] - closes[i - 1]
        gain += max(diff, 0.0)
        loss += max(-diff, 0.0)
    avg_g, avg_l = gain / n, loss / n
    for i in range(n + 1, len(closes)):
        diff = closes[i] - closes[i - 1]
        avg_g = (avg_g * (n - 1) + max(diff, 0.0)) / n
        avg_l = (avg_l * (n - 1) + max(-diff, 0.0)) / n
    if avg_l == 0:
        return 100.0 if avg_g > 0 else 50.0
    return 100 - 100 / (1 + avg_g / avg_l)


def _days_back(flags):
    """오래된→최신 순 bool 리스트에서 마지막 True가 며칠 전인지(오늘이면 0). 없으면 None."""
    for back, flag in enumerate(reversed(flags)):
        if flag:
            return back
    return None


def _follow_stats(rows, base, day):
    """0일차(base) 종가 대비 day일의 시초갭·위꼬리·종가 유지(p.86~88)."""
    base_close = float(rows[base][4])
    if base_close <= 0 or day <= base or day >= len(rows):
        return None
    o, h, c = float(rows[day][1]), float(rows[day][2]), float(rows[day][4])
    return {
        'date': str(rows[day][0]),
        'gap': round((o - base_close) / base_close * 100, 2),
        'high': round((h - base_close) / base_close * 100, 2),
        'keep': c >= base_close,
        'change': round((c - float(rows[day - 1][4])) / float(rows[day - 1][4]) * 100, 2)
        if float(rows[day - 1][4]) > 0 else None,
    }


def _trend_stage(closes, ma):
    """역배열 → 정배열 6단계(p.78~80) 진행도. 앞 단계부터 차례로 만족해야 단계가 올라간다.

    1 종가 > 5일선     2 5일선 > 20일선     3 5일선 > 60일선
    4 60일선 지지(종가 ≥ 60일선)            5 224일선 근접(종가 ≥ 224×0.97)
    6 224일선 돌파(종가 ≥ 224)
    """
    close = closes[-1]
    conds = [
        ma[5] is not None and close > ma[5],
        ma[5] is not None and ma[20] is not None and ma[5] > ma[20],
        ma[5] is not None and ma[60] is not None and ma[5] > ma[60],
        ma[60] is not None and close >= ma[60],
        ma[224] is not None and close >= ma[224] * 0.97,
        ma[224] is not None and close >= ma[224],
    ]
    stage = 0
    for ok in conds:
        if not ok:
            break
        stage += 1
    return stage


def compute_history_metrics(rows, as_of=None, today_change=None, code=None):
    """3년 일봉 → 그날 기준 이평선/바닥 상태 + 책(P0) 지표.

    rows: [[YYYY-MM-DD, 시, 고, 저, 종, 거래량(, 거래대금)], ...] (오래된 순)
    as_of: 'YYYY-MM-DD' — 이 날짜까지만 쓴다(백필에서 미래 데이터가 새지 않게).
    today_change: 기준일 KRX 등락률(%). 있으면 연속 상한가 판정의 첫날 값으로 쓴다.
    code: 종목코드 — 연속 상한가에서 그날 data/{date}.json 의 KRX 등락률을 먼저 본다.

    반환 키
      ma_state·ma5·ma20·ma60·ma100·ma120·ma224 — 이평선/바닥 상태
      ma224_state·cross224_d·cross224_gap_d·cross100_d·is_turn224 — 224-100 추세전환
      trend_stage — 정배열 6단계 진행도(0~6)
      rsi14·rsi_state — Wilder RSI(14)와 과매도/과매수
      is_150b·is_500b·candle_day·candle_kind·candle_date·candle_d1·candle_d2 — 150·500억봉 0/1/2일차
      geogam·geogam_d — 거감음봉(오늘 여부, 마지막 발생 경과일)
      consecutive_limit_up — 기준일까지 연속 상한가 일수(아니면 0)
    """
    use = [r for r in (rows or []) if isinstance(r, list) and len(r) >= 6]
    if as_of:
        use = [r for r in use if str(r[0]) <= str(as_of)]
    if len(use) < 2:
        return None

    closes = [float(r[4]) for r in use]
    highs = [float(r[2]) for r in use]
    lows = [float(r[3]) for r in use]
    vols = [float(r[5]) for r in use]
    n = len(use)
    today = n - 1
    close = closes[today]

    ma5, ma20, ma60, ma120 = (_ma(closes, 5), _ma(closes, 20), _ma(closes, 60), _ma(closes, 120))
    ma100, ma224 = _ma(closes, 100), _ma(closes, 224)
    hi, lo = max(highs), min(lows)
    pos = (close - lo) / (hi - lo) * 100 if hi > lo else 0.0
    state = _classify_state(close, ma5, ma20, ma60, ma120, pos) if n >= MA_MIN_ROWS else None

    # 224·100일선: 당일 상태 + 돌파·전환 경과일
    ma_series = {p: _rolling_ma(closes, p) for p in (5, 100, 224)}
    cross224, gap224, cross100 = [False] * n, [False] * n, [False] * n
    for i in range(1, n):
        prev_ma224, cur_ma224 = ma_series[224][i - 1], ma_series[224][i]
        if prev_ma224 and cur_ma224 and closes[i - 1] < prev_ma224 and closes[i] >= cur_ma224:
            cross224[i] = True
            if float(use[i][1]) > cur_ma224:      # 시가가 이미 224 위 → 갭 돌파
                gap224[i] = True
        prev_ma100, cur_ma100 = ma_series[100][i - 1], ma_series[100][i]
        if prev_ma100 and cur_ma100 and closes[i - 1] < prev_ma100 and closes[i] >= cur_ma100:
            cross100[i] = True

    cross224_d = _days_back(cross224)
    cross224_gap_d = _days_back(gap224)
    cross100_d = _days_back(cross100)

    # 마지막 돌파일과 그 직전 종가 — 배지 툴팁에서 '왜 224돌파인지'를 숫자로 확인할 수 있게.
    cross224_date = cross100_date = None
    cross224_prev_close = None
    if cross224_d is not None:
        j = n - 1 - cross224_d
        if 0 <= j < n:
            cross224_date = str(use[j][0])
            if j > 0:
                cross224_prev_close = float(use[j - 1][4])
    if cross100_d is not None:
        j = n - 1 - cross100_d
        if 0 <= j < n:
            cross100_date = str(use[j][0])

    ma224_state = None
    if ma224:
        if gap224[today]:
            ma224_state = '224갭돌파'
        elif cross224[today]:
            ma224_state = '224돌파'
        elif ma100 and close > ma224 and close < ma100:
            ma224_state = '224-100'                # 224 위·100 아래 = 책이 가장 좋아하는 전환 구간
        elif close >= ma224 and lows[today] <= ma224 * 1.01:
            ma224_state = '224지지'
        elif close < ma224 and highs[today] >= ma224:
            ma224_state = '224저항'
        else:
            ma224_state = '224 위' if close >= ma224 else '224 아래'

    is_turn224 = ma224_state in ('224갭돌파', '224돌파', '224-100') or any(
        d is not None and d <= TURN_LOOKBACK for d in (cross224_d, cross100_d))

    # 정배열 6단계 (판정에는 반올림 전 값을 쓴다)
    raw_ma = {p: (sum(closes[-p:]) / p if len(closes) >= p else None) for p in (5, 20, 60, 224)}
    trend_stage = _trend_stage(closes, raw_ma)

    # RSI(14)
    rsi14 = _rsi(closes, RSI_PERIOD)
    rsi_state = None
    if rsi14 is not None:
        if rsi14 <= 30:
            rsi_state = '과매도'
        elif rsi14 >= 70:
            rsi_state = '과매수'

    # 150억봉·500억봉 0/1/2일차 추적
    kinds = [_candle_kind(use, i) for i in range(n)]
    is_150b = kinds[today] in ('150억', '500억')
    is_500b = kinds[today] == '500억'
    candle_day = candle_kind = candle_date = candle_d1 = candle_d2 = None
    candle_amount = None
    for back in range(0, CANDLE_TRACK_DAYS + 1):
        i = today - back
        if i < 1:
            break
        if kinds[i]:
            candle_day, candle_kind, candle_date = back, kinds[i], str(use[i][0])
            candle_amount = _row_amount(use, i)   # 카드 툴팁에서 종가×거래량을 확인할 수 있게
            candle_d1 = _follow_stats(use, i, i + 1)
            candle_d2 = _follow_stats(use, i, i + 2)
            break

    # 거감음봉: 전일 거래량 500%↑ 다음 날, 거래량 25%↓ 음봉이 5일선에 붙어 나오는 자리(p.85)
    geo_flags = [False] * n
    for i in range(2, n):
        if vols[i - 2] <= 0 or vols[i - 1] <= 0:
            continue
        if vols[i - 1] < GEO_SURGE * vols[i - 2]:
            continue
        if vols[i] > GEO_DROP * vols[i - 1]:
            continue
        if closes[i] >= float(use[i][1]):          # 음봉이어야 한다
            continue
        ma5_i = ma_series[5][i]
        if ma5_i and abs(closes[i] / ma5_i - 1) <= GEO_MA5_GAP:
            geo_flags[i] = True

    return {
        'ma_state': state,
        'ma5': round(ma5, 2) if ma5 else None,
        'ma20': round(ma20, 2) if ma20 else None,
        'ma60': round(ma60, 2) if ma60 else None,
        'ma100': round(ma100, 2) if ma100 else None,
        'ma120': round(ma120, 2) if ma120 else None,
        'ma224': round(ma224, 2) if ma224 else None,
        'ma224_state': ma224_state,
        'cross224_d': cross224_d,
        'cross224_gap_d': cross224_gap_d,
        'cross224_date': cross224_date,
        'cross224_prev_close': round(cross224_prev_close, 2) if cross224_prev_close else None,
        'cross100_d': cross100_d,
        'cross100_date': cross100_date,
        'is_turn224': bool(is_turn224),
        'trend_stage': trend_stage,
        'rsi14': round(rsi14, 1) if rsi14 is not None else None,
        'rsi_state': rsi_state,
        'is_150b': bool(is_150b),
        'is_500b': bool(is_500b),
        'candle_day': candle_day,
        'candle_kind': candle_kind,
        'candle_date': candle_date,
        'candle_amount': int(round(candle_amount)) if candle_amount else None,
        'candle_d1': candle_d1,
        'candle_d2': candle_d2,
        'geogam': bool(geo_flags[today]),
        'geogam_d': _days_back(geo_flags),
        'consecutive_limit_up': count_consecutive_limit_up(use, as_of, today_change, code),
    }


METRIC_KEYS = ('ma_state', 'ma5', 'ma20', 'ma60', 'ma100', 'ma120', 'ma224',
               'ma224_state', 'cross224_d', 'cross224_gap_d', 'cross224_date',
               'cross224_prev_close', 'cross100_d', 'cross100_date', 'is_turn224',
               'trend_stage', 'rsi14', 'rsi_state',
               'is_150b', 'is_500b', 'candle_day', 'candle_kind', 'candle_date',
               'candle_amount', 'candle_d1', 'candle_d2', 'geogam', 'geogam_d',
               'consecutive_limit_up')


def attach_history_metrics(stocks, date_str):
    """각 종목의 data/history/{code}.json 을 읽어 date_str 기준 이평선/바닥 상태를 붙인다."""
    as_of = datetime.strptime(str(date_str), '%Y%m%d').strftime('%Y-%m-%d')
    filled = 0
    for s in stocks or []:
        data = _read_history(str(s['code']))
        metrics = (compute_history_metrics(data['rows'], as_of, s.get('change'), s.get('code'))
                   if data else None)
        for k in METRIC_KEYS:
            s.pop(k, None)
        if not metrics:
            continue
        s.update(metrics)
        filled += 1
    print(f"✓ 이평선/바닥 상태 {filled}/{len(stocks or [])}종목 계산")
    return filled


# ── 주도주 판정 ────────────────────────────────────────────────────────────
# 같은 재료를 2종목 이상이 공유할 때만 그 재료의 '주도주'를 뽑는다. 재료를 혼자
# 말한 종목까지 주도주로 치면 상승 종목 거의 전부가 왕관을 달아 의미가 없어진다.
LEADER_MIN_STOCKS = 2


def attach_leaders(stocks):
    """재료별 거래대금 1위 종목을 그 재료의 주도주로 표시한다.

    대상: 당일 상승 마감(change > 0) 종목. 재료는 today_materials(한 종목이 같은 재료를
    두 번 세지 않게 중복 제거). 동률이면 등락률이 큰 쪽을 주도주로 본다.
    결과: is_leader(True/False) · leader_materials([재료…]) · leader_reason(카드 툴팁 문장)
    """
    from collections import defaultdict

    def num(value):
        try:
            v = float(value)
        except (TypeError, ValueError):
            return 0.0
        return v if v == v else 0.0  # NaN 방어

    for s in stocks or []:
        s['is_leader'] = False
        s['leader_materials'] = []
        s['leader_reason'] = None

    groups = defaultdict(list)
    for s in stocks or []:
        if num(s.get('change')) <= 0:
            continue
        for label in dict.fromkeys(s.get('today_materials') or []):
            groups[label].append(s)

    picks = defaultdict(list)  # id(종목) → [(재료, 재료 안 종목수, 거래대금)]
    for label, members in groups.items():
        if len(members) < LEADER_MIN_STOCKS:
            continue
        best = max(members, key=lambda x: (num(x.get('amount')), num(x.get('change'))))
        picks[id(best)].append((label, len(members), num(best.get('amount'))))

    leaders = 0
    for s in stocks or []:
        found = picks.get(id(s))
        if not found:
            continue
        found.sort(key=lambda t: (-t[2], t[0]))
        s['is_leader'] = True
        s['leader_materials'] = [label for label, _, _ in found]
        s['leader_reason'] = ' · '.join(
            f"{label} 거래대금 1위({int(round(amt)):,}억, {n}종목 중)" for label, n, amt in found)
        leaders += 1

    leader_groups = sum(1 for m in groups.values() if len(m) >= LEADER_MIN_STOCKS)
    print(f"✓ 주도주 {leaders}종목 / 재료 {leader_groups}개(상승 종목 공유 재료 기준)")
    return leaders


def find_past_eruptions(rows, ma_states=None):
    """3년 일봉에서 '바닥권·이평선 수렴·조정' 상태였던 날 상한가/1,000만주가 터진 날을 찾는다.

    연속된 날(주말·휴장으로 2거래일까지 벌어진 경우 포함)은 한 이벤트로 묶고,
    묶음 안에서 거래량이 가장 큰 날을 대표일로 삼는다(그날 뉴스가 가장 많다).
    """
    use = [r for r in (rows or []) if isinstance(r, list) and len(r) >= 6]
    if len(use) < 2:
        return []
    states = ma_states if ma_states is not None else _ma_states(use)

    days = []
    for i in range(1, len(use)):
        prev, cur = float(use[i - 1][4]), float(use[i][4])
        if prev <= 0:
            continue
        change = (cur - prev) / prev * 100
        triggers = []
        if change >= UPPER_LIMIT_PCT:
            triggers.append('상한가')
        if float(use[i][5]) >= BIG_VOLUME_SHARES:
            triggers.append('1,000만주+')
        if triggers and states[i] in ('바닥권', '이평선 수렴', '조정'):
            days.append({'i': i, 'date': str(use[i][0]), 'triggers': triggers,
                         'state': states[i], 'volume': float(use[i][5]),
                         'change': round(change, 2)})

    groups = []
    for d in days:
        if groups and d['i'] - groups[-1][-1]['i'] <= 2:
            groups[-1].append(d)
        else:
            groups.append([d])

    events = []
    for group in groups:
        rep = max(group, key=lambda x: (x['volume'], x['i']))
        triggers = []
        for d in group:
            for t in d['triggers']:
                if t not in triggers:
                    triggers.append(t)
        events.append({
            'date': rep['date'],
            'trigger': '·'.join(triggers),
            'ma_context': rep['state'],
            'volume': int(rep['volume']),
            'change': rep['change'],
        })
    events.sort(key=lambda e: e['date'], reverse=True)
    return events


# ── 재료 키워드 ─────────────────────────────────────────────────────────────
# 오늘 뉴스 제목에서 '무엇 때문에 움직였나'(재료)를 뽑고, 과거 분출일 뉴스와
# 같은 재료가 등장했는지 대조할 때 쓰는 사전. (라벨, [표기 변형들])
MATERIAL_KEYWORDS = [
    ('로봇', ['로봇', '휴머노이드', '로보틱스', '감속기', '액추에이터', '협동로봇', '자율주행로봇']),
    ('AI', ['ai', '인공지능', '챗gpt', '생성형', 'llm', '데이터센터', 'gpu', '온디바이스', '피지컬 ai', '에이전트']),
    ('반도체', ['반도체', 'hbm', 'dram', '낸드', '파운드리', '웨이퍼', 'cxl', 'fc-bga', '후공정', '패키징']),
    ('보안', ['보안', '양자암호', '양자내성', 'pqc', '해킹', '랜섬웨어', '제로트러스트', '딥페이크']),
    ('임상', ['임상', '1상', '2상', '3상', '식약처']),
    ('신약', ['신약', '치료제', '항암', '바이오시밀러', '기술수출', '품목허가', '적응증', 'fda']),
    ('비만치료제', ['비만', 'glp-1', '위고비', '다이어트']),
    ('2차전지', ['2차전지', '이차전지', '배터리', '전고체', '양극재', '음극재', '리튬', 'ess']),
    ('방산', ['방산', '방위산업', 'k방산', '미사일', '방사청', '전투기', '레이더', '탄약', '군수', '함정', 'mro']),
    ('원전', ['원전', 'smr', '원자력', '사용후핵연료']),
    ('전력설비', ['전력', '변압기', '송전', '전력망', '변전', '전선', '한전']),
    ('조선', ['조선', '선박', 'lng선', '해양플랜트', '크루즈']),
    ('우주', ['우주', '위성', '발사체', '누리호', '스페이스x']),
    ('자율주행', ['자율주행', '로보택시', 'adas', '전장부품']),
    ('게임', ['게임', '신작', '퍼블리싱']),
    ('엔터', ['엔터', 'k팝', '공연', '웹툰']),
    ('가상자산', ['비트코인', '가상자산', '스테이블코인', '블록체인', '암호화폐', '디지털자산']),
    ('화장품', ['화장품', '뷰티', 'k뷰티', '더마']),
    ('유상증자', ['유상증자', '유증']),
    ('무상증자', ['무상증자', '무증']),
    ('전환사채', ['전환사채', '신주인수권', 'cb 발행', '사채']),
    ('수주', ['수주', '공급계약', '계약 체결', '계약체결', '납품', '수주잔고']),
    ('인수합병', ['인수', '합병', '경영권 인수']),
    ('최대주주', ['최대주주', '지분 취득', '지분 확대']),
    ('실적', ['실적', '영업이익', '흑자전환', '어닝', '매출']),
    ('증설', ['증설', '공장 신설', '생산능력', '캐파']),
    ('태양광', ['태양광', '풍력', '수소', '연료전지', '신재생']),
    ('철강·원자재', ['철강', '구리', '니켈', '희토류', '원자재', '광산']),
]

# 재료 대조에서는 빼는 일반 언론·등락 표현(오탐 방지)
MATERIAL_STOPWORDS = (
    '특징주', '급등', '급락', '상한가', '하한가', '강세', '약세', '주가', '종가', '마감', '장중',
    '상승', '하락', '최고가', '신고가', '거래량', '거래대금', '목표가', '매수', '매도',
    '순매수', '순매도', '시황', '코스피', '코스닥', '테마', '관련주', '종목', '투자',
)

# 재료가 기사 제목에 있어도, 그 기사가 '주가가 움직인 까닭'인지 보는 단서.
# 기업 홍보성 기사(사내 행사·복지·프로그램 운영 등)를 걸러내기 위해 제목에 이 말이 있어야 인정한다.
MATERIAL_CONTEXT_WORDS = (
    '급등', '급락', '상승', '하락', '강세', '약세', '수주', '계약', '공급', '납품', '실적',
    '전망', '목표가', '매수', '매도', '상한가', '하한가', '신고가', '최고가', '수혜', '기대',
    '호재', '악재', '랠리', '돌파', '폭등', '폭락', '반등', '순매수', '순매도', '임상', '승인',
    '허가', '유상증자', '합병', '인수', '개발 완료', '출시', '증설', '선정', '수출', '진출',
    '협력', '양산', '생산', '올라', '오른', '뛰', '확보', '↑', '↓',
)

_VARIANT_RE_CACHE = {}


def _variant_re(v):
    """영문·숫자 약어는 단어 경계로, 한글은 그대로 부분 일치시킨다."""
    if v in _VARIANT_RE_CACHE:
        return _VARIANT_RE_CACHE[v]
    if re.fullmatch(r'[a-z0-9][a-z0-9 .\-]*', v):
        pattern = re.compile(r'(?<![a-z0-9])' + re.escape(v) + r'(?![a-z0-9])')
    else:
        pattern = re.compile(re.escape(v))
    _VARIANT_RE_CACHE[v] = pattern
    return pattern


def _material_context_ok(title):
    """분출일 기사가 실제로 '주가 재료'인지 — 홍보성 기사 제목을 걸러낸다."""
    t = str(title or '')
    return any(w in t for w in MATERIAL_CONTEXT_WORDS)


def _material_hits(text, only=None):
    """글에서 걸리는 재료 라벨 목록(사전 순서 유지)."""
    t = str(text or '').lower()
    if not t:
        return []
    hits = []
    for label, variants in MATERIAL_KEYWORDS:
        if only is not None and label not in only:
            continue
        if any(_variant_re(v).search(t) for v in variants):
            hits.append(label)
    return hits


def extract_materials(titles, name):
    """오늘 종목 뉴스 제목들에서 실질 재료 라벨을 뽑는다(많이 언급된 순).

    종목명·일반 언론용어·등락 표현은 지우고 사전의 재료 키워드만 남긴다.
    """
    text = ' '.join(str(t or '') for t in titles or []).lower()
    for n in sorted({str(name or '').lower(), str(name or '').replace(' ', '').lower()},
                    key=len, reverse=True):
        if n:
            text = text.replace(n, ' ')
    for w in MATERIAL_STOPWORDS:
        text = text.replace(w.lower(), ' ')

    counts = {}
    for label, variants in MATERIAL_KEYWORDS:
        c = sum(1 for v in variants if _variant_re(v).search(text))
        if c:
            counts[label] = c
    return [label for label, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))][:6]


# ── 날짜별 시장 시황(지수 + 마감 시황 뉴스) ────────────────────────────────
INDEX_SYMBOLS = [('코스피', 'KS11'), ('코스닥', 'KQ11'), ('원/달러', 'USD/KRW')]
MARKET_NEWS_QUERIES = ('코스피 마감 시황', '코스닥 마감', '증시 마감', '코스피 마감')
MARKET_SKIP = ('개장시황', '개장 시황', '뉴욕증시', '뉴욕 증시', '도쿄증시', '상하이', '유럽증시',
               '코스피200 선물', '선물 마감')
MARKET_SECTOR_LABELS = ('반도체', 'AI', '로봇', '2차전지', '방산', '원전', '전력설비', '조선',
                        '바이오', '신약', '임상', '가상자산', '화장품', '게임', '엔터', '철강·원자재',
                        '자동차', '자율주행', '우주', '태양광', '보안', '건설')


def _json_safe(obj):
    """NaN·Infinity는 표준 JSON에 없다(브라우저 JSON.parse 실패 원인). None으로 바꾼다."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


def get_index_quotes(date_str):
    """그 거래일 코스피·코스닥·원/달러 종가와 등락률. 조회 안 되면 그 항목은 빠진다."""
    end = datetime.strptime(str(date_str), '%Y%m%d')
    start = (end - timedelta(days=20)).strftime('%Y-%m-%d')
    end_s = end.strftime('%Y-%m-%d')
    out = []
    for label, symbol in INDEX_SYMBOLS:
        try:
            df = fdr.DataReader(symbol, start, end_s)
        except Exception as e:
            print(f"  지수 조회 실패 ({symbol}): {type(e).__name__}: {e}")
            continue
        if df is None or len(df) == 0 or 'Close' not in df.columns:
            continue
        stamps = [d.strftime('%Y-%m-%d') if hasattr(d, 'strftime') else str(d)[:10] for d in df.index]
        if end_s not in stamps:
            continue
        i = stamps.index(end_s)
        close = float(df['Close'].iloc[i])
        if not math.isfinite(close):
            continue
        prev = float(df['Close'].iloc[i - 1]) if i > 0 else None
        if prev is not None and not math.isfinite(prev):
            prev = None
        change = round((close - prev) / prev * 100, 2) if prev else None
        if change is not None and not math.isfinite(change):
            change = None
        out.append({'name': label, 'symbol': symbol,
                    'close': round(close, 2), 'change_pct': change})
    return out


def _rss_items(query, retries=3):
    """구글 뉴스 RSS → [{title,url,pub}]. 한도(429)·서버 오류면 기다렸다 다시 묻고,
    끝까지 안 되면 None(=결과를 모른다)을 돌려준다. None은 '기사 없음'과 다르다."""
    url = f'https://news.google.com/rss/search?q={quote(query)}&hl=ko&gl=KR&ceid=KR:ko'
    for attempt in range(retries):
        try:
            res = requests.get(url, headers=NEWS_HEADERS, timeout=15)
        except Exception as e:
            print(f"    RSS 오류 ({type(e).__name__}: {e}, {query[:40]})")
            res = None
        if res is not None and res.status_code == 200:
            try:
                root = ET.fromstring(res.content)
            except Exception as e:
                print(f"    RSS 파싱 오류 ({type(e).__name__}, {query[:40]})")
                return None
            items, seen = [], set()
            for it in root.findall('.//item'):
                title = _clean_title(it.findtext('title'))
                link = (it.findtext('link') or '').strip()
                if not title or not link or link in seen:
                    continue
                seen.add(link)
                items.append({'title': title, 'url': link, 'pub': (it.findtext('pubDate') or '').strip()})
            return items
        status = res.status_code if res is not None else 'timeout'
        if attempt < retries - 1:
            wait = 4 * (attempt + 1) + random.uniform(0, 2)
            print(f"    RSS {status} ({query[:40]}) → {wait:.0f}초 뒤 재시도")
            time.sleep(wait)
            continue
        print(f"    RSS {status} ({query[:40]}) → 건너뜀(다음 실행에서 재시도)")
    return None


def _kst_date(pub):
    """RSS pubDate(GMT) → 한국 시간 datetime. 못 읽으면 None."""
    try:
        t = parsedate_to_datetime(pub)
    except (TypeError, ValueError):
        return None
    if t.tzinfo is not None:
        t = t.astimezone(timezone(timedelta(hours=9))).replace(tzinfo=None)
    return t


def _news_key(title):
    return re.sub(r'[^0-9a-z가-힣]', '', str(title or '').lower())


def _title_tokens(title):
    """비슷한 제목(같은 내용 다른 매체)을 걸러내기 위한 단어 집합."""
    t = re.sub(r'\[[^\]]*\]', ' ', str(title or ''))
    t = re.sub(r'[^0-9a-z가-힣 ]', ' ', t.lower())
    return {w for w in t.split() if len(w) >= 2}


def get_market_news(date_str, limit=4):
    """그날 장 마감(15:00 KST 이후) 보도된 시황 기사 제목·링크.

    같은 뉴스를 여러 매체가 받아쓴 제목이 대부분이라, 단어가 절반 이상 겹치는
    기사는 건너뛰고 서로 다른 각도의 기사(지수·수급·코스닥 등)를 고른다.
    """
    day = datetime.strptime(str(date_str), '%Y%m%d')
    after = day.strftime('%Y-%m-%d')
    before = (day + timedelta(days=1)).strftime('%Y-%m-%d')
    scored, seen = [], set()
    for base in MARKET_NEWS_QUERIES:
        found = _rss_items(f'{base} after:{after} before:{before}')
        if not found:
            continue
        for item in found:
            t = item['title']
            if any(w in t for w in MARKET_SKIP):
                continue
            if not any(w in t for w in ('마감', '시황', '증시', '코스피', '코스닥')):
                continue
            kst = _kst_date(item['pub'])
            if not kst or kst.date() != day.date() or kst.hour < 15:
                continue
            key = _news_key(t)
            if not key or key in seen:
                continue
            seen.add(key)
            score = 0
            if '마감시황' in t or '마감 시황' in t:
                score += 4
            elif '마감' in t:
                score += 3
            elif '시황' in t:
                score += 1
            if '코스피' in t:
                score += 2
            if '%' in t:
                score += 1
            scored.append((score, item['pub'], item))
    scored.sort(key=lambda x: (-x[0], x[1]))

    picked, picked_tokens = [], []
    for _, _, item in scored:
        toks = _title_tokens(item['title'])
        if toks and any(len(toks & prev) / len(toks | prev) >= 0.45 for prev in picked_tokens):
            continue
        picked.append(dict(item))
        picked_tokens.append(toks)
        if len(picked) >= limit:
            break
    return picked


def rising_material_counts(stocks, limit=6):
    """필터를 통과해 상승 마감한 종목(change > 0)들의 today_materials 집계.

    '오늘 시장이 왜 올랐나'가 아니라 '우리 필터에 걸린 종목들이 무슨 재료로 올랐나'를
    보여주기 위한 값이라, 시황 뉴스의 섹터와 따로 센다. 한 종목이 같은 재료를 두 번
    세지 않도록 재료 목록은 중복을 지우고 센다.
    """
    counts, rising = {}, 0
    for s in stocks or []:
        try:
            chg = float(s.get('change'))
        except (TypeError, ValueError):
            chg = 0.0
        if chg <= 0:
            continue
        rising += 1
        for label in dict.fromkeys(s.get('today_materials') or []):
            counts[label] = counts.get(label, 0) + 1
    items = [{'label': k, 'count': v}
             for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))][:limit]
    return {'rising_stock_count': rising, 'items': items}


def get_market_summary(date_str, stocks=None):
    """data/{date}.json 의 market_summary — 지수·마감 뉴스·한 줄 요약 + 상승 종목 공통 재료."""
    indices = get_index_quotes(date_str)
    news = get_market_news(date_str)

    titles = ' '.join(n['title'] for n in news)
    sectors = [label for label in MARKET_SECTOR_LABELS if _material_hits(titles, only={label})
               or label in titles]
    sectors = list(dict.fromkeys(sectors))[:4]

    flow = []
    # 수급 문장은 한 기사 안에서 말한 것만 인정한다(여러 기사 제목을 한데 붙이면
    # 서로 다른 날/다른 매체의 '순매수'와 '순매도'가 섞인다). 가장 앞 기사부터 본다.
    for item in news:
        t = item['title']
        found_flow = []
        for who in ('외국인', '기관', '개인'):
            if who not in t:
                continue
            if '순매수' in t:
                found_flow.append(f'{who} 순매수')
            elif '순매도' in t:
                found_flow.append(f'{who} 순매도')
        if found_flow:
            flow = found_flow
            break

    parts = []
    kospi = next((i for i in indices if i['name'] == '코스피'), None)
    if kospi and kospi.get('change_pct') is not None:
        chg = kospi['change_pct']
        parts.append('상승 마감' if chg > 0 else '하락 마감' if chg < 0 else '보합 마감')
    if sectors:
        parts.append('재료 ' + '·'.join(sectors))
    if flow:
        parts.append('·'.join(dict.fromkeys(flow)))
    summary = ' · '.join(parts)

    rising = rising_material_counts(stocks) if stocks is not None else {
        'rising_stock_count': None, 'items': []}
    top_rising = '·'.join(f"{m['label']}({m['count']})" for m in rising['items'][:4])

    print(f"✓ 시장 시황: 지수 {len(indices)}개 / 마감 뉴스 {len(news)}건"
          + (f" / 재료 {', '.join(sectors)}" if sectors else '')
          + (f" / 상승종목 재료 {top_rising}" if top_rising else ''))
    return {
        'indices': indices,
        'summary': summary,
        'sectors': sectors,
        'flows': list(dict.fromkeys(flow)),
        'news': news,
        'rising_stock_count': rising['rising_stock_count'],
        'rising_materials': rising['items'],
    }


# ── 과거 분출일 뉴스 캐시 + 오늘 재료와 대조 ───────────────────────────────
# 구글 뉴스 RSS 조회는 느리고 한도가 있어서, (종목, 이벤트 날짜) 단위로 결과를
# data/event_news_cache.json 에 영구 저장한다. 한 번 조회한 날짜는 다음 실행부터
# 재요청 없이 캐시만 읽는다(빈 결과도 캐시해 계속 다시 묻지 않는다).
EVENT_NEWS_CACHE = os.path.join('data', 'event_news_cache.json')
EVENT_CACHE_VERSION = 1
EVENT_NEWS_LIMIT = 12
EVENT_WINDOW_BEFORE = 4   # 분출일 앞 4일
EVENT_WINDOW_AFTER = 3    # 분출일 뒤 3일


def _load_event_cache(path=EVENT_NEWS_CACHE):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict) or not isinstance(data.get('events'), dict):
        data = {'version': EVENT_CACHE_VERSION, 'events': {}}
    data.setdefault('version', EVENT_CACHE_VERSION)
    data.setdefault('events', {})
    return data


def _save_event_cache(cache, path=EVENT_NEWS_CACHE):
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(cache, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, path)


def _about_stock(title, name):
    """제목이 그 종목 이야기인지(구글 RSS는 본문 일치도 돌려주므로 제목으로 거른다)."""
    key = str(name or '').replace(' ', '').lower()
    return bool(key) and key in str(title or '').replace(' ', '').lower()


def _fetch_event_news(name, date_str, materials=None):
    """분출일 앞뒤 뉴스 중 '그 종목' 기사만. 재료 키워드가 있으면 한 번 더 좁혀 묻는다.

    조회 자체가 실패하면 None(캐시하지 않음), 조회는 됐는데 기사가 없으면 []를 돌려준다.
    """
    day = datetime.strptime(date_str, '%Y-%m-%d')
    after = (day - timedelta(days=EVENT_WINDOW_BEFORE)).strftime('%Y-%m-%d')
    before = (day + timedelta(days=EVENT_WINDOW_AFTER)).strftime('%Y-%m-%d')
    items, seen = [], set()

    def add(found):
        for it in found or []:
            kst = _kst_date(it['pub'])
            if not kst:
                continue
            if not (day - timedelta(days=EVENT_WINDOW_BEFORE)
                    <= kst <= day + timedelta(days=EVENT_WINDOW_AFTER + 1)):
                continue
            if not _about_stock(it['title'], name):
                continue
            key = _news_key(it['title'])
            if not key or key in seen:
                continue
            seen.add(key)
            items.append({'title': it['title'], 'url': it['url']})

    found = _rss_items(f'{name} after:{after} before:{before}')
    if found is None:
        return None
    add(found)
    # 종목 기사가 하나도 안 잡혔고 오늘 재료가 있으면, 재료 키워드로 한 번 더 찾는다.
    if not items and materials:
        variants = []
        for label in materials[:3]:
            for lab, vs in MATERIAL_KEYWORDS:
                if lab == label:
                    variants.extend(vs[:2])
        if len(variants) >= 2:
            time.sleep(0.4)
            add(_rss_items(f'{name} ({variants[0]} OR {variants[1]}) after:{after} before:{before}'))
    return items[:EVENT_NEWS_LIMIT]


def attach_same_material_events(stocks, date_str, cache_path=EVENT_NEWS_CACHE,
                                save_every=20):
    """오늘 재료가 과거 분출일 뉴스에도 등장했는지 대조해 same_material_events 를 붙인다."""
    cache = _load_event_cache(cache_path)
    events_cache = cache['events']
    new_entries, fetched, saved, matched_stocks, matched_events = 0, 0, 0, 0, 0
    as_of = datetime.strptime(str(date_str), '%Y%m%d').strftime('%Y-%m-%d')

    for s in stocks or []:
        code = str(s['code'])
        materials = s.get('today_materials') or []
        s['same_material_events'] = []
        if not materials:
            continue
        data = _read_history(code)
        if not data or not data['rows']:
            continue
        past = find_past_eruptions(data['rows'])
        if not past:
            continue

        found = []
        for ev in past:
            if ev['date'] >= as_of:
                continue  # 오늘(기준일) 터진 것은 '과거' 이력이 아니다
            key = f"{code}|{ev['date']}"
            if key in events_cache:
                items = events_cache[key].get('items') or []
            else:
                items = _fetch_event_news(s['name'], ev['date'], materials)
                if items is None:
                    # 조회 실패(한도·타임아웃) — 빈 결과로 캐시하지 않고 다음 실행에 다시 묻는다.
                    time.sleep(2)
                    continue
                events_cache[key] = {'items': items}
                new_entries += 1
                fetched += 1
                time.sleep(0.6 + random.uniform(0, 0.4))
                if new_entries - saved >= save_every:
                    _save_event_cache(cache, cache_path)
                    saved = new_entries
            if not items:
                continue

            best, best_hits = None, []
            for it in items:
                if not _material_context_ok(it['title']):
                    continue  # 사내 행사·프로그램 같은 홍보성 기사는 재료 근거로 안 쓴다
                hits = _material_hits(it['title'], only=set(materials))
                if hits and len(hits) > len(best_hits):
                    best, best_hits = it, hits
            if not best:
                continue
            found.append({
                'date': ev['date'],
                'trigger': ev['trigger'],
                'ma_context': ev['ma_context'],
                'matched_keywords': best_hits,
                'news_title': best['title'],
                'news_url': best['url'],
            })

        if found:
            s['same_material_events'] = found[:12]
            matched_stocks += 1
            matched_events += len(found)

    if new_entries > saved:
        _save_event_cache(cache, cache_path)
    print(f"✓ 동일재료 과거분출: 뉴스 {fetched}건 조회(캐시 {len(events_cache)}개 유지) / "
          f"{matched_stocks}종목 {matched_events}건 매칭")
    return matched_stocks


def git_commit_and_push(commit_msg):
    """변경이 있을 때만 커밋하고, rebase 후 푸시한다(실패한 일은 성공으로 말하지 않는다).

    1) git add -A
    2) 스테이지된 변경이 있을 때만 git commit (커밋 실패는 중단)
    3) git pull --rebase --autostash origin main (실패하면 rebase --abort 하고 원인 출력)
    4) git push origin main (returncode 0 일 때만 성공 메시지)
    반환: 푸시까지 끝났으면 True, 어느 단계에서든 실패하면 False.
    """
    def run_git(*args):
        return subprocess.run(['git', *args], capture_output=True, text=True)

    # GitHub Actions 체크아웃에는 user.name/email 이 없어 커밋이 실패한다.
    # 워크플로의 'Commit and push' 단계와 같은 값을 -c 로 넘겨 스크립트 혼자서도 커밋되게 한다.
    commit_identity = []
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        commit_identity = ['-c', 'user.name=GitHub Actions', '-c', 'user.email=action@github.com']

    added = run_git('add', '-A')
    if added.returncode != 0:
        print(f"✗ git add 실패: {added.stderr.strip() or added.stdout.strip()}")
        return False

    staged = run_git('diff', '--cached', '--quiet')  # 변경 있으면 1
    if staged.returncode == 1:
        committed = run_git(*commit_identity, 'commit', '-m', str(commit_msg))
        if committed.returncode != 0:
            print(f"✗ git commit 실패: {committed.stderr.strip() or committed.stdout.strip()}")
            return False
        print(f"✓ 커밋: {commit_msg}")
    elif staged.returncode != 0:
        print(f"✗ 스테이지 변경 확인 실패: {staged.stderr.strip() or staged.stdout.strip()}")
        return False
    else:
        print("• 커밋할 변경 없음")

    pulled = run_git('pull', '--rebase', '--autostash', 'origin', 'main')
    if pulled.returncode != 0:
        # rebase 가 실제로 시작된 경우에만 되돌린다(그냥 네트워크/원격 오류면 되돌릴 것이 없다).
        if os.path.exists('.git/rebase-merge') or os.path.exists('.git/rebase-apply'):
            aborted = run_git('rebase', '--abort')
            print("• git rebase --abort " + ("완료" if aborted.returncode == 0 else
                                          f"실패: {aborted.stderr.strip() or aborted.stdout.strip()}"))
        print("✗ git pull --rebase 실패 — 푸시하지 않았다:"
              f"\n{pulled.stderr.strip() or pulled.stdout.strip()}")
        return False

    pushed = run_git('push', 'origin', 'main')
    if pushed.returncode != 0:
        print(f"✗ git push 실패 — GitHub에 올라가지 않았다:\n{pushed.stderr.strip() or pushed.stdout.strip()}")
        return False
    print("✓ GitHub 업로드 완료")
    return True


def run(date_str=None, push=True):
    print("종목 목록 불러오는 중...")
    listing, date = load_listing('KRX', prefer_date=date_str)
    print(f"데이터 기준일: {date}")

    if 'MarketId' not in listing.columns:
        raise KeyError(f"MarketId 컬럼이 없습니다 / 실제 컬럼: {list(listing.columns)}")

    kospi = listing[listing['MarketId'] == 'STK'].copy()
    kospi['Market'] = 'KOSPI'
    kosdaq = listing[listing['MarketId'] == 'KSQ'].copy()
    kosdaq['Market'] = 'KOSDAQ'

    df = prepare_listing(kospi, kosdaq)

    print(f"전체 종목수: {len(df)}")

    # 시가총액 1000억 이상
    df_filtered = df[df['mktcap_억'] >= 1000].copy()
    print(f"시가총액 1000억 이상: {len(df_filtered)}개")

    # 특징주 필터
    upper = set(df_filtered[df_filtered['change_pct'] >= 29.5]['code'])
    high_vol = set(df_filtered[df_filtered['volume_만주'] >= 1000]['code'])
    high_amt = set(df_filtered[df_filtered['amount_억'] >= 500]['code'])
    # 책의 150억봉 4조건도 수집 대상이다(기존 세 트리거에 OR).
    # 이게 없으면 150억봉의 47%가 목록에 못 들어와 필터가 반쪽이 된다(보고서 실측).
    candles = book_candle_codes(df_filtered)

    print(f"상한가: {len(upper)}개 / 거래량: {len(high_vol)}개 / 거래대금: {len(high_amt)}개 "
          f"/ 150억봉: {len(candles)}개")

    featured_codes = upper | high_vol | high_amt | candles
    featured = df_filtered[df_filtered['code'].isin(featured_codes)].copy()
    print(f"특징주 총: {len(featured)}개")

    if len(featured) > 260:
        print(f"⚠️ 특징주 {len(featured)}개 → 거래대금 상위 260개로 제한")
        featured = featured.nlargest(260, 'amount_억')

    print(f"뉴스 수집 중... ({len(featured)}개 종목)")
    stocks = []
    empty_news = 0
    for i, (_, row) in enumerate(featured.iterrows()):
        news = get_news(row['name'], date_str)
        if not news:
            empty_news += 1
        print(f"  [{i+1}/{len(featured)}] {row['name']} — 뉴스 {len(news)}건")
        time.sleep(0.2)
        stocks.append({
            'code': str(row['code']),
            'name': str(row['name']),
            'market': str(row['market']),
            'price': int(row['price']),
            'change': float(row['change_pct']),
            'volume': float(row['volume_만주']),
            'amount': int(row['amount_억']),
            'mktcap': int(row['mktcap_억']),
            'news': news,
            # 뉴스에서 뽑은 '오늘의 재료' — 과거 분출일 뉴스와 대조하는 기준이 된다.
            'today_materials': extract_materials([n.get('title') for n in news], row['name']),
        })

    # 차트용 3년 일봉 (data/history/{code}.json, index.json)
    update_histories(stocks, date)

    # 오늘의 이평선/바닥 상태
    attach_history_metrics(stocks, date)

    # 연속 상한가·재료별 주도주 판정
    attach_leaders(stocks)

    # 과거 3년 중 바닥/조정 이평선에서 상한가·1,000만주가 터진 날의 뉴스를 찾아
    # 오늘 재료와 같은 재료였는지 대조한다(뉴스 조회는 data/event_news_cache.json 캐시).
    attach_same_material_events(stocks, date)

    # 날짜별 시장 시황 (코스피·코스닥 지수 + 마감 시황 뉴스 + 한 줄 요약)
    market_summary = get_market_summary(date, stocks)

    # JSON 저장
    os.makedirs('data', exist_ok=True)
    json_path = f'data/{date}.json'
    with open(json_path, 'w', encoding='utf-8') as f:
        json.dump(_json_safe({'date': date, 'stocks': stocks, 'market_summary': market_summary}),
                  f, ensure_ascii=False, allow_nan=False)
    print(f"✓ {json_path} 저장 완료 ({len(stocks)}개 종목)")

    # 날짜 목록 업데이트
    dates_path = 'data/dates.json'
    if os.path.exists(dates_path):
        with open(dates_path, 'r', encoding='utf-8') as f:
            dates = json.load(f)
    else:
        dates = []
    if date not in dates:
        dates.append(date)

    # 최신 데이터를 받은 경우에만, 데이터 날짜와 다른 '오늘' 파일(라벨이 틀린 파일)을 정리한다.
    # 날짜를 지정해 백필할 때는 오늘 파일을 건드리지 않는다.
    if not date_str:
        kst_today = (datetime.utcnow() + timedelta(hours=9)).strftime('%Y%m%d')
        if kst_today != date:
            wrong_path = f'data/{kst_today}.json'
            if os.path.exists(wrong_path):
                os.remove(wrong_path)
                print(f"✓ 날짜 라벨이 틀린 파일 {wrong_path} 삭제")
                if kst_today in dates:
                    dates.remove(kst_today)

    dates.sort(reverse=True)
    with open(dates_path, 'w', encoding='utf-8') as f:
        json.dump(dates, f)
    print(f"✓ dates.json 업데이트 완료 ({len(dates)}개 날짜)")

    # 주·월·분기 리포트: 최근 두 주·두 달·두 분기만 다시 계산해 기존 파일에 합친다.
    # 워크플로(.github/workflows)는 그대로 두고 이 스크립트 안에서 같이 만든다.
    try:
        import periods as period_reports
        period_reports.update_index_history(market_summary.get('indices') or [], date)
        period_reports.rebuild_recent(date)
    except Exception as e:
        print(f"⚠️ 기간별 리포트 생성 실패: {type(e).__name__}: {e}")

    if empty_news:
        print(f"⚠️ 뉴스 0건 종목: {empty_news}개 / {len(stocks)}개")

    if not push:
        return True

    # GitHub push (변경이 없으면 커밋을 건너뛰고, 실패하면 성공 메시지를 쓰지 않는다)
    return git_commit_and_push(f"Update {date}")

if __name__ == '__main__':
    # 날짜 인자 받기 (예: python stock_tracker.py 20260504)
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    flags = {a for a in sys.argv[1:] if a.startswith('--')}
    date_arg = args[0] if args else None

    if '--history-only' in flags:
        # 이미 저장된 그 날짜 특징주들의 3년 일봉만 다시 맞춘다 (뉴스 수집 없이).
        target = date_arg
        if not target:
            with open('data/dates.json', 'r', encoding='utf-8') as f:
                target = json.load(f)[0]
        with open(f'data/{target}.json', 'r', encoding='utf-8') as f:
            payload = json.load(f)
        update_histories(payload.get('stocks') or [], target)
        if '--push' in flags:
            git_commit_and_push(f"data: {target} 기준 3년 일봉 히스토리 갱신")
    else:
        # 푸시 실패는 헬퍼가 stderr 와 함께 알린다. 워크플로에는 뒤이어 커밋·푸시하는 단계가
        # 있어 여기서 종료 코드를 올리면 그 단계가 건너뛰어진다(스크립트만 쓸 때는 로그로 확인).
        run(date_arg)
