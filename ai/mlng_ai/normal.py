"""정상 기준 모드 — 불량(정답) 칼럼이 없는 데이터에서 «평소 범위» 를 배우고, 벗어난 정도를 이상 점수로 낸다.

  NormalBaseline.fit(df, cols, group)   기준 기간 데이터로 칼럼별 중앙값 · 산포(MAD) 를 그룹마다 학습
  .score(df)                            이상 점수 · 가장 크게 벗어난 칼럼 · 기준 유무
  임계값                                 기준 기간 점수의 q 분위 (기본 99% → 기준 기간 알림 1%)

기준 다듬기(trim, 선택): 라벨 없이 잡은 기준 기간(설치 첫 주 등)에는 불량이 섞일 수 있다.
  trim=0.05~0.1 이면 그룹마다 점수 상위 trim 비율을 빼고 다시 학습하기를 rounds 번 반복한다.
  공개 데이터 점검(2026-11-30): Bosch CNC 각 설비 첫 기간(불량 섞임, 라벨 미사용) 기준 AUC 0.59 → 0.69,
  MetroPT-3 고장 섞인 기준 0.982 → 0.987. 정상이 확인된 깨끗한 기준에서는 오히려 낮아질 수 있어(0.94 → 0.85) 기본값은 0(끔).

정답이 없으니 «불량을 맞혔다» 는 주장은 하지 않는다. 평가는
  · 오경보율: 학습에 쓰지 않은 이후 기간의 정상 데이터에서 알림 비율
  · (정답이 있는 데이터로) 방법 검증: 점수가 실제 마모 · 불량과 함께 오르는가
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .schema import sense_table


def condition_columns(df: pd.DataFrame, meta: dict | None = None) -> list[str]:
    """칼럼 해석으로 «조건» 칼럼만 고른다 (식별자 · 시각 · 결과 · 값이 하나뿐인 칼럼 제외)"""
    S = sense_table(df, meta or {})
    return [c for c, s in S.items() if s.role == 'param' and pd.api.types.is_numeric_dtype(df[c]) and df[c].nunique(dropna=True) > 2]


class NormalBaseline:
    def __init__(self, q: float = 0.99, min_rows: int = 20, zcap: float = 10.0, trim: float = 0.0, rounds: int = 2):
        self.q, self.min_rows, self.zcap = q, min_rows, zcap
        if not 0.0 <= trim < 0.5:
            raise ValueError('trim must be in [0, 0.5)')
        self.trim, self.rounds = float(trim), int(rounds)
        self.cols: list[str] = []
        self.ref: dict = {}          # 그룹 → (중앙값, 산포, 임계값, 행 수)

    @staticmethod
    def _key(df, group):
        if not group:
            return pd.Series(['*'] * len(df), index=df.index)
        g = group if isinstance(group, list) else [group]
        return pd.Series(['|'.join(str(v) for v in row) for row in df[g].itertuples(index=False, name=None)], index=df.index, dtype=object)

    def _z(self, X, med, sc):
        return np.clip((X - med) / sc, -self.zcap, self.zcap)

    def _score_z(self, Z):
        Z = np.nan_to_num(Z)
        return np.sqrt((Z * Z).mean(1))

    def fit(self, df: pd.DataFrame, cols: list[str], group=None):
        # A refit replaces the reference population, including removed contexts.
        self.ref = {}
        self.cols, self.group = list(cols), group
        if not cols or len(set(cols)) != len(cols):
            raise ValueError('Normal reference requires distinct sensor columns')
        if not 0 < self.q < 1 or self.min_rows < 2 or self.zcap <= 0:
            raise ValueError('Invalid normal reference parameters')
        values = df[cols].apply(pd.to_numeric, errors='coerce')
        valid = np.isfinite(values.to_numpy(float)).all(axis=1)
        if group:
            groups = group if isinstance(group, list) else [group]
            valid &= df[groups].notna().all(axis=1).to_numpy()
        self.fit_audit = {'input_rows': len(df), 'valid_rows': int(valid.sum()),
                          'excluded_rows': int((~valid).sum())}
        df = df.copy()
        df[cols] = values
        df = df.loc[valid]
        if len(df) < self.min_rows:
            raise ValueError('Insufficient complete rows for normal reference')
        if self.trim > 0:
            d = df
            for _ in range(max(1, self.rounds)):
                self.ref = {}
                self._fit(d, cols, group)
                s = self.score(d)['score']
                lim = s.groupby(self._key(d, group).to_numpy()).transform(lambda v: v.quantile(1 - self.trim))
                keep = (s <= lim) | s.isna()
                if keep.all():
                    break
                d = d[keep.to_numpy()]
            self.ref = {}
            return self._fit(d, cols, group)
        return self._fit(df, cols, group)

    def _fit(self, df: pd.DataFrame, cols: list[str], group=None):
        self.cols, self.group = list(cols), group
        X = df[self.cols].to_numpy(float)
        keys = self._key(df, group).to_numpy()
        for k in ['*'] + sorted(set(keys)):
            m = np.ones(len(df), bool) if k == '*' else keys == k
            if m.sum() < self.min_rows:
                continue
            Xk = X[m]
            med = np.nanmedian(Xk, 0)
            mad = 1.4826 * np.nanmedian(np.abs(Xk - med), 0)
            sd = np.nanstd(Xk, 0)
            sc = np.where(mad > 1e-9, mad, np.where(sd > 1e-9, sd, 1.0))
            s = self._score_z(self._z(Xk, med, sc))
            self.ref[k] = (med, sc, float(np.quantile(s, self.q)), int(m.sum()))
        return self

    def score(self, df: pd.DataFrame, *, require_context: bool = False) -> pd.DataFrame:
        """Return explicit decision eligibility; fallback scores are reference-only.

        Legacy callers retain global fallback scores. Use require_context=True to
        abstain from scoring unseen contexts. Missing inputs never mean normal.
        """
        X = df.reindex(columns=self.cols).apply(pd.to_numeric, errors='coerce').to_numpy(float)
        valid = np.isfinite(X).all(axis=1)
        groups = self.group if isinstance(self.group, list) else ([self.group] if self.group else [])
        context_valid = df.reindex(columns=groups).notna().all(axis=1).to_numpy()
        keys = self._key(df.reindex(columns=list(dict.fromkeys([*df.columns, *groups]))), self.group).to_numpy()
        out = np.full(len(df), np.nan)
        thr = np.full(len(df), np.nan)
        top = np.array([''] * len(df), dtype=object)
        own = np.zeros(len(df), bool)
        scope = np.full(len(df), 'none', dtype=object)
        for k in set(keys):
            m = (keys == k) & valid & context_valid
            if not m.any():
                continue
            ref = self.ref.get(k)
            own[m] = ref is not None
            if ref is None and not require_context:
                ref = self.ref.get('*')
            if ref is None:
                continue
            scope[m] = 'context' if own[m].all() and self.group else 'global'
            med, sc, th, _ = ref
            Z = self._z(X[m], med, sc)
            out[m] = self._score_z(Z)
            thr[m] = th
            top[m] = np.array(self.cols, dtype=object)[np.nanargmax(np.abs(np.nan_to_num(Z)), 1)]
        status = np.where(np.isfinite(out), np.where(out > thr, 'ALERT', 'NORMAL'), 'NO_BASELINE').astype(object)
        status[np.isfinite(out) & ~own] = 'REFERENCE_ONLY'
        status[~context_valid] = 'CONTEXT_MISSING'
        status[~valid] = 'INVALID_INPUT'
        top[~valid] = 'sensor_missing'
        return pd.DataFrame({'score': out, 'threshold': thr, 'alert': out > thr, 'top': top,
                             'own_baseline': own, 'status': status, 'baseline_scope': scope,
                             'eligible': np.isin(status, ['NORMAL', 'ALERT']),
                             'missing_features': [','.join(np.asarray(self.cols)[~row]) for row in np.isfinite(X)]}, index=df.index)

    def to_dict(self) -> dict:
        return {'q': self.q, 'trim': self.trim, 'cols': self.cols, 'group': self.group,
                'fit_audit': getattr(self, 'fit_audit', {}),
                'ref': {k: {'median': list(map(float, v[0])), 'scale': list(map(float, v[1])), 'threshold': v[2], 'rows': v[3]} for k, v in self.ref.items()}}
