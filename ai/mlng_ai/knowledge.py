"""현장 공정 지식 — 담당자가 말로 적은 공정 특징을 엔진이 쓸 수 있는 형태로 바꾼다.

  1. 해석    parse(text, columns, values)      문장 → {종류 · 신호(칼럼) · 조건 · 방향}. 규칙 기반, 로컬 언어 모델은 선택 (local_llm)
  2. 대조    check(item, df, label)             과거 데이터로 그 말이 맞는지 수치로 확인 → 맞음 · 다름 · 효과 없음 · 확인 불가
  3. 저장    Store(db)                          초안 → 확인 → 승인 / 반려 (누가 · 언제 · 근거). 승인된 것만 내보낸다
  4. 반영    to_scenario(items) · apply_scenario(cfg, df)
             정상 조건 («3호기는 오후에 전류가 원래 높다»)  → 조건 표시 칼럼 → 이상 탐지 맥락 / 판정 특성
             위험 신호 («토크가 오르면 위험»)              → MILG 엔진 공통 효과 β 의 사전분포 (set_prior)

원칙
  - 말은 엔진을 바로 바꾸지 않는다. 데이터로 대조해 «맞음» 인 것만 사람이 승인하고, 승인된 것만 다음 학습에 들어간다.
  - 데이터에 없는 신호는 반영하지 않는다 («데이터에 없음 · 수집 필요» 로 남긴다).
  - 승인된 지식이 0개면 엔진 · 시나리오는 이전과 완전히 같다.
  - 언어 모델은 사내 PC(localhost)에서 도는 것만 연결한다. 외부 주소는 거부한다.
"""
from __future__ import annotations

import copy
import json
import re
import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit

import numpy as np
import pandas as pd

KINDS = ('normal_condition', 'risk_signal', 'cause')
KIND_KO = {'normal_condition': '정상 조건', 'risk_signal': '위험 신호', 'cause': '원인 기록', 'unknown': '종류 확인 필요'}
VERDICT_KO = {'supported': '데이터와 맞음', 'contradicted': '데이터와 다름 · 재확인 필요', 'no_effect': '데이터에서 차이 없음',
              'weak': '약하게 맞음', 'recorded': '원인 기록으로 저장', 'needs_info': '정보 부족', 'needs_label': '검사 결과가 있어야 확인 가능',
              'not_enough_data': '해당 조건 데이터 부족', 'missing_data': '데이터에 없음 · 수집 필요'}

SIGNALS = {   # 담당자 말 → 칼럼 이름에 흔히 들어가는 글자
    '전류': ['current', 'amp', '전류', 'load', '부하'], '부하': ['load', '부하', 'current'],
    '진동': ['vib', 'accel', '진동', 'acc'], '온도': ['temp', '온도', 'tmp'], '토크': ['torque', '토크', 'trq'],
    '압력': ['press', 'pressure', '압력', 'bar'], '힘': ['force', '힘', '하중', 'load'], '하중': ['force', 'load', '하중'],
    '회전': ['rpm', 'speed', 'spindle', '회전'], '속도': ['speed', 'rpm', 'feed', '속도'], '이송': ['feed', '이송'],
    '변위': ['disp', 'stroke', '변위'], '전압': ['volt', '전압'], '소음': ['sound', 'noise', 'acoustic', '소음'],
    '시간': ['time', 'duration', '시간'], '두께': ['thick', '두께'], '유량': ['flow', '유량'],
}
UP = ('높', '올라', '오르', '커지', '크게', '커요', '증가', '상승', '많아', '튀', '세지', '세게')
DOWN = ('낮', '떨어', '작아', '감소', '하락', '줄어', '약해')
NORMAL = ('원래', '정상', '괜찮', '문제 없', '문제없', '평소', '무시', '그래도 돼', '아님', '아니에요')
RISK = ('위험', '불량', '교체', '깨지', '파손', '마모', '나빠', '터지', '이상 징후', '고장')
CAUSE = ('때문', '원인', '였음', '이었음', '였어요', '이었어요', '였습니다', '이었습니다')
HOURS = {'오전': (6, 12), '아침': (6, 9), '점심': (11, 14), '오후': (12, 18), '저녁': (18, 22), '야간': (22, 6), '밤': (22, 6),
         '새벽': (0, 6), '주간': (8, 18)}
