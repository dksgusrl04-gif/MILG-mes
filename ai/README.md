# MLNG 공정 통합 AI (`mlng_ai`)

## 실패 사례 기반 신뢰성 검증 (2026-12-12)

연구·GitHub 사례와 현재 구현의 대조는 [연구 검토서](RESEARCH_FAILURE_REVIEW_20261212.md)에 정리했습니다.
저장소 루트에서 `powershell -NoProfile -ExecutionPolicy Bypass -File tools/Verify-MilgReliability.ps1`을 실행하면
`ai/reports/reliability/`에 회귀 테스트·코드 해시·증거 보고서를 생성합니다. 운영 모델이나 고객 DB는 변경하지 않습니다.

- `NormalBaseline.score(..., require_context=True)`: 센서 오류·맥락 누락·미학습 기준을 구분합니다. 정상 판정 전에 `eligible`와 `status`를 확인합니다.
- `NormalBaseline.fit`: 완전한 유효 행만 사용하고 `fit_audit`에 제외 건수를 기록합니다. 재학습은 이전 기준을 교체합니다.
- `CompanyEngine.predict_online`: 같은 입력의 점수가 요청 묶음에 따라 달라지지 않는 실시간 위험 점수입니다. 불량 확률이 아니며 별도 임계값 검증 후 연결합니다.
- `CompanyEngine.score`: 배치 상대순위 평가용입니다. 단건 호출은 더 이상 상수를 반환하지 않고 예외로 안내합니다. 실시간 호출자는 `predict_online`으로 전환해야 합니다.

- `alarm_budget`: 정상 기준 임계값의 오경보 보장 범위((c+1)/(n+1))를 내고, 확인된 정상 작업으로 약속이 깨졌는지 감시해 재보정을 제안합니다(승인 필요). 로컬 서버 `/api/alarm-budget`, 압입 판정 결과의 `alarm_budget`. 재현 시험: [reports/alarm-budget/report.md](reports/alarm-budget/report.md).

- `process_standards` · `consumable_ledger`: 7개 공정(MCT · 사출 · 용접 · 체결 · 압입 · 프레스 · 열처리) 기준서와 소모품 손상 원장. 현장 MES 에서 검증한 마모 누적·환산·추세·경보 방식을 공정 공통으로 옮겼습니다. `python -m mlng_ai standards` · `python -m mlng_ai ledger 공정 파일.csv`. 설명과 점검 결과: [PROCESS_STANDARDS_KO.md](PROCESS_STANDARDS_KO.md).
- 엔진 두 방식(A 학습형 · B 기준서형)을 같은 저장소에서 따로 버전을 붙여 키웁니다. 같은 데이터 · 같은 오경보 약속으로 비교: `python -m mlng_ai.compare_tracks --press … --precision … --cnc …` → [reports/track-compare/report.md](reports/track-compare/report.md). 규칙과 기록: [ENGINE_TRACKS_KO.md](ENGINE_TRACKS_KO.md).

이 검사는 소프트웨어 동작 증거이며 현장 정확도·경쟁사 대비 우월성 시험이 아닙니다.

새 점수의 임계값 평가 결과는 [운영 전환 검토](ONLINE_SCORE_RELEASE_20261212.md)를 참고하세요.
NASA 2개 소재·아크 4개 실험 조건 모두 승인 기준 미달이어서 **운영 라우트와 위젯은 기존 판정을 유지**합니다.

현장 연결용 파일럿 설치·실행·기업별 학습은 [PILOT_GUIDE_KO.md](PILOT_GUIDE_KO.md)를 참고하세요. `tools/Prepare-MilgPilot.ps1`로 검증 후 활성화하고 `tools/Start-MilgPilot.ps1`로 로컬 콘솔을 실행합니다. 공개 모델 시험과 현장 품질 검증은 구분해 표시합니다.

공정마다 다른 칼럼을 **이름 · 설명 · 단위 · 값 모양으로 해석**해 공통 엔진 + 공정별 기본 모델에서 출발하고, 공장마다 **그 고객 내부에서 허용된 데이터로만** 이어서 학습해 앞 공정까지 **원인 후보**를 제시하는 모델. 고객 간 결과는 공유하지 않는다.

```
칼럼 해석 (schema)  →  의미 슬롯 (features)  →  LOT 추적으로 앞 공정 연결  →  누적 베이즈 학습 (model)  →  검증 (engine)
 이름·단위·값 모양      «온도가 평소보다 몇 σ»     up: 슬롯                     공통 효과 + 공정별 보정          시간순 · 처음 보는 공정 · 정답 주입
```

