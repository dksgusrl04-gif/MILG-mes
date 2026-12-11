"""기업 전용 엔진 만들기 — 기본 엔진(여러 공정 · 설비로 학습한 CumulativeModel)을 그 기업 테스트 파일로 전용화해 넘긴다.

  1. 납품용으로 다른 기업 몫을 지운다            strip(base)            공정 기준율 · 공정별 보정 삭제, 공통 효과(β)만 남김 (예측은 그대로 — 정규분포 주변화)
  2. 기업 간 차이로 «전용 보정» 의 사전 폭을 정한다   between_company_tau(base)   여러 기업의 공정별 보정(δ)이 서로 얼마나 달랐나 (계층 베이즈 · 경험적)
  3. 그 기업 테스트 파일로 갱신                   adapt(base, Z, y)       위 폭으로 δ 를 묶어 둔 채 누적 갱신 → 기본 지식을 잃지 않는다
  4. 점수                                      CompanyEngine.score     데이터가 적을 땐 공통 효과 쪽, 쌓일수록 전용 쪽 (가중 n / (n + n_half))
  5. 납품 · 이어 학습                           to_dict / from_dict · learn()   JSON 하나로 넘기고 고객 쪽에서 계속 갱신

공개 데이터 6종 · 가상 기업 17곳 시뮬레이션(2026-12-01): 기본 사전폭(δ 1.0)으로 바로 갱신하면 테스트 파일 10~20행에서
기본 엔진보다 크게 나빠졌고(평균 AUC 0.77 → 0.71), 이 방식은 10행 0.78 · 50행 0.81 · 200행 0.83 으로
«기본 그대로» · «처음부터» · «같은 행 수 부스팅» 보다 대부분 높았다. 정상 기준 점수 섞기는 효과가 일정하지 않아 넣지 않았다.
"""
from __future__ import annotations

import copy

import numpy as np
from scipy.special import expit
from scipy.stats import rankdata

from .model import CumulativeModel

KEY = 'company'


def strip(base: CumulativeModel, keep: tuple = ()) -> CumulativeModel:
    M = copy.deepcopy(base)
    for p in [p for p in M.procs if p not in keep]:
        M.reset_process(p)
    return M


def between_company_tau(base: CumulativeModel, floor: float = 0.01, cap: float = 1.0, default: float = 0.3) -> np.ndarray:
    """기본 엔진 안 공정(기업)들의 공정별 보정 δ 가 슬롯마다 얼마나 퍼져 있었나 → 새 기업 δ 의 사전 표준편차"""
    D = np.array([base.m[base._idx(p)[1]] for p in base.procs])
    if len(D) < 2:
        return np.full(base.K, default)
    v = D.var(0, ddof=1) if len(D) > 2 else (D ** 2).mean(0)
    return np.sqrt(np.clip(v, floor ** 2, cap ** 2))


def _update(M, Z, y, lam=1.0):
    M.update([(KEY, np.asarray(Z, float), np.asarray(y, float), np.ones(len(y)))], lam=lam, weight_cap=1e9, iters=50)


class CompanyEngine:
    def __init__(self, model: CumulativeModel, beta0: np.ndarray, rows: int, n_half: float = 50.0):
        self.model, self.beta0, self.rows, self.n_half = model, np.asarray(beta0, float), int(rows), float(n_half)

    @classmethod
    def build(cls, base: CumulativeModel, Z, y, n_half: float = 50.0) -> 'CompanyEngine':
        Z, y = cls._validate_training(Z, y, base.K)
        if not np.isfinite(n_half) or n_half <= 0:
            raise ValueError('n_half must be finite and positive')
        tau = between_company_tau(base)
        beta0 = base.m[:base.K].copy()
        M = strip(base)
        y = np.asarray(y, float)
        M.add_process(KEY, (y.sum() + .5) / (len(y) + 1))
        _, d = M._idx(KEY)
        M.S[d, d] = tau ** 2
        _update(M, Z, y)
        return cls(M, beta0, len(y), n_half)

    def learn(self, Z, y, lam: float = 1.0):
        """납품 후 고객 쪽 누적 학습 (확인된 판정만)"""
        Z, y = self._validate_training(Z, y, self.model.K)
        if not np.isfinite(lam) or not 0 < lam <= 1:
            raise ValueError('lam must be in (0, 1]')
        _update(self.model, Z, y, lam)
        self.rows += len(y)
        return self

    def weight(self) -> float:
        return self.rows / (self.rows + self.n_half)

    def score(self, Z) -> np.ndarray:
        """위험 점수 (순위용, 0~1). 공통 효과 점수와 전용 엔진 점수를 각각 백분위로 바꿔 섞는다."""
        Z = self._validate_inputs(Z, self.model.K)
        if len(Z) < 2:
            raise ValueError('Batch ranking needs at least two rows; use predict_online for live inference')
        b = Z @ self.beta0
        c = np.log(self.model.predict(KEY, Z, np.ones(len(Z)))[0] + 1e-12)
        r = lambda s: (rankdata(s, method='average') - 0.5) / len(s)
        return (1 - self.weight()) * r(b) + self.weight() * r(c)

    def prob(self, Z) -> np.ndarray:
        """불량 확률 (전용 엔진)"""
        Z = self._validate_inputs(Z, self.model.K)
        return self.model.prob(KEY, self.model.predict(KEY, np.asarray(Z, float), np.ones(len(Z)))[0])

    @staticmethod
    def _validate_inputs(Z, features):
        Z = np.asarray(Z, float)
        if Z.ndim != 2 or Z.shape[1] != features or not np.isfinite(Z).all():
            raise ValueError('Invalid company inputs: shape or non-finite sensor features')
        return Z

    @classmethod
    def _validate_training(cls, Z, y, features):
        Z = cls._validate_inputs(Z, features)
        y = np.asarray(y, float)
        if y.ndim != 1 or len(y) != len(Z) or not len(y) or not np.isfinite(y).all() or (y < 0).any():
            raise ValueError('Invalid company training outcomes')
        return Z, y

    def predict_online(self, Z) -> dict:
        """Batch-independent live scores, NOT calibrated defect probabilities.

        No batch ranks and no fit at inference. Thresholds must be validated
        specifically for this score; never reuse percentile-score thresholds.
        """
        Z = self._validate_inputs(Z, self.model.K)
        if not len(Z):
            scores = np.array([], dtype=float)
        else:
            common = Z @ self.beta0
            local = np.log(self.model.predict(KEY, Z, np.ones(len(Z)))[0] + 1e-12)
            scores = expit((1 - self.weight()) * common + self.weight() * local)
        return {'score_type': 'company_blended_log_intensity_v1',
                'risk_score': scores, 'calibrated_probability': False,
                'requires_threshold_validation': True, 'adaptation_weight': self.weight()}

    def to_dict(self) -> dict:
        return {'format': 'milg_company_engine_v1', 'model': self.model.to_dict(), 'beta0': self.beta0.tolist(), 'rows': self.rows, 'n_half': self.n_half}

    @classmethod
    def from_dict(cls, d: dict) -> 'CompanyEngine':
        if d.get('format') != 'milg_company_engine_v1':
            raise ValueError('Unknown company engine format')
        return cls(CumulativeModel.from_dict(d['model']), np.array(d['beta0']), d['rows'], d['n_half'])