TIME_HINT = ('time', 'date', '시각', '일시', '시간대', 'timestamp', 'datetime', 'observed')


def now():
    return datetime.now(timezone.utc).isoformat()


def _norm(s):
    return re.sub(r'[^0-9a-z가-힣]', '', str(s).lower())


# ---------------------------------------------------------------- 1. 해석
def _find_signal(text, columns):
    t = text.lower()
    direct = sorted([c for c in columns if len(_norm(c)) >= 3 and _norm(c) in _norm(t)], key=lambda c: -len(str(c)))
    if direct:
        return direct[:1], None
    for word, keys in SIGNALS.items():
        if word in text:
            hits = [c for c in columns if any(k in _norm(c) for k in keys)]
            return hits, word
    return [], None


def _find_time_column(columns, df=None):
    named = [c for c in columns if any(h in str(c).lower() for h in TIME_HINT)]
    if df is not None:
        for c in named:
            if pd.to_datetime(df[c], errors='coerce', utc=True).notna().mean() > .8:
                return c
        return None
    return named[0] if named else None


def parse(text: str, columns, values: dict | None = None, df: pd.DataFrame | None = None, llm=None) -> dict:
    """문장 → 지식 항목 초안. values = {맥락 칼럼: [값…]} (설비 · 공구 · 프로그램 등, 문장 속 «3호기» · «T16» 을 찾는 데 씀)"""
    if not isinstance(text, str) or not text.strip() or len(text) > 2000:
        raise ValueError('공정 특징 문장은 1~2000자여야 합니다')
    text = text.strip()
    columns = [str(c) for c in columns]
    if values is None and df is not None:
        values = {c: df[c].dropna().astype(str).unique().tolist() for c in df.columns
                  if not pd.api.types.is_numeric_dtype(df[c]) and 1 < df[c].nunique() <= 200}
    item = {'id': uuid.uuid4().hex[:10], 'text': text, 'kind': 'unknown', 'signal': None, 'direction': None, 'when': {},
            'questions': [], 'missing': [], 'parser': 'rules'}
    if any(w in text for w in NORMAL):
        item['kind'] = 'normal_condition'
    elif any(w in text for w in CAUSE):
        item['kind'] = 'cause'
    elif any(w in text for w in RISK):
        item['kind'] = 'risk_signal'
    if any(w in text for w in DOWN):
        item['direction'] = 'down'
    elif any(w in text for w in UP):
        item['direction'] = 'up'
    hits, word = _find_signal(text, columns)
    if len(hits) == 1:
        item['signal'] = hits[0]
    elif len(hits) > 1:
        item['questions'].append(f"'{word}' 에 해당하는 칼럼이 여러 개입니다: {', '.join(hits[:6])} 중 어느 것인가요?")
        item['signal_options'] = hits[:6]
    elif word:
        item['missing'].append(f"'{word}' 칼럼이 데이터에 없습니다 — 수집이 필요합니다")
    scope = {}
    for col, vals in (values or {}).items():
        for v in sorted(map(str, vals), key=len, reverse=True):
            if len(v) >= 2 and v in text:
                scope[col] = [v]
                break
    if scope:
        col, v = next(iter(scope.items()))
        item['when'] = {'column': col, 'in': v}
    for word_, (a, b) in HOURS.items():
        if word_ in text:
            tc = _find_time_column(columns, df)
            if tc:
                item['when_time'] = {'column': tc, 'hour_between': [a, b]}
            else:
                item['missing'].append(f"'{word_}' 조건을 확인할 시각 칼럼이 없습니다")
            break
    if item['kind'] == 'unknown':
        item['questions'].append('정상인 조건인가요(원래 그렇다), 위험 신호인가요(오르면 위험)?')
    if item['kind'] == 'normal_condition' and not item['when'] and not item.get('when_time'):
        item['questions'].append('어떤 설비 · 공구 · 시간대에서 그런가요?')
    if item['kind'] in ('normal_condition', 'risk_signal') and not item['signal'] and not item['missing'] and len(hits) <= 1:
        item['questions'].append('어떤 신호(칼럼)에 대한 말인가요?')
    if item['kind'] == 'risk_signal' and not item['direction']:
        item['questions'].append('그 신호가 오를 때 위험한가요, 내려갈 때 위험한가요?')
    if llm is not None:
        item = _merge_llm(item, llm(text, columns, values or {}), columns)
    return item


