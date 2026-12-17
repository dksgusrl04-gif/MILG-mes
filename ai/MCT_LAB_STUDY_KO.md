# MILG Factory Lab 공정 실험

[연구용 화면](../factory-lab/study.html)에서 조건을 바꾸고 작업별 마모 측정과 두 경보 방식을 비교할 수 있다. 연구용 결과만 내보내며 운영 판정·학습 상태·위젯을 변경하지 않는다.

## 실험 결과

| 평가 범위 | 비교 기준 | 후보 | 판단 |
|---|---|---|---|
| NASA T13~16 고정 시험 | 14/23 검출, 정상 0/6 경보 | 22/23 검출, 정상 0/6 경보 | 정상 표본 부족 |
| NASA 공구 네 개씩 교차시험 | 미검출 28/96, 오경보 1/49 | 미검출 16/96, 오경보 2/49 | 오경보 증가 |
| Stiehl 설비별 세 번째 공구 | 시간 규칙 278/292 검출, 정상 8/1,883 경보 | 292/292 검출, 정상 12/1,883 경보 | M3 오경보 증가 |
| Stiehl 공구 순환 시험 9개 | 미검출 113, 오경보 23 | 미검출 92, 오경보 47 | 다른 공구에서도 오경보 증가 |
| Figshare 별도 수명 예측 | 회차 규칙 6/12 검출, 정상 10/195 경보 | 0/12 검출, 정상 0/195 경보 | 검출 기준 미달 |

한 공구의 반복 관측은 서로 연관돼 있다. 특히 Stiehl 고정 시험은 세 공구를 측정한 결과다. 후보 설계 과정에서 확인한 기존 공개 자료의 재평가이며 현장 검증 결과로 사용할 수 없다. [기존 승격 기준](MCT_TRIAL_KO.md)을 유지했다.

## 적용 방식과 해석

- [NASA Milling Wear](https://data.nasa.gov/dataset/milling-wear)에서 공구별 기준 도달 시점과 센서 파형을 사용했다. [이전 후보](mlng_ai/mct_transfer.py)에 재질·절입량·이송량 조합별 정상 관측 시점과 마모 전환 구간 중점을 고려하는 추가 경보 제한을 적용했다. 비교 가능한 정상 기록이 없을 때 기존 점수를 유지한다. 이전 보정 후보와 고정 시험 및 교차시험의 미검출·오경보 합계는 같다. 검증 정상 17건과 시험 정상 6건은 최소 19건에 각각 미달한다. 주축 DC 신호를 0.9배·1배·1.1배로 변경하면 후보는 23건 중 각각 21·22·22건을 검출한다. 나머지 신호와 실제 마모는 고정했다. 재질과 가공 조건은 해당 실험 기록을 고르는 필터다.
- [Tobias Stiehl, 2023, v3](https://doi.org/10.17632/zpxs87bjt8.3), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). 공개 목록과 대조한 가공 요약을 바탕으로 공구 번호 순서상 첫 공구로 학습하고 둘째로 보정했다. 이전 두 공구의 마지막 정상 누적 접촉 시간 중 빠른 시점부터 토크·절삭력 변화가 큰 작업에 조기 점검을 추가한다. 늦은 시점을 넘기면 항상 기존 시간 기준으로 점검한다. 두 공구가 있는 동일 설비에만 적용되는 실험이며 시간 순서가 확인된 신규 설비 실증은 아니다. 작업을 더 일찍 점검하는 선택지는 후보에만 적용한다. 점검 후 생산 경로가 그대로인 재생 시험이다.
- [Piecuch & Żabiński, Figshare 28589216](https://doi.org/10.6084/m9.figshare.28589216), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). 센서 특징과 메타데이터 파일을 대조했다. 968행 중 공구 2의 34회차로 중복 기록된 두 행을 제외했다. 남은 수명 5회 이하를 실험 정답으로 정했다. 수명·정규화된 수명·파일명은 입력에서 제외했다. 같은 시편과 공구는 분할을 넘지 않는다. 학습은 공구 유형 1이고 시험은 유형 2이므로 적용 범위 변화가 있다. 이 자료로 NASA의 직접 마모 정답을 보충하지 않았다.

## 재현

저장소 ai 폴더에서 실행한다. 기존 MCT-review의 파일 목록과 가공 요약, transfer/input 하위 NASA_Milling_Wear_mill.zip, extension 아래 Figshare 파일 두 개가 필요하다. 연구 계수와 결과는 reports/mct-trial에 저장된다. 공개용 파일에는 파형 구간별 범위, 요약 신호, 가공 조건과 미리 계산한 판정만 포함했다.

```powershell
python -B -X utf8 -m mlng_ai.mct_lab_study "$env:LOCALAPPDATA\MILG\MCT-review" --export ../factory-lab/study.json
python -B -X utf8 -m pytest -q tests/test_mct_lab_study.py tests/test_mct_transfer.py tests/test_mct_watch.py tests/test_factory_lab.py tests/test_mct.py
```
