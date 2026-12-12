"""이미 저장된 data/{date}.json 에 이평선 상태·오늘 재료·동일재료 과거분출·시장 시황을 채운다.

매일 도는 stock_tracker.py 가 새로 만드는 날부터는 자동으로 들어가지만,
이미 쌓인 최근 며칠치를 같은 기준으로 한 번에 채워 사이트를 열자마자 보이게 한다.

- 이평선/바닥 상태: data/history/{code}.json 만 읽는다(네트워크 없음).
- 오늘 재료: 이미 저장된 news 제목에서 다시 뽑는다(네트워크 없음).
- 과거 분출일 뉴스: 구글 뉴스 RSS 조회 → data/event_news_cache.json 에 영구 캐시.
- 시장 시황: 지수(FinanceDataReader) + 마감 시황 뉴스(구글 뉴스 RSS).

usage:
  python backfill_metrics.py                 # dates.json 기준 최근 7거래일
  python backfill_metrics.py --days 10       # 최근 10거래일
  python backfill_metrics.py 20261204 20261210
  python backfill_metrics.py --no-push       # 커밋만 하고 푸시하지 않는다
  python backfill_metrics.py 20261210 --no-market   # 시장 시황은 건너뛴다
"""
import argparse
import json
import os

import stock_tracker as st


def fill(date, with_market=True):
    path = os.path.join('data', f'{date}.json')
    if not os.path.exists(path):
        print(f"  {date} — 파일 없음, 건너뜀")
        return False
    with open(path, 'r', encoding='utf-8') as f:
        payload = json.load(f)
    stocks = payload.get('stocks') or []
    for s in stocks:
        s['today_materials'] = st.extract_materials(
            [n.get('title') for n in (s.get('news') or [])], s.get('name'))
        for old in ('hist_upper_cnt', 'hist_vol10m_cnt', 'pos_3y'):
            s.pop(old, None)
    st.attach_history_metrics(stocks, date)
    st.attach_same_material_events(stocks, date)
    if with_market or not payload.get('market_summary'):
        payload['market_summary'] = st.get_market_summary(date, stocks)
    payload.pop('themes', None)
    payload['stocks'] = stocks
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False)

    states = {}
    for s in stocks:
        states[s.get('ma_state') or '—'] = states.get(s.get('ma_state') or '—', 0) + 1
    with_events = [s for s in stocks if s.get('same_material_events')]
    with_mats = [s for s in stocks if s.get('today_materials')]
    ms = payload.get('market_summary') or {}
    print(f"  {date} — {len(stocks)}종목 / 재료 있는 종목 {len(with_mats)} / "
          f"동일재료 과거분출 {len(with_events)}종목")
    print(f"    이평선/바닥: " + ', '.join(f"{k} {v}" for k, v in
          sorted(states.items(), key=lambda kv: -kv[1])))
    print(f"    시황: " + (', '.join(f"{i['name']} {i['close']}({i['change_pct']:+.2f}%)"
                                   for i in ms.get('indices') or []) or '지수 없음')
          + f" / 뉴스 {len(ms.get('news') or [])}건")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('dates', nargs='*', help='YYYYMMDD (없으면 dates.json 최근 N일)')
    ap.add_argument('--days', type=int, default=7)
    ap.add_argument('--no-push', action='store_true')
    ap.add_argument('--no-market', action='store_true')
    args = ap.parse_args()

    dates = args.dates
    if not dates:
        with open('data/dates.json', 'r', encoding='utf-8') as f:
            dates = json.load(f)[:args.days]

    print(f"지표·재료·시황 백필: {', '.join(dates)}")
    changed = [d for d in dates if fill(d, with_market=not args.no_market)]
    if not changed:
        print("채울 파일이 없습니다")
        return

    os.system('git add -A')
    if os.system('git diff --staged --quiet') == 0:
        print('커밋할 변경 없음')
        return
    os.system(f'git commit -m "data: {changed[-1]}~{changed[0]} 이평선·동일재료 과거분출·시장 시황 백필"')
    if not args.no_push:
        os.system('git push origin main')


if __name__ == '__main__':
    main()
