"""python -m mlng_ai <명령>   (ai/ 폴더에서)

  fetch            공개 데이터(UCI) 받기 → ai/data/public
  train            전체 학습 · 검증 → ai/state/model.json · web/data/ai_model.json · ai/reports/report.md
  train --fast     검증 일부(처음 보는 공정 · 가상 주입) 생략 — 빠른 확인용
  map 파일.csv     처음 보는 CSV 의 칼럼을 해석해 표로 보여 준다 (--llm: 애매한 칼럼만 Claude 에 물어봄)
  compare4         4방식 비교 실험(규칙 · 자체 학습 · 공통 그대로 · 공통+추가 학습) → reports/compare4.md
  mct 요약폴더 [--site 현장요약폴더] [--vb 120]   (--vb: Stiehl 데이터 교체 임박 기준 µm)
                   MCT 기본 모델 — HMoTP · NASA 로 학습 · 공구 단위 평가 · 정상 기준 모드 검증
                   → reports/mct.md · state/base/mct.json (현장 결과는 현장 폴더에만 저장)
  stiehl h5폴더 요약폴더 [--workers 4]
                   Mendeley 밀링 마모 데이터(설비 3대 · 공구 9개, h5) → 요약폴더/stiehl_runs.csv (이어서 실행 가능)
  pressfit Delta.csv 스냅핏.zip 요약폴더        압입 곡선 요약 → 요약폴더/pf_delta.csv · pf_snap.csv
  joining 압입폴더 요약폴더                     스크류 체결 · 링 삽입 · 버링 성형 · 압착 zip 그대로 요약 → join_*.csv (이어서 실행 가능)
  mct-pressfit MCT요약폴더 압입요약폴더 [압입요약폴더2 …] [--screw-label nok]
                   MCT + 압입 계열 — 따로 · 같은 공정 합침 · 두 공정 합침 비교 → reports/mct_pressfit.md
  scenario    시나리오.yaml … [--check] [--out 폴더]  — 시나리오 엔진(milg_engine) 실행. 후보에 milg 를 적으면 MILG 판정 엔진이 같이 비교된다
  packs-summarize 학습팩폴더 요약폴더 [사출|프레스|용접]  — 사출 · 프레스 · 용접 원본 zip → 요약 CSV (이어서 실행 가능)
  packs       요약폴더 [키 …]                   — 사출 · 프레스 · 용접 기본 모델 검증 → reports/packs.md · state/base/<키>_engine.json · MES 화면
  benchmark   MCT요약폴더                       — MCT 기준선 비교(규칙 · 엔진 · 일반 ML) + 현장 지표(선행 · 놓침 · 오경보)
  standards [공정]                              — 공정 기준서 7종(MCT · 사출 · 용접 · 체결 · 압입 · 프레스 · 열처리) 요약
  ledger 공정 파일.csv [--ref-until 시각] [--life N] [--anchor set|mean|번호] [--weekly-hours H] [--out r.json]
                   소모품 손상 원장 — 마모율 환산 · 사용강도 · 단계 · 발주 권고 · 같은 조건 추세 · 경보 (UTF-8 · CP949 자동)
  diagnose 파일.csv|xlsx [--unit-cost 15000] [--out 리포트.html]   (UTF-8 · CP949 자동)
                   고객 데이터 진단 — 칼럼 해석 · 데이터 품질 · 불량 원인 후보 · 손실 금액 리포트 (HTML)
"""
import sys
import warnings

warnings.filterwarnings('ignore')


