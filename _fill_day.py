"""임시: 한 날짜의 data json을 현재 코드 기준으로 다시 채운다(로컬 300초 제한용)."""
import json
import os
import sys

import stock_tracker as st


def main():
    date = sys.argv[1]
    path = os.path.join('data', f'{date}.json')
    payload = json.load(open(path, encoding='utf-8'))
    stocks = payload.get('stocks') or []
    for s in stocks:
        s['today_materials'] = st.extract_materials(
            [n.get('title') for n in (s.get('news') or [])], s.get('name'))
        for old in ('hist_upper_cnt', 'hist_vol10m_cnt', 'pos_3y'):
            s.pop(old, None)
    st.attach_history_metrics(stocks, date)
    st.attach_same_material_events(stocks, date)
    payload['market_summary'] = st.get_market_summary(date)
    payload.pop('themes', None)
    payload['stocks'] = stocks
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False)
    ev = [(s['name'], len(s['same_material_events'])) for s in stocks if s.get('same_material_events')]
    print(date, '매칭종목', ev)


if __name__ == '__main__':
    main()