def _merge_llm(item, out, columns):
    """로컬 언어 모델 결과는 «빈칸 채우기» 로만 쓴다 — 칼럼은 실제 칼럼일 때만, 종류 · 방향은 정해진 값일 때만."""
    if not isinstance(out, dict):
        return item
    item = dict(item, parser='rules+local_llm')
    if item['kind'] == 'unknown' and out.get('kind') in KINDS:
        item['kind'] = out['kind']
    if not item['signal'] and out.get('signal') in columns:
        item['signal'] = out['signal']
    if not item['direction'] and out.get('direction') in ('up', 'down'):
        item['direction'] = out['direction']
    w = out.get('when')
    if not item['when'] and isinstance(w, dict) and w.get('column') in columns and isinstance(w.get('in'), list):
        item['when'] = {'column': w['column'], 'in': [str(v) for v in w['in']][:20]}
    return item


def local_llm(url: str, model: str = 'local', timeout: float = 20.0):
    """사내 PC 의 OpenAI 호환 언어 모델(예: Ollama · llama.cpp server) 연결. localhost 가 아니면 거부한다."""
    host = (urlsplit(url).hostname or '').lower()
    if host not in ('127.0.0.1', 'localhost', '::1'):
        raise ValueError('공정 지식 해석용 언어 모델은 이 PC(localhost)에서 도는 것만 연결합니다')

    def call(text, columns, values):
        from urllib.request import Request, urlopen
        prompt = ('다음 현장 메모를 JSON 으로만 답하세요. 키: kind(normal_condition|risk_signal|cause), signal(아래 칼럼 중 하나 또는 null), '
                  'direction(up|down|null), when({column, in:[값]} 또는 null).\n칼럼: ' + ', '.join(columns[:200]) +
                  '\n맥락 값: ' + json.dumps({k: v[:20] for k, v in values.items()}, ensure_ascii=False)[:3000] + '\n메모: ' + text)
        body = json.dumps({'model': model, 'temperature': 0, 'messages': [{'role': 'user', 'content': prompt}]}).encode()
        with urlopen(Request(url.rstrip('/') + '/v1/chat/completions', body, {'Content-Type': 'application/json'}), timeout=timeout) as r:
            content = json.loads(r.read())['choices'][0]['message']['content']
        m = re.search(r'\{.*\}', content, re.S)
        return json.loads(m.group(0)) if m else None
    return call


# ---------------------------------------------------------------- 2. 대조
def condition_mask(item: dict, df: pd.DataFrame) -> pd.Series | None:
    """지식 항목의 조건(설비 · 공구 · 시간대)에 해당하는 행. 조건이 없으면 None"""
    mask = None
    w = item.get('when') or {}
    if w.get('column') in df.columns and w.get('in'):
        mask = df[w['column']].astype(str).isin([str(v) for v in w['in']])
    t = item.get('when_time') or {}
    if t.get('column') in df.columns and t.get('hour_between'):
        a, b = t['hour_between']
        h = pd.to_datetime(df[t['column']], errors='coerce').dt.hour
        m2 = (h >= a) & (h < b) if a < b else (h >= a) | (h < b)
        mask = m2 if mask is None else (mask & m2)
    return None if mask is None else mask.fillna(False).astype(bool)


def _auc(y, s):
    y, s = np.asarray(y, float), np.asarray(s, float)
    ok = np.isfinite(s)
    y, s = y[ok], s[ok]
    p = y.sum()
    if p == 0 or p == len(y):
        return None
    r = pd.Series(s).rank().to_numpy()
    return float((r[y == 1].sum() - p * (p + 1) / 2) / (p * (len(y) - p)))