def main(argv):
    cmd = argv[1] if len(argv) > 1 else 'help'
    if cmd == 'fetch':
        from .datasets import fetch_public
        print('받음:', fetch_public() or '이미 있음')
    elif cmd == 'train':
        from .export import REPORT, run
        a = run(fast='--fast' in argv)
        print(f"완료 — 누적 갱신 {a['model_version']}회 · 칼럼 해석(처음 보는 이름) {a['schema_eval']['holdout']:.1%} · 보고서 {REPORT}")
        for k, r in a['prequential'].items():
            print(f"  {k:6s} 이탈도 개선 {r['gated_skill']:+.1%}  게이트 {r['gate']:.2f}  " + (f"AUC {r['auc']:.2f}" if r.get('auc') is not None else f"순위상관 {r.get('spearman') or 0:.2f}"))
    elif cmd == 'map' and len(argv) > 2:
        import pandas as pd
        from .schema import sense_table
        df = pd.read_csv(argv[2])
        for c, s in sense_table(df, llm='--llm' in argv).items():
            print(f"{c[:28]:28s} {s.role:14s} {s.quantity:12s} {s.confidence:.2f}  {'; '.join(s.why)[:70]}")
    elif cmd == 'compare4':
        import json
        from pathlib import Path
        from .engine import build
        from .evaluate import compare4, compare4_md
        E = build()
        res = [compare4(E, k) for k in E]
        out = Path(__file__).resolve().parent.parent / 'reports'
        out.mkdir(exist_ok=True)
        (out / 'compare4.md').write_text(compare4_md(res), encoding='utf-8')
        (out / 'compare4.json').write_text(json.dumps(res, ensure_ascii=False, default=float, indent=1), encoding='utf-8')
        print(compare4_md(res))
    elif cmd == 'stiehl' and len(argv) > 3:
        from .stiehl import main as st_main
        st_main(argv[2:])
    elif cmd == 'pressfit' and len(argv) > 4:
        from .pressfit import summarize as pf_sum
        print(pf_sum(argv[2], argv[3], argv[4]))
    elif cmd == 'joining' and len(argv) > 3:
        from .joining import summarize as j_sum
        for p in j_sum(argv[2], argv[3]):
            print('→', p)
    elif cmd == 'mct-pressfit' and len(argv) > 3:
        from pathlib import Path
        from .pressfit import run as pf_run
        root = Path(__file__).resolve().parent.parent
        lab = argv[argv.index('--screw-label') + 1] if '--screw-label' in argv else 'faulty'
        dirs = [a for i, a in enumerate(argv[3:], 3) if not a.startswith('--') and argv[i - 1] != '--screw-label']
        pf_run(argv[2], dirs, root / 'reports', screw_label=lab)
        print((root / 'reports' / 'mct_pressfit.md').read_text(encoding='utf-8'))
    elif cmd == 'mct' and len(argv) > 2:
        from pathlib import Path
        from .mct import run
        root = Path(__file__).resolve().parent.parent
        site = argv[argv.index('--site') + 1] if '--site' in argv else None
        kw = {'stiehl_um': float(argv[argv.index('--vb') + 1])} if '--vb' in argv else {}
        r = run(argv[2], root / 'reports', root / 'state' / 'base', site, **kw)
        print((root / 'reports' / 'mct.md').read_text(encoding='utf-8'))
        if r.get('site'):
            print(f"현장 결과 → {site}/report_site.md (저장소에 넣지 않음)")
    elif cmd == 'scenario' and len(argv) > 2:
        import runpy
        from pathlib import Path
        eng = Path(__file__).resolve().parent.parent / 'milg_engine' / 'engine.py'
        sys.argv = [str(eng)] + argv[2:]
        runpy.run_path(str(eng), run_name='__main__')
    elif cmd == 'packs-summarize' and len(argv) > 3:
        from .packs import summarize as pk_sum
        for p in pk_sum(argv[2], argv[3], argv[4] if len(argv) > 4 else None):
            print('→', p)
    elif cmd == 'packs' and len(argv) > 2:
        from pathlib import Path
        from .packs import run as pk_run
        pk_run(argv[2], only=argv[3:] or None)
        print((Path(__file__).resolve().parent.parent / 'reports' / 'packs.md').read_text(encoding='utf-8'))
    elif cmd == 'benchmark' and len(argv) > 2:
        from pathlib import Path
        from .benchmark import run as bm_run
        root = Path(__file__).resolve().parent.parent
        bm_run(argv[2], root / 'reports', root / 'state' / 'base')
        print((root / 'reports' / 'benchmark.md').read_text(encoding='utf-8'))
    elif cmd == 'standards':
        from . import process_standards as ps
        for n in ([argv[2]] if len(argv) > 2 else ps.names()):
            s = ps.summary(ps.load(n))
            print(f"[{s['process']}] {s['question']}")
            print(f"  단위 {s['unit']} · 소모품 {s['consumable']} · 수명 {s['life']['default']}{'일' if s['life']['unit'] == 'days' else '회'}"
                  f" · 단계 {'/'.join(str(x['at']) for x in s['levels'])} · 발주 {s['order_at']}%")
            print('  인자 ' + ' · '.join(f"{f['label']} {f['weight']}" for f in s['factors']))
            for t in s['trends']:
                print(f'  추세 {t}')
    elif cmd == 'ledger' and len(argv) > 3:
        import json
        from pathlib import Path
        from .consumable_ledger import md, run
        from .diagnose import read_table
        opt = lambda k: argv[argv.index(k) + 1] if k in argv and argv.index(k) + 1 < len(argv) else None   # noqa: E731
        df = read_table(argv[3])
        num = lambda k: float(opt(k)) if opt(k) else None   # noqa: E731
        r = run(df, argv[2], ref_until=opt('--ref-until'), life=num('--life'), anchor=opt('--anchor'),
                weekly_hours=num('--weekly-hours'))
        print(md(r))
        if opt('--out'):
            Path(opt('--out')).write_text(json.dumps(r, ensure_ascii=False, indent=1, default=str), encoding='utf-8')
    elif cmd == 'diagnose' and len(argv) > 2:
        from pathlib import Path
        import pandas as pd
        from .diagnose import diagnose, read_table, render_html
        from .model import CumulativeModel
        opt = lambda k: argv[argv.index(k) + 1] if k in argv and argv.index(k) + 1 < len(argv) else None   # noqa: E731
        src = Path(argv[2])
        df = pd.read_csv(src, encoding=opt('--encoding')) if opt('--encoding') else read_table(str(src))
        seed = Path(__file__).resolve().parent.parent / 'state' / 'model.json'
        M = CumulativeModel.load(seed) if seed.exists() else None
        uc = opt('--unit-cost')
        r = diagnose(df, unit_cost=float(uc) if uc else None, model=M, name=src.name)
        out = Path(opt('--out') or src.with_suffix('.진단.html'))
        out.write_text(render_html(r), encoding='utf-8')
        print(f"결과 칼럼 {r['outcome'] or '없음'} · 준비도 {r['readiness']['score']}/100 · 원인 후보 {len(r['factors'])}개 → {out}")
        for f in r['factors'][:5]:
            print(f"  {f['label'][:28]:28s} {f['worst'][:24]:24s} 불량률 {f['worst_rate']:.1%} (나머지 {f['rest_rate']:.1%}, {f['lift']:.1f}배)")
    else:
        print(__doc__)


if __name__ == '__main__':
    main(sys.argv)
