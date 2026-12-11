"""오경보 예산 — 정상 기준으로 정한 임계값의 «오경보율 보장 범위» 를 숫자로 내고, 현장에서 그 보장이 깨지면 스스로 알린다.

왜 필요한가 (MILG 실패 기록)
  검증 구간에서 정상 오경보 5% 로 맞춘 임계값이 다른 조건 · 기간에서는 지켜지지 않았다.
  MCT 기준선 비교 9~22%, 아크 용접 기업 점수 시험 11.6~23.7%, 협력 업체 3주차 7% (설계 1%).
  임계값을 잘 고르는 것만으로는 부족하고, 운영 중에 «약속한 오경보율이 깨졌는지» 를 감시해야 한다.

1. 보장 범위   guarantee(normal_scores, threshold)
   확인된 정상 n건 중 임계값을 넘은 것이 c건이면, 같은 조건의 새 정상 작업이 알림을 낼 확률 ≤ (c+1)/(n+1).
   (교환 가능성 가정 — 같은 조건 · 같은 공정이면 성립. 분포 가정 없음, 표본 크기에 맞는 정확한 상한)
   calibrate(normal_scores, alpha)  → 보장 범위가 alpha 이하가 되는 가장 낮은 임계값. 정상이 1/alpha − 1 건보다 적으면 거절.

2. 감시        AlarmBudget.observe(alert)  — 검사로 «정상» 이 확인된 작업마다 호출
   CUSUM 누적 우도비: 오경보율이 예산(보장 범위) 그대로인지, 예산의 2배(최소 +5%p)로 올랐는지.
   누적값이 ln(1/delta) 를 넘으면 EXCEEDED. 조건이 그대로일 때 잘못 울리는 평균 간격 ≥ 1/delta 건 (Lorden).
   상태: COLLECTING(정상 확인 20건 미만) · OK · WATCH(누적값이 한계의 절반 이상) · EXCEEDED

3. 재보정 제안  AlarmBudget.proposal()
   EXCEEDED 이후 확인된 최근 정상들로 새 임계값과 그 보장 범위를 계산해 «제안» 만 한다.
   적용은 사람이 승인한다 (기존 후보 학습 → 비교 → 승인 절차). 알림 자체를 조용히 끄지 않는다.

한계
  - 보장은 «같은 조건이 이어지는 동안» 의 이야기다. 조건이 바뀌면 깨질 수 있고, 그래서 2번 감시가 있다.
  - 감시는 검사로 확인된 정상만 센다. 확인이 늦으면 감지도 늦다.
  - 재보정은 오경보를 줄이는 대신 검출률이 낮아질 수 있다. 둘을 함께 보고한다.
"""
from __future__ import annotations

import math
from collections import deque

import numpy as np

FORMAT = 'milg_alarm_budget_v1'


def _scores(normal_scores) -> np.ndarray:
    s = np.asarray(normal_scores, float).ravel()
    if not len(s) or not np.isfinite(s).all():
        raise ValueError('확인된 정상 점수가 비었거나 유한하지 않습니다')
    return s


def guarantee(normal_scores, threshold: float) -> dict:
    """임계값이 정해져 있을 때 보장되는 오경보 상한 (c+1)/(n+1)"""
    s = _scores(normal_scores)
    if not np.isfinite(threshold):
        raise ValueError('임계값이 유한하지 않습니다')
    n, c = len(s), int((s > threshold).sum())
    return {'normals': n, 'exceed': c, 'false_alarm_bound': (c + 1) / (n + 1), 'threshold': float(threshold)}


def min_normals(alpha: float) -> int:
    """alpha 를 보장하려면 필요한 최소 정상 건수"""
    if not 0 < alpha < 1:
        raise ValueError('alpha 는 0~1 사이')
    return math.ceil(1 / alpha) - 1


def calibrate(normal_scores, alpha: float) -> dict:
    """보장 범위 ≤ alpha 인 가장 낮은 임계값 = 정상 점수의 ⌈(n+1)(1−alpha)⌉ 번째 값"""
    s = np.sort(_scores(normal_scores))
    n = len(s)
    if n < min_normals(alpha):
        raise ValueError(f'오경보 {alpha:.0%} 를 보장하려면 확인된 정상이 {min_normals(alpha)}건 이상 필요합니다 (지금 {n}건)')
    k = math.ceil((n + 1) * (1 - alpha))
    out = guarantee(s, float(s[k - 1]))
    out['alpha'] = float(alpha)
    return out