def check(item: dict, df: pd.DataFrame, label: str | None = None, positive=None, min_rows: int = 10) -> dict:
    """과거 데이터로 지식 항목 대조 → {verdict, message, 숫자}"""
    sig = item.get('signal')
    kind = item.get('kind')
    if item.get('missing'):
        return {'verdict': 'missing_data', 'message': ' · '.join(item['missing'])}
    if kind == 'cause':
        return {'verdict': 'recorded', 'message': '원인 기록으로 저장합니다 (다음 같은 패턴의 원인 후보에 쓰임)'}
    if kind not in ('normal_condition', 'risk_signal') or not sig or sig not in df.columns:
        return {'verdict': 'needs_info', 'message': '종류와 신호(칼럼)를 먼저 정해 주세요'}
    x = pd.to_numeric(df[sig], errors='coerce')
    y = None
    if label and label in df.columns:
        pos = set(map(str, positive if isinstance(positive, (list, tuple, set)) else [positive])) if positive is not None else None
        y = df[label].astype(str).isin(pos).astype(float) if pos else pd.to_numeric(df[label], errors='coerce')
    sign = -1.0 if item.get('direction') == 'down' else 1.0
    if kind == 'normal_condition':
        m = condition_mask(item, df)
        if m is None:
            return {'verdict': 'needs_info', 'message': '어떤 설비 · 공구 · 시간대인지 조건이 필요합니다'}
        a, b = x[m].dropna(), x[~m].dropna()
        if len(a) < min_rows or len(b) < min_rows:
            return {'verdict': 'not_enough_data', 'message': f'조건 해당 {len(a)}행 · 나머지 {len(b)}행 — 각 {min_rows}행 이상 필요', 'rows_in': int(len(a)), 'rows_out': int(len(b))}
        scale = float(np.median(np.abs(b - b.median())) * 1.4826) or float(b.std()) or 1.0
        shift = float((a.median() - b.median()) / scale)
        out = {'rows_in': int(len(a)), 'rows_out': int(len(b)), 'shift_sd': round(shift, 2),
               'median_in': round(float(a.median()), 4), 'median_out': round(float(b.median()), 4)}
        if y is not None and y.notna().any():
            ri, ro = float(y[m].mean()), float(y[~m].mean())
            out.update(defect_rate_in=round(ri, 4), defect_rate_out=round(ro, 4))
            if ri > ro * 1.5 and ri - ro > .02:
                return {**out, 'verdict': 'contradicted', 'message': f'이 조건에서 불량률이 더 높습니다 ({ri:.1%} vs {ro:.1%}) — 정상 조건으로 보기 어렵습니다'}
        moved = shift * sign if item.get('direction') else abs(shift)
        if moved >= .3:
            return {**out, 'verdict': 'supported', 'message': f'조건에서 {sig} 가 평소보다 {abs(shift):.1f}σ {"높습" if shift > 0 else "낮습"}니다 — 말과 맞습니다'}
        if item.get('direction') and shift * sign <= -.3:
            return {**out, 'verdict': 'contradicted', 'message': f'조건에서 {sig} 가 말과 반대 방향입니다 ({shift:+.1f}σ)'}
        return {**out, 'verdict': 'no_effect', 'message': f'조건에서 {sig} 차이가 작습니다 ({shift:+.1f}σ) — 반영해도 효과가 없습니다'}
    # risk_signal
    if not item.get('direction'):
        return {'verdict': 'needs_info', 'message': '오를 때 위험인지 내려갈 때 위험인지 정해 주세요'}
    if y is None or not y.notna().any():
        return {'verdict': 'needs_label', 'message': '검사 결과(불량 여부) 칼럼이 있어야 확인할 수 있습니다'}
    ok = x.notna() & y.notna()
    if ok.sum() < 3 * min_rows or y[ok].sum() < 3:
        return {'verdict': 'not_enough_data', 'message': f'검사 결과가 붙은 행 {int(ok.sum())} · 불량 {int(y[ok].sum())}건 — 더 필요합니다'}
    auc = _auc(y[ok], sign * x[ok])
    out = {'rows': int(ok.sum()), 'defects': int(y[ok].sum()), 'auc': None if auc is None else round(auc, 3)}
    if auc is None:
        return {**out, 'verdict': 'not_enough_data', 'message': '불량 · 양품이 모두 있어야 확인할 수 있습니다'}
    if auc >= .6:
        return {**out, 'verdict': 'supported', 'message': f'{sig} 가 {"오를" if sign > 0 else "내려갈"}수록 불량이 많습니다 (구분력 {auc:.2f}) — 말과 맞습니다'}
    if auc <= .45:
        return {**out, 'verdict': 'contradicted', 'message': f'데이터에서는 반대 방향입니다 (구분력 {auc:.2f}) — 재확인이 필요합니다'}
    return {**out, 'verdict': 'weak', 'message': f'관계가 약합니다 (구분력 {auc:.2f}) — 반영 효과가 작습니다'}


