import FinanceDataReader as fdr
import pandas as pd
import requests
from bs4 import BeautifulSoup
from datetime import datetime, timedelta
import io
import json
import os
import sys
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

def get_news(name):
    try:
        from urllib.parse import quote
        # 1. 검색어에서 큰따옴표를 제거하여 검색 범위를 유연하게 설정
        query = f'{name} 특징주'
        
        # 2. tbs=qdr:d7 파라미터를 추가하여 정확히 최근 '일주일' 데이터만 요청
        url = f'https://news.google.com/search?q={quote(query)}&hl=ko&gl=KR&ceid=KR:ko&tbs=qdr:d7'
        
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        }
        res = requests.get(url, headers=headers, timeout=10)
        soup = BeautifulSoup(res.text, 'html.parser')

        news_items = []
        visited_urls = set()
        
        # 3. 보강된 뉴스 추출 셀렉터 (구글 뉴스의 다양한 구조 대응)
        selectors = ['a[jsname="wQEwvb"]', 'article a[href]', 'h3 a', 'main a']
        
        for selector in selectors:
            for item in soup.select(selector):
                title = item.get_text().strip()
                href = item.get('href', '')
                
                # 4. 제목에 종목명이 포함되어 있는지 검증 (정확도 향상)
                if title and len(title) > 5 and name in title:
                    full_url = href if href.startswith('http') else f'https://news.google.com{href[1:] if href.startswith(".") else href}'
                    
                    if full_url not in visited_urls:
                        news_items.append({'title': title[:80], 'url': full_url})
                        visited_urls.add(full_url)
                
                if len(news_items) >= 3: break
            if len(news_items) >= 3: break
            
        return news_items
    except Exception as e:
        print(f"뉴스 검색 오류 ({name}): {e}")
        return []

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


def run(date_str=None):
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
    for i, (_, row) in enumerate(featured.iterrows()):
        print(f"  [{i+1}/{len(featured)}] {row['name']}")
        news = get_news(row['name'])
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

    # GitHub push
    os.system('git add .')
    os.system(f'git commit -m "Update {date}"')
    os.system('git push origin main')
    print("✓ GitHub 업로드 완료")

if __name__ == '__main__':
    # 날짜 인자 받기 (예: python stock_tracker.py 20260504)
    date_arg = sys.argv[1] if len(sys.argv) > 1 else None
    run(date_arg)