class AlarmBudget:
    """확인된 정상 작업의 알림 여부로 «약속한 오경보율» 이 지켜지는지 감시한다."""

    def __init__(self, threshold: float, budget: float, delta: float = 0.002, min_normals: int = 20, window: int = 50,
                 alt: float | None = None):
        if not 0 < budget < 1 or not 0 < delta < 1 or not np.isfinite(threshold):
            raise ValueError('budget · delta 는 0~1, threshold 는 유한해야 합니다')
        self.threshold, self.budget, self.delta = float(threshold), float(budget), float(delta)
        self.alt = float(alt) if alt else min(0.95, max(2 * self.budget, self.budget + 0.05))
        self.min_normals, self.window = int(min_normals), int(window)
        self.limit = math.log(1 / self.delta)
        self.reset()

    def reset(self):
        self.n = self.fa = 0
        self.cusum = 0.0
        self.exceeded_at = None
        self.recent: deque = deque(maxlen=self.window)       # 최근 확인된 정상 점수 (재보정 제안용)
        self.since: list = []                                 # 초과 감지 이후 확인된 정상 점수

    def observe(self, score: float, alert: bool | None = None) -> str:
        """검사로 정상이 확인된 작업 1건. alert 를 주지 않으면 score > threshold 로 본다."""
        if not np.isfinite(score):
            raise ValueError('점수가 유한하지 않습니다')
        a = bool(score > self.threshold) if alert is None else bool(alert)
        self.n += 1
        self.fa += a
        up, down = math.log(self.alt / self.budget), math.log((1 - self.alt) / (1 - self.budget))
        self.cusum = max(0.0, self.cusum + (up if a else down))
        self.recent.append(float(score))
        if self.exceeded_at is None and self.n >= self.min_normals and self.cusum >= self.limit:
            self.exceeded_at = self.n
        if self.exceeded_at is not None:
            self.since.append(float(score))
        return self.status()

    def status(self) -> str:
        if self.exceeded_at is not None:
            return 'EXCEEDED'
        if self.n < self.min_normals:
            return 'COLLECTING'
        return 'WATCH' if self.cusum >= self.limit / 2 else 'OK'

    def summary(self) -> dict:
        return {'status': self.status(), 'budget': self.budget, 'confirmed_normals': self.n, 'false_alarms': self.fa,
                'observed_rate': self.fa / self.n if self.n else None, 'cusum': round(self.cusum, 3),
                'limit': round(self.limit, 3), 'exceeded_after_normals': self.exceeded_at,
                'mean_normals_between_false_triggers_at_least': round(1 / self.delta)}

    def proposal(self, alpha: float | None = None, use: str = 'recent') -> dict | None:
        """초과가 감지된 뒤의 재보정 제안 (승인 전에는 적용하지 않는다)"""
        alpha = alpha or self.budget
        pool = self.since if use == 'since' else list(self.recent)
        if len(pool) < min_normals(alpha):
            return None
        out = calibrate(pool, alpha)
        out.update(previous_threshold=self.threshold, requires_approval=True, source=use)
        return out

    def to_dict(self) -> dict:
        return {'format': FORMAT, 'threshold': self.threshold, 'budget': self.budget, 'delta': self.delta, 'alt': self.alt,
                'min_normals': self.min_normals, 'window': self.window, 'n': self.n, 'fa': self.fa, 'cusum': self.cusum,
                'exceeded_at': self.exceeded_at, 'recent': list(self.recent), 'since': self.since}

    @classmethod
    def from_dict(cls, d: dict) -> 'AlarmBudget':
        if d.get('format') != FORMAT:
            raise ValueError('Unknown alarm budget format')
        o = cls(d['threshold'], d['budget'], d['delta'], d['min_normals'], d['window'], d['alt'])
        o.n, o.fa, o.cusum, o.exceeded_at = d['n'], d['fa'], d['cusum'], d['exceeded_at']
        o.recent.extend(d['recent'])
        o.since = list(d['since'])
        return o