# ---------------------------------------------------------------- 3. 저장
class Store:
    """사이트(공장) 안 sqlite 에 지식 항목을 둔다. db = 연결을 내주는 컨텍스트 매니저 함수 (PilotEngine.db)"""
    SQL = '''CREATE TABLE IF NOT EXISTS knowledge(id TEXT PRIMARY KEY, created TEXT NOT NULL, actor TEXT NOT NULL,
             source TEXT NOT NULL, scope TEXT NOT NULL, item TEXT NOT NULL, status TEXT NOT NULL, evidence TEXT NOT NULL,
             decided_by TEXT NOT NULL DEFAULT '', decided_at TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '')'''

    def __init__(self, db):
        self.db = db
        with self.db() as c:
            c.execute(self.SQL)

    @staticmethod
    def _actor(actor):
        if not isinstance(actor, str) or not actor.strip() or len(actor) > 100:
            raise ValueError('담당자 이름(1~100자)이 필요합니다')
        return actor.strip()

    def add(self, item: dict, actor: str, source: str = 'wizard', scope: str = '', evidence: dict | None = None) -> dict:
        if source not in ('wizard', 'widget', 'cli', 'api'):
            raise ValueError('source 오류')
        item = {k: v for k, v in item.items() if k in ('id', 'text', 'kind', 'signal', 'direction', 'when', 'when_time', 'questions', 'missing', 'parser', 'signal_options', 'event_id', 'strength')}
        item.setdefault('id', uuid.uuid4().hex[:10])
        status = 'checked' if evidence else 'draft'
        with self.db() as c:
            c.execute('INSERT INTO knowledge(id,created,actor,source,scope,item,status,evidence) VALUES(?,?,?,?,?,?,?,?)',
                      (item['id'], now(), self._actor(actor), source, str(scope)[:400], json.dumps(item, ensure_ascii=False),
                       status, json.dumps(evidence or {}, ensure_ascii=False)))
        return self.get(item['id'])

    def get(self, ident: str) -> dict:
        with self.db() as c:
            r = c.execute('SELECT id,created,actor,source,scope,item,status,evidence,decided_by,decided_at,reason FROM knowledge WHERE id=?', (ident,)).fetchone()
        if not r:
            raise ValueError('없는 공정 지식 항목입니다')
        return {'id': r[0], 'created': r[1], 'actor': r[2], 'source': r[3], 'scope': r[4], 'item': json.loads(r[5]), 'status': r[6],
                'evidence': json.loads(r[7]), 'decided_by': r[8], 'decided_at': r[9], 'reason': r[10]}

    def list(self, status: str | None = None, limit: int = 200) -> list[dict]:
        with self.db() as c:
            q = 'SELECT id FROM knowledge' + (' WHERE status=?' if status else '') + ' ORDER BY created DESC LIMIT ?'
            ids = [r[0] for r in c.execute(q, ((status, int(limit)) if status else (int(limit),)))]
        return [self.get(i) for i in ids]

    def update(self, ident: str, item: dict | None = None, evidence: dict | None = None) -> dict:
        cur = self.get(ident)
        if cur['status'] in ('approved', 'rejected'):
            raise ValueError('결정된 항목은 고칠 수 없습니다 — 새 항목으로 등록하세요')
        new_item = {**cur['item'], **{k: v for k, v in (item or {}).items() if k in ('kind', 'signal', 'direction', 'when', 'when_time', 'strength')}}
        if new_item.get('kind') not in KINDS + ('unknown',):
            raise ValueError('종류 오류')
        if new_item.get('direction') not in (None, 'up', 'down'):
            raise ValueError('방향 오류')
        with self.db() as c:
            c.execute('UPDATE knowledge SET item=?, evidence=?, status=? WHERE id=?',
                      (json.dumps(new_item, ensure_ascii=False), json.dumps(evidence if evidence is not None else cur['evidence'], ensure_ascii=False),
                       'checked' if (evidence or cur['evidence']) else 'draft', ident))
        return self.get(ident)

    def decide(self, ident: str, decision: str, actor: str, reason: str = '') -> dict:
        cur = self.get(ident)
        if decision not in ('approve', 'reject'):
            raise ValueError('decision 은 approve / reject')
        if cur['status'] in ('approved', 'rejected'):
            raise ValueError('이미 결정된 항목입니다')
        if decision == 'approve':
            v = cur['evidence'].get('verdict')
            if cur['item'].get('kind') not in ('normal_condition', 'risk_signal'):
                raise ValueError('엔진에 반영할 수 있는 것은 정상 조건 · 위험 신호뿐입니다')
            if v != 'supported':
                raise ValueError('데이터 대조 결과가 «맞음» 인 항목만 승인할 수 있습니다 (지금: ' + VERDICT_KO.get(v, '대조 전') + ')')
        with self.db() as c:
            c.execute('UPDATE knowledge SET status=?, decided_by=?, decided_at=?, reason=? WHERE id=?',
                      ('approved' if decision == 'approve' else 'rejected', self._actor(actor), now(), str(reason)[:500], ident))
        return self.get(ident)

    def approved(self) -> list[dict]:
        return self.list('approved', 10000)


