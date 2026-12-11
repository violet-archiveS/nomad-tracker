import FinanceDataReader as fdr
import pandas as pd
import requests
from bs4 import BeautifulSoup
from datetime import datetime, timedelta
import html
import io
import json
import os
import sys
import time
import xml.etree.ElementTree as ET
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

    print(f"상한가: {len(upper)}개 / 거래량: {len(high_vol)}개 / 거래대금: {len(high_amt)}개")

    featured_codes = upper | high_vol | high_amt
    featured = df_filtered[df_filtered['code'].isin(featured_codes)].copy()
    print(f"특징주 총: {len(featured)}개")

    if len(featured) > 200:
        print(f"⚠️ 특징주 {len(featured)}개 → 거래량 상위 200개로 제한")
        featured = featured.nlargest(200, 'volume_만주')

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
            'news': news
        })

    # JSON 저장
    os.makedirs('data', exist_ok=True)
    json_path = f'data/{date}.json'
    with open(json_path, 'w', encoding='utf-8') as f:
        json.dump({'date': date, 'stocks': stocks}, f, ensure_ascii=False)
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

    # 차트용 3년 일봉 (data/history/{code}.json, index.json)
    update_histories(stocks, date)

    if empty_news:
        print(f"⚠️ 뉴스 0건 종목: {empty_news}개 / {len(stocks)}개")

    if not push:
        return

    # GitHub push
    os.system('git add .')
    os.system(f'git commit -m "Update {date}"')
    os.system('git push origin main')
    print("✓ GitHub 업로드 완료")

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
            os.system('git add .')
            os.system(f'git commit -m "data: {target} 기준 3년 일봉 히스토리 갱신"')
            os.system('git push origin main')
    else:
        run(date_arg)