| 단계 | 하는 일 | 파일 |
|---|---|---|
| 칼럼 의미 해석 | 역할(조건 · 결과 · 결과 세부 · 수량 · 범주 · 식별자 · 시각 · 설정값)과 물리량(온도 · 압력 · 전류 … 18종)을 제조 용어 사전 + 문자 n-그램 임베딩 + 단위 + 값 분포로 판단. 결과의 «세부 유형»(고장 모드)과 결과와 거의 같은 칼럼은 **누설로 자동 제외**. 애매한 칼럼만 (선택) Claude 에 물어보고, 사람이 확정한 값이 최우선 | `schema.py` `lexicon.py` |
| 공정 공통 표현 | 칼럼이 달라도 같은 자리: 물리량별 이탈 · 변동 증가 · 규격 이탈 · 사건 · 드문 범주 · 수량 과다 · 앞 공정(up:). «평소» 는 그 행 **이전까지** 쌓인 값으로만 (누적 · 미래 정보 없음) | `features.py` |
| 누적 학습 | log(기대 불량) = log(수량) + α공정 + Σ(β공통 + δ공정)·x. 배치마다 사후분포 갱신(라플라스), 망각 계수 · 입력 변화(PSI) 감지 시 빠른 적응, 공정 기준율 천천히 이동(상태 공간), 과산포 보정, **신뢰 게이트**(기준율보다 못하면 기준율로 물러남) | `model.py` |
| 적산 | 교체 · 정비(리셋)를 스스로 찾아 — 공구 · 금형 번호가 바뀌는 곳, 교체 사건 칼럼, 적산 값이 0 으로 떨어지는 곳 — 교체 뒤 누적 횟수 · 누적 생산량 · 누적 이탈량(CUSUM) · 지속 치우침(EWMA) · 규격 이탈 누적 | `features.py` |
| 비정형 ① 파형 | LOT 하나의 공정값 기록(열처리 온도 프로파일 · 프레스 타발 추이)에서 규격 밖 체류(이탈 적분) · 작업 중 기울기 · 요동 | `features.py` |
| 비정형 ② 문장 | 작업 메모 · 알람 · 정비 기록 같은 글 칼럼을 스스로 찾아 — 과거 글과 불량을 함께 쌓아 배우는 위험도(단어 · 글자 3-그램, 누적) + 이상 징후 단어 사전 | `features.py` `lexicon.py` |
| 검증 | ① 시간순 «예측 → 채점 → 학습» ② 처음 보는 공정: 다른 공정으로 미리 배운 모델 vs 처음부터 ③ 공정 간 원인 · 적산 · 문장: 정답을 심은 가상 데이터 (찾는가 · 오경보 없는가) ④ 실제 데이터 제거 실험 ⑤ 칼럼 해석: 처음 보는 이름 72개 | `engine.py` `holdout.py` |

## 실행 (ai/ 폴더에서)

```
pip install -r requirements.txt
python -m mlng_ai fetch          # 공개 데이터(UCI: AI4I 2020 · Cylinder Bands · SECOM) 받기
python -m mlng_ai train          # 학습 · 검증 → state/model.json · ../web/data/ai_model.json · reports/report.md (약 1분)
python -m mlng_ai map 파일.csv    # 처음 보는 CSV 칼럼 해석 (--llm: 애매한 칼럼만 Claude)
python -m mlng_ai compare4       # 4방식 비교 → reports/compare4.md
python -m pytest -q              # 시험
```

결과는 [reports/report.md](reports/report.md).

## 평가 기준 — 알림 허용량
불량이 드문 현장은 전체 정확도보다 «위험도 상위 10%만 알림했을 때 불량을 얼마나 잡는가» 로 본다 (`evaluate.py`).
`compare4` 는 같은 이후 기간 · 같은 허용량에서 ① 규칙(가장 크게 벗어난 조건) ② 자체 학습 ③ 공통 모델 그대로 ④ 공통 + 추가 학습을 학습량별로 비교한다 → [reports/compare4.md](reports/compare4.md).
현재 결과: 규칙 기준선이 강하고(정밀가공 검사 32% · AI4I 69%), 공통 모델의 이점은 데이터마다 일관되지 않다. 소량 공정(프레스 · 점용접 · MCT)은 평가 표본 부족으로 판단 보류.