# ---------------------------------------------------------------- 4. 반영
def to_scenario(records: list[dict]) -> list[dict]:
    """승인된 항목 → 시나리오 YAML 의 knowledge 블록 (리스트)"""
    out = []
    for r in records:
        if r.get('status') != 'approved':
            continue
        it = r['item']
        e = {'id': it['id'], 'kind': it['kind'], 'text': it.get('text', ''), 'signal': it.get('signal')}
        for k in ('direction', 'when', 'when_time', 'strength'):
            if it.get(k):
                e[k] = it[k]
        e['approved_by'], e['approved_at'] = r.get('decided_by', ''), r.get('decided_at', '')
        out.append(e)
    return out


def to_yaml(records: list[dict]) -> str:
    import yaml
    block = to_scenario(records)
    return yaml.safe_dump({'knowledge': block}, allow_unicode=True, sort_keys=False) if block else '# 승인된 공정 지식이 없습니다\n'


PRIOR_MEAN, PRIOR_SD = 0.3, 0.15     # 위험 신호: 1σ 오를 때 log(불량) +0.3 쪽으로 시작 (엔진 기본 사전 폭 0.3 안)


def apply_scenario(cfg: dict, df: pd.DataFrame) -> tuple[dict, pd.DataFrame, list[str]]:
    """시나리오 설정의 knowledge 블록을 데이터 · 설정에 반영. 블록이 없으면 그대로 돌려준다 (복사 없음)."""
    items = cfg.get('knowledge') or []
    if not items:
        return cfg, df, []
    cfg, df, notes = copy.deepcopy(cfg), df.copy(), []
    priors = {}
    for it in items:
        kid = it['id']
        if it['kind'] == 'normal_condition':
            m = condition_mask(it, df)
            if m is None:
                notes.append(f'{kid}: 조건 칼럼이 데이터에 없어 건너뜀')
                continue
            col = f'knw_{kid}'
            df[col] = m.astype(int)
            if cfg.get('task') == 'anomaly':
                a = cfg.setdefault('anomaly', {})
                a['context'] = list(a.get('context') or []) + [col]
            else:
                inc = (cfg.get('features') or {}).get('include')
                if inc and inc != 'auto':
                    cfg['features']['include'] = ([inc] if isinstance(inc, str) else list(inc)) + [col]
            notes.append(f'{kid}: 정상 조건 «{it.get("text", "")[:40]}» → {"맥락" if cfg.get("task") == "anomaly" else "특성"} {col} ({int(m.sum())}행 해당)')
        elif it['kind'] == 'risk_signal':
            if it.get('signal') not in df.columns:
                notes.append(f'{kid}: 신호 {it.get("signal")} 가 데이터에 없어 건너뜀')
                continue
            s = -1.0 if it.get('direction') == 'down' else 1.0
            priors[it['signal']] = (s * PRIOR_MEAN * float(it.get('strength', 1.0)), PRIOR_SD)
            notes.append(f'{kid}: 위험 신호 {it["signal"]} ({"↑" if s > 0 else "↓"}) → MILG 엔진 사전 정보')
    if priors:
        cfg['_knowledge_priors'] = priors
    return cfg, df, notes


