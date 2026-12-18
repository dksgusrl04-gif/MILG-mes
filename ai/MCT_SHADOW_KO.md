# MCT 숄더 밀링 비교 모드

기존 점수와 경보는 그대로 둔다. 같은 절삭 작업에서 시간 기준, 보정 전 후보, 보정 후 후보가 각각 점검을 요청했을지 따로 기록한다. 작업자는 위젯에서 세 판단을 볼 수 있다. 비교 결과는 설비 제어, 품질 합불, 자동 학습 정답에 쓰지 않는다.

## 확인한 범위

[Factory Lab](../factory-lab/study.html)에서 Stiehl, M3 · M3T9, 기존 후보 → 보정 후, 기존 기준 유지를 선택해 ‘선택 작업을 위젯으로 보기’를 누른다. 공개 사이트는 미리 계산한 기록을 재생한다. 점검 시점을 임의로 바꾸면 위젯 미리보기가 숨겨진다. 실제 연동은 로컬 Python 엔진과 동일한 위젯을 쓴다.

| 비교 범위 | 직전 후보 검출 → 보정 검출 | 직전 후보 오경보 → 보정 오경보 | 시간 기준 오경보 |
|---|---:|---:|---:|
| 설비별 세 번째 공구 총 2,175건 | 292 → 292 / 292 | 12 → 8 / 1,883 | 8 |
| 공구 9개 순환 | 783 → 783 / 875 | 47 → 37 / 5,543 | 23 |
| 학습·보정 역할 교환 | 780 → 780 / 875 | 90 → 78 / 5,543 | 23 |

세 행은 같은 공개 기록을 재사용한다. [Stiehl 2023, Mendeley v3, CC BY 4.0](https://doi.org/10.17632/zpxs87bjt8.3)의 VB 120 µm를 연구 경계로 사용했다. 숫자는 경계를 넘은 가공 기록 수다. 이 자료에서 공구 번호 순서는 실제 시간순을 보증하지 않는다. 정방향 7/9, 역방향 9/9 분할에서 [기존 적용 기준](mlng_ai/mct_trial.py)을 충족하지 못했다. 운영 경보 변경은 보류한다.

공개 기록 재현은 ai 디렉터리에서 실행한다. 원자료 폴더에 stiehl_runs.csv와 filelist.csv가 필요하다. 임시 상태에 설치된 릴리스 포인터만 복사하고, 실제 작업 DB와 구분한다. 시간 순서를 표현하는 가상 시각과 원자료의 접촉 시간 단위를 쓴다. 원자료 라벨은 비교 설정용 과거 공구 두 개와 사후 정답 확인에만 쓴다.

```powershell
python -m mlng_ai.mct_shadow_replay "$env:LOCALAPPDATA/MILG/MCT-review" --state state --out reports/mct-trial/shadow-replay.json
```

## 현장 설정

고객마다 별도의 상태 디렉터리를 쓴다. 현장에 합의된 마모 기준과 검사 결과가 있어야 한다. 같은 설비·품번·버전이 있는 프로그램·공구 계열에서 순서대로 사용한 서로 다른 공구 두 개를 준비한다. 두 공구의 LOT를 분리하고 각각 첫 작업부터 순서대로 수집한다. 첫 공구로 학습하고 두 번째로 기준을 고정한다. 각 공구에서 정상 19건 이상, 마모 10건 이상이 필요하다. 정답을 복사해 작업 수를 늘리지 않는다. 검사 누락이나 수명 중간부터 수집한 기록은 제외 사유를 별도로 기록한다.

과거 작업 파일 history.csv는 UTF-8로 작성한다. 첫 줄은 다음과 같다.

```csv
machine_id,part_number,program,tool_family,tool_run_id,tool_step,cycle_id,lot_id,observed_at,contact_time,unit,force_unit,torque_unit,torque_spindle_rms,force_x_rms,force_y_rms,force_z_rms,inspection_id,wear_label,criterion
```

- tool_run_id는 실물 공구 교체마다 새 값으로 부여한다. tool_step은 1부터 연속 증가한다. 시각은 시간대가 있는 ISO 8601 형식, contact_time은 공구별 단조 증가하는 누적 절삭 접촉 시간이다. 단위는 s 또는 min으로 통일하고 힘은 N, 토크는 N*m를 쓴다.
- wear_label은 확인된 정상 0, 합의된 마모 기준 이상 1이다. criterion에는 측정 방법과 경계값을 포함한 검사 규격 버전을 넣는다. cycle_id와 inspection_id는 각각 중복될 수 없다.
- 다음 명령에서 state는 해당 고객 전용 디렉터리로 바꾼다. 두 번째 명령만 비교를 켠다. 출력된 ID를 보관한다. 동일 범위에 다시 등록하면 새 평가가 시작되며 기존 결과는 보존된다.

```powershell
python -m mlng_ai.mct_comparison --state state prepare history.csv
python -m mlng_ai.mct_comparison --state state prepare history.csv --enable-comparison
```

MES가 기존 /api/cycle 요청의 최상위에 다음 필드를 추가한다. 예시 값은 현장에 맞게 바꾼다. 기존 process=mct_stiehl, context, cycle_id, lot_id, rows와 인증은 그대로 필요하다. rows에는 /api/contract에 표시된 전체 센서 요약 또는 절삭 구간 파형을 보낸다. 과거 학습용 네 RMS만으로는 기존 모델의 입력이 충족되지 않는다.

```json
{
  "tool_run_id": "tool-003",
  "tool_step": 1,
  "observed_at": "2026-12-18T10:00:00+09:00",
  "mct_comparison": {
    "tool_family": "mill-A",
    "contact_time": 12,
    "unit": "s",
    "force_unit": "N",
    "torque_unit": "N*m"
  }
}
```

설정 누락, 단위·모델 불일치, 시간 역전, 이전 공구 재사용 등은 비교를 보류한다. 기존 입력 규격 오류는 기존 API에서 거부한다. 중간 작업이 빠지면 다음 새 공구부터 다시 시작한다. 기업별 현장 모델이 우선 적용된 요청은 비교에서 제외한다. 요청 자체가 누락되면 엔진이 관측할 수 없으므로 MES 작업 대장과 대조한다.

## 사후 평가와 중지

첫 신규 공구는 검증, 그 뒤 공구는 시험이다. 두 구간은 시간과 LOT가 겹치면 안 된다. 정답 파일 inspections.csv는 cycle_id,inspection_id,wear_label,criterion 네 열로 작성한다. 해당 ID의 비교 성공 작업 전체에 대해 각각 독립 검사 기록이 필요하다. 미검사 작업을 정상으로 간주하지 않는다.

```powershell
python -m mlng_ai.mct_comparison --state state report 비교ID inspections.csv --out reports/field-review.json
python -m mlng_ai.mct_comparison --state state disable 비교ID
```

보고서의 hold가 비어야 다음 검토가 가능하다. 시간 기준과 보정 전 후보 양쪽에 대해 검증·시험 각 정상 19건과 마모 10건 이상, 검출률 50% 이상 및 유지, 오경보율 5% 이하 및 비증가, AUC 0.75 이상 및 하락 폭 0.02 이내, 검증 손실 비증가와 시험 손실 감소를 요구한다. 기존 방식이 잡은 마모를 놓친 경우와 비교 ID에 기록된 거부 건도 따로 검사한다. 손실은 미검출당 2만 원과 점검당 4천 원을 가정한다. 현장 실비는 별도로 확인한다. 보고서는 운영 모델을 자동 교체하지 않는다.
