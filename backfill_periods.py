"""기간별 리포트 초기 백필.

한 번 돌려 두면 이후에는 stock_tracker.py 가 매일 최근 주·월·분기만 다시 계산한다.

usage:
  python backfill_periods.py histories          # 일별 파일에 나온 모든 종목의 3년 일봉 받기
  python backfill_periods.py indices            # 코스피·코스닥·원/달러 일별 종가 받기
  python backfill_periods.py news               # 주별 '마감 뉴스' 캐시 채우기(구글 뉴스 RSS)
  python backfill_periods.py build              # data/periods/*.json 전체 생성
  python backfill_periods.py all                # 위 넷을 차례로
  python backfill_periods.py build --push       # 생성 후 커밋·푸시

- histories/indices/news 는 이미 있는 값은 건너뛴다(여러 번 나눠 돌려도 된다).
- build 는 모든 과거 기간을 다시 계산해 파일을 통째로 쓴다.
"""
import argparse
import glob
import json
import os
import time

import periods
import stock_tracker as st


def all_codes(dates):
    """일별 파일에 등장한 (종목코드, 이름) 전부 — 등장 순서(최근 우선)."""
    seen = {}
    for date_str in sorted(dates, reverse=True):
        payload = periods._read_json(os.path.join('data', f'{date_str}.json'), {}) or {}
        for s in payload.get('stocks') or []:
            code = str(s.get('code'))
            if code and code not in seen:
                seen[code] = str(s.get('name') or code)
    return seen


def ensure_histories(dates, push=False, limit=None, sleep=0.05):
    codes = all_codes(dates)
    todo = [c for c in codes if not os.path.exists(os.path.join('data', 'history', f'{c}.json'))]
    print(f'일별 파일 종목 {len(codes)}개 / 히스토리 없음 {len(todo)}개')
    if limit:
        todo = todo[:limit]
    last = dates[-1]
    done = failed = 0
    for i, code in enumerate(todo, start=1):
        name = codes[code]
        status, count = st.update_history(code, name, last)
        if status == 'fail' or not count:
            failed += 1
        else:
            done += 1
        if status in ('added', 'update', 'fail') or i % 50 == 0:
            print(f'  [{i}/{len(todo)}] {name}({code}) — {status} {count}일')
        time.sleep(sleep)
    st.write_history_index(last)
    print(f'히스토리 {done}종목 채움 / 실패 {failed}종목')
    if push:
        commit_push(f'data: 기간 리포트용 3년 일봉 {done}종목 백필')
    return done


def build_indices(dates, push=False):
    start = (periods._date(dates[0]) - periods.timedelta(days=40)).strftime('%Y-%m-%d')
    end = periods._dash(dates[-1])
    print(f'지수·환율 {start}~{end} 받는 중…')
    periods.fetch_index_history(start=start, end=end)
    if push:
        commit_push('data: 코스피·코스닥·원/달러 일별 종가(index_history) 추가')


def fill_news(dates, push=False, sleep=0.5):
    cache = periods.load_news_cache()
    weeks = periods.group_dates(dates)['weekly']
    targets = []
    for key, days in sorted(weeks.items()):
        last_day = days[-1]
        if last_day in cache:
            continue
        payload = periods._read_json(os.path.join('data', f'{last_day}.json'), {}) or {}
        if (payload.get('market_summary') or {}).get('news'):
            continue
        targets.append(last_day)
    print(f'주 마감 뉴스 대상 {len(targets)}일: {", ".join(targets)}')
    for i, day in enumerate(targets, start=1):
        news = st.get_market_news(day)
        cache[day] = news
        periods.save_news_cache(cache)
        print(f'  [{i}/{len(targets)}] {day} — {len(news)}건')
        time.sleep(sleep)
    print(f'뉴스 캐시 {len(cache)}일치')
    if push and targets:
        commit_push(f'data: 주별 마감 뉴스 캐시 {len(targets)}일치')


def commit_push(message, push=True):
    os.system('git add -A')
    if os.system('git diff --staged --quiet') == 0:
        print('커밋할 변경 없음')
        return
    os.system(f'git commit -m "{message}"')
    if push:
        os.system('git push origin main')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=['histories', 'indices', 'news', 'build', 'all'])
    parser.add_argument('--push', action='store_true')
    parser.add_argument('--limit', type=int)
    args = parser.parse_args()

    dates = periods.load_dates()
    print(f'거래일 {len(dates)}일 ({dates[0]}~{dates[-1]})')

    if args.mode in ('histories', 'all'):
        ensure_histories(dates, push=False, limit=args.limit)
    if args.mode in ('indices', 'all'):
        if not os.path.exists(periods.INDEX_HISTORY) or args.mode == 'indices':
            build_indices(dates, push=False)
    if args.mode in ('news', 'all'):
        fill_news(dates, push=False)
    if args.mode in ('build', 'all'):
        print('기간 리포트 생성…')
        periods.rebuild_all()
        if args.push:
            commit_push('feat: 주·월·분기별 리포트 데이터(periods) 추가')