# ---------------------------------------------------------------- 5. 로컬 서버 연결 (pilot · 연결 마법사 · 위젯)
class PilotKnowledge:
    """로컬 판정 서버(/api/knowledge/*)와 위젯 메모를 잇는다. 샘플 데이터는 연결 마법사가 등록한 것(connection_samples)을 쓴다.
    로컬 언어 모델은 환경변수 MILG_LOCAL_LLM_URL(예: http://127.0.0.1:11434) 이 있을 때만 쓴다."""

    def __init__(self, engine, onboarding=None):
        import os
        self.engine, self.onboarding = engine, onboarding
        self.store = Store(engine.db)
        url = os.environ.get('MILG_LOCAL_LLM_URL', '').strip()
        self.llm = local_llm(url, os.environ.get('MILG_LOCAL_LLM_MODEL', 'local')) if url else None

    def _frame(self, sample_id):
        if not sample_id:
            return None
        if self.onboarding is None:
            raise ValueError('샘플을 찾을 수 없습니다')
        return pd.DataFrame(self.onboarding.sample(sample_id))

    def parse(self, text, sample_id=None, columns=None, outcome_column=None, fail_value=None):
        df = self._frame(sample_id)
        cols = list(df.columns) if df is not None else [str(c) for c in (columns or [])]
        item = parse(text, cols, df=df, llm=self.llm)
        ev = check(item, df, outcome_column, fail_value) if df is not None else None
        return {'item': item, 'evidence': ev, 'kind_ko': KIND_KO.get(item['kind']), 'verdict_ko': VERDICT_KO.get((ev or {}).get('verdict'))}

    def add(self, actor, text=None, item=None, sample_id=None, outcome_column=None, fail_value=None, source='wizard'):
        if item is None:
            r = self.parse(text, sample_id, outcome_column=outcome_column, fail_value=fail_value)
            item, ev = r['item'], r['evidence']
        else:
            df = self._frame(sample_id)
            ev = check(item, df, outcome_column, fail_value) if df is not None else None
        return self.store.add(item, actor, source, evidence=ev)

    def check(self, id, sample_id, outcome_column=None, fail_value=None, item=None):
        cur = self.store.get(id)
        it = {**cur['item'], **(item or {})}
        ev = check(it, self._frame(sample_id), outcome_column, fail_value)
        return self.store.update(id, item, ev)

    def from_review(self, event_id, actor, note, request):
        """위젯 «조사 등록 · 보류» 메모 → 공정 지식 초안 (승인 전에는 아무것도 바꾸지 않는다)"""
        if not isinstance(note, str) or not note.strip():
            return None
        row = (request.get('rows') or [{}])[0]
        ctx = request.get('context') or {}
        cols = [k for k, v in row.items() if isinstance(v, (int, float, str)) and k != 'units'] + list(ctx)
        item = parse(note, cols, values={k: [str(v)] for k, v in ctx.items()}, llm=self.llm)
        item['event_id'] = event_id
        return self.store.add(item, actor, 'widget', scope=json.dumps(ctx, ensure_ascii=False))

    def handle(self, path, body):
        name = path.rsplit('/', 1)[-1]
        if name == 'parse':
            return self.parse(body['text'], body.get('sample_id'), body.get('columns'), body.get('outcome_column'), body.get('fail_value'))
        if name == 'evaluate':
            it = body['item']
            if not isinstance(it, dict):
                raise ValueError('item 이 필요합니다')
            ev = check(it, self._frame(body['sample_id']), body.get('outcome_column'), body.get('fail_value'))
            return {'item': it, 'evidence': ev, 'kind_ko': KIND_KO.get(it.get('kind')), 'verdict_ko': VERDICT_KO.get(ev.get('verdict'))}
        if name == 'add':
            return self.add(body.get('actor'), body.get('text'), body.get('item'), body.get('sample_id'), body.get('outcome_column'), body.get('fail_value'))
        if name == 'list':
            return {'items': self.store.list(body.get('status')), 'kind_ko': KIND_KO, 'verdict_ko': VERDICT_KO}
        if name == 'update':
            return self.store.update(body['id'], body.get('item'))
        if name == 'check':
            return self.check(body['id'], body['sample_id'], body.get('outcome_column'), body.get('fail_value'), body.get('item'))
        if name == 'decide':
            return self.store.decide(body['id'], body['decision'], body.get('actor'), body.get('reason', ''))
        if name == 'export':
            rec = self.store.approved()
            return {'yaml': to_yaml(rec), 'items': to_scenario(rec)}
        raise ValueError('Not found')
