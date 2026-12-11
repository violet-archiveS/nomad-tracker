"""이미 저장된 data/{date}.json 에 책(P0) 지표를 채우고, 150억봉 4조건으로 빠졌던 종목을 채운다.

새로 도는 stock_tracker.py 는 처음부터 이 지표를 넣어 만들지만, 이미 쌓인 며칠치를
같은 기준으로 맞춰 사이트를 열자마자 보이게 한다.

- 지표: data/history/{code}.json 만 읽어 계산한다(네트워크 없음).
  ma100·ma224 · 224-100 전환 · 정배열 6단계 · RSI(14) · 150억봉/500억봉 0~2일차 · 거감음봉
- 수집 확장: 그 날 KRX 일별 목록(fdr_krx_data_cache)을 읽어 150억봉 4조건 종목 중
  data/{date}.json 에 없는 종목을 히스토리·뉴스와 함께 추가한다(--no-enrich 로 끈다).

usage:
  python backfill_p0.py 20261208 20261210
  python backfill_p0.py --days 3
  python backfill_p0.py 20261210 --no-enrich
  python backfill_p0.py 20261210 --no-push
"""
import argparse
import datetime as dt
import json
import os
import time

import stock_tracker as st


def enrich_with_book_candles(date, stocks):
    """그 날짜 KRX 목록에서 150억봉·500억봉 4조건 종목을 찾아 빠진 종목을 채운다."""
    day = dt.datetime.strptime(date, '%Y%m%d')
    raw = st._read_krx_cache(day)
    if raw is None or 'MarketId' not in raw.columns:
        print(f"  {date} — KRX 목록이 없어 수집 확장을 건너뜀")
        return 0

    kospi = raw[raw['MarketId'] == 'STK'].copy()
    kospi['Market'] = 'KOSPI'
    kosdaq = raw[raw['MarketId'] == 'KSQ'].copy()
    kosdaq['Market'] = 'KOSDAQ'
    df = st.prepare_listing(kospi, kosdaq)
    df = df[df['mktcap_억'] >= 1000]
    candle_codes = st.book_candle_codes(df)

    known = {str(s['code']) for s in stocks}
    todo = df[df['code'].isin(candle_codes) & ~df['code'].isin(known)]
    if not len(todo):
        return 0

    print(f"  {date} — 150억봉 4조건 중 빠진 종목 {len(todo)}개 수집")
    added = 0
    for _, row in todo.iterrows():
        code, name = str(row['code']), str(row['name'])
        status, count = st.update_history(code, name, date)
        if status == 'fail' or not count:
            print(f"    {name}({code}) — 히스토리 없음, 건너뜀")
            continue
        time.sleep(0.05)
        news = st.get_news(name, date)
        time.sleep(0.2)
        stocks.append({
            'code': code,
            'name': name,
            'market': str(row['market']),
            'price': int(row['price']),
            'change': float(row['change_pct']),
            'volume': float(row['volume_만주']),
            'amount': int(row['amount_억']),
            'mktcap': int(row['mktcap_억']),
            'news': news,
            'today_materials': st.extract_materials([n.get('title') for n in news], name),
        })
        added += 1
        print(f"    + {name}({code}) — 히스토리 {count}일 · 뉴스 {len(news)}건")
    if added:
        st.write_history_index(date)
    return added


def fill(date, enrich=True, ensure_history=False, fetch_to=None):
    path = os.path.join('data', f'{date}.json')
    if not os.path.exists(path):
        print(f"  {date} — 파일 없음, 건너뜀")
        return False
    with open(path, 'r', encoding='utf-8') as f:
        payload = json.load(f)
    stocks = payload.get('stocks') or []

    added = enrich_with_book_candles(date, stocks) if enrich else 0
    st.attach_history_metrics(stocks, date)

    if ensure_history:
        target = fetch_to or date
        missing = [s for s in stocks if s.get('ma224') is None and not s.get('ma_state')]
        if missing:
            print(f"  {date} — 히스토리가 없어 지표를 못 낸 종목 {len(missing)}개 → {target}까지 일봉 수집")
            for s in missing:
                status, count = st.update_history(str(s['code']), s['name'], target)
                if status in ('added', 'update') and count:
                    print(f"    + {s['name']} — {count}일")
                time.sleep(0.05)
            st.write_history_index(target)
            st.attach_history_metrics(stocks, date)

    if added:
        st.attach_same_material_events(stocks, date)

    payload['stocks'] = stocks
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False)

    def count(fn):
        return sum(1 for s in stocks if fn(s))

    print(f"  {date} — {len(stocks)}종목 (150억봉 수집 +{added})")
    print(f"    150억봉 {count(lambda s: s.get('is_150b'))} / 500억봉 {count(lambda s: s.get('is_500b'))}"
          f" / 봉 0~2일차 {count(lambda s: isinstance(s.get('candle_day'), int))}"
          f" / 224 전환 {count(lambda s: s.get('is_turn224'))}"
          f" / RSI30↓ {count(lambda s: isinstance(s.get('rsi14'), (int, float)) and s['rsi14'] <= 30)}"
          f" / 거감음봉 D+0~2 {count(lambda s: isinstance(s.get('geogam_d'), int) and s['geogam_d'] <= 2)}")
    stages = [s.get('trend_stage') for s in stocks if isinstance(s.get('trend_stage'), int)]
    if stages:
        print("    정배열 단계: " + ', '.join(
            f"{k}단계 {stages.count(k)}" for k in range(7) if stages.count(k)))
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('dates', nargs='*', help='YYYYMMDD (없으면 dates.json 최근 N일)')
    ap.add_argument('--days', type=int, default=3)
    ap.add_argument('--no-enrich', action='store_true', help='150억봉 빠진 종목 수집을 건너뛴다')
    ap.add_argument('--ensure-history', action='store_true', help='히스토리가 없어 지표를 못 내는 종목의 일봉을 받는다')
    ap.add_argument('--no-push', action='store_true')
    args = ap.parse_args()

    dates = args.dates
    if not dates:
        with open('data/dates.json', 'r', encoding='utf-8') as f:
            dates = json.load(f)[:args.days]
    fetch_to = max(dates) if dates else None

    print(f"P0 지표 백필: {', '.join(dates)}")
    changed = [d for d in dates if fill(d, enrich=not args.no_enrich,
                                        ensure_history=args.ensure_history, fetch_to=fetch_to)]
    if not changed:
        print("채울 파일이 없습니다")
        return

    os.system('git add -A')
    if os.system('git diff --staged --quiet') == 0:
        print('커밋할 변경 없음')
        return
    os.system(f'git commit -m "data: {changed[-1]}~{changed[0]} 책(P0) 지표 백필 — 150억봉·224-100·정배열 단계·RSI·거감음봉"')
    if not args.no_push:
        os.system('git push origin main')


if __name__ == '__main__':
    main()