## MCT 기본 모델 (`mct.py` · `normal.py`)
공통 엔진은 그대로 두고, 공정별 기본 모델을 따로 학습한다. 첫 공정은 MCT.
- 정답 규칙(사람이 정함): HMoTP 평균 마모 ≥ 200 µm · NASA 밀링 VB ≥ 0.2 mm → 공구 교체 필요. 마모 칼럼은 입력에서 뺀다.
- 평가: 공구 단위 교차검증(한 공구를 빼고 학습 → 그 공구로 평가). 입력 «센서만» · «센서 + 공구 누적 사용량» 을 나눠 본다.
- 정상 기준 모드: 정답이 없는 현장 데이터는 기준 기간의 «평소 범위» 를 배우고 이후 기간 알림 비율(오경보율)로 평가. 방법 자체는 정답이 있는 HMoTP 로 검증.
- 실행: `python -m mlng_ai mct <요약 폴더> [--site <현장 요약 폴더>]` → `reports/mct.md` · `state/base/mct.json`. 현장 결과는 현장 폴더에만 저장하고 저장소에 넣지 않는다.
- 결과: [reports/mct.md](reports/mct.md)
- Stiehl 2023 밀링 데이터(Mendeley zpxs87bjt8 v3, 설비 3대 × 공구 9개, h5 6,418개): `python -m mlng_ai stiehl <h5 폴더> <요약 폴더>` 로 가공 1회 = 한 행 요약(`stiehl_runs.csv`)을 만든 뒤 같은 `mct` 명령에 넣으면 함께 학습 · 평가하고, «설비 하나를 빼고 학습 → 그 설비로 평가» 도 추가로 낸다. 정답 기준 기본 VB ≥ 120 µm (`--vb` 로 변경).
- «교체 후 변화» 슬롯(`rel:up · rel:down · rel:mean`): 공구 · 금형 교체(리셋) 뒤 처음 10회 평균 대비 지금 값의 변화를 **방향을 살려** 본다. 기존 슬롯은 «평소보다 얼마나 벗어났나» 를 절댓값으로 봐서, 새 공구로 바뀌며 값이 떨어지는 것도 이상으로 읽었다. 저장된 옛 모델은 불러올 때 새 슬롯을 효과 0 으로 끼워 넣어 그대로 쓴다.

## 압입 기본 모델 · MCT 와 합친 모델 (`pressfit.py`)
- 데이터(CC BY 4.0): Delta 로봇 바퀴 림 조립(Zenodo 13641620, 힘 · 토크 6축, 3 · 4일차 라벨 무효로 제외) · CERTH 스냅핏 삽입(Zenodo 1209203).
- 곡선 1개 = 한 행 요약 (최대 · 최소 · 평균 · 표준편차 · 마지막 구간 · 최대 위치 · 기울기 · 봉우리 수). 곡선 길이는 넣지 않는다 — 실패하면 일찍 멈추는 기록이라 정답을 흘린다.
- `python -m mlng_ai pressfit <Delta CSV> <스냅핏 zip> <요약 폴더>` → `python -m mlng_ai mct-pressfit <MCT 요약 폴더> <압입 요약 폴더>` → [reports/mct_pressfit.md](reports/mct_pressfit.md)
- 평가: 따로 · 같은 공정 합침 · MCT + 압입 합침을 같은 조건(묶음 단위 교차검증)으로 비교.

## 공장별 모델 운영 (`service.py`)
`ingest` 데이터 적재(학습 없음) → `train_candidate` 후보 모델 학습 · 이후 구간에서 운영 모델과 비교 → `promote` 승인(운영 교체, 이전 모델 백업) → `rollback` 복구. 기록: `versions/` · `registry.json`. MES 화면: 더보기 › 분석 › **공정 통합 AI**.
서버(server/)에서는 `/ai/v1/map` (칼럼 해석) · `/ai/v1/update` (새 데이터로 누적 학습 1회) · `/ai/v1/status`.

## 데이터
- MLNG 데모 공장 5개 공정 (`web/data/demo.json`): 열처리 · 프레스 · 점용접 · MCT 가공 · 정밀가공 검사
- 공개 3개 (UCI, CC BY 4.0): AI4I 2020 예지보전 · Cylinder Bands 인쇄 불량 · SECOM 반도체 (칼럼 이름 없음)
- 협력사 데이터는 쓰지 않는다
