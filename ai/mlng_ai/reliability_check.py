"""Reproducible failure-regression evidence. Never trains production models."""
import argparse
import hashlib
import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

SUITES = {
    'normal_contract': 'Missing inputs, replaced references, unseen contexts',
    'normal_trim': 'Optional contaminated-reference trimming',
    'mct': 'MCT groups and input processing',
    'scenario_integrity': 'Holdout integrity and batch/serving equivalence',
    'milg_engine': 'Scenario integration and shared model comparison',
    'company_adapt': 'Tenant adaptation and batch-independent live scoring',
    'evaluate_processes': 'Metric inputs and undefined outcomes',
    'strict_evaluation': 'Frozen transforms, validation-only selection',
    'learning': 'Tenant isolation, approval gates and rollback',
    'knowledge': 'Evidence-checked human process knowledge',
    'alarm_budget': 'False-alarm guarantee, drift monitor and approval-only recalibration',
}


def summarize(path):
    root = ET.parse(path).getroot()
    cases = list(root.iter('testcase'))
    counts = {k: 0 for k in ('passed', 'failed', 'error', 'skipped')}
    for c in cases:
        status = 'failed' if c.find('failure') is not None else 'error' if c.find('error') is not None else 'skipped' if c.find('skipped') is not None else 'passed'
        counts[status] += 1
    return counts, cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', default='reports/reliability')
    args = parser.parse_args()
    ai = Path(__file__).resolve().parents[1]
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    xml = out / 'tests.xml'
    command = [sys.executable, '-m', 'pytest', *[f'tests/test_{name}.py' for name in SUITES], '-q', '--tb=short', f'--junitxml={xml}']
    if xml.exists():
        xml.unlink()  # This run must not reuse a stale success report.
    completed = subprocess.run(command, cwd=ai, capture_output=True, text=True, encoding='utf-8', errors='replace')
    (out / 'test-log.txt').write_text(completed.stdout + completed.stderr, encoding='utf-8')
    counts, cases = summarize(xml) if xml.exists() else ({'passed': 0, 'failed': 0, 'error': 1, 'skipped': 0}, [])
    hashes = {str(p.relative_to(ai)): hashlib.sha256(p.read_bytes()).hexdigest()
              for folder in ('mlng_ai', 'milg_engine', 'tests') for p in sorted((ai / folder).rglob('*.py'))}
    report = {'generated_utc': datetime.now(timezone.utc).isoformat(), 'scope': 'software_failure_regression_only',
              'production_models_modified': False, 'field_accuracy_proven': False,
              'passed': completed.returncode == 0 and len(cases) > 0 and not counts['skipped'],
              'counts': counts, 'command': command, 'source_sha256': hashes}
    (out / 'evidence.json').write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
    lines = ['# MILG failure-regression evidence', '', f"Result: {'PASS' if report['passed'] else 'REVIEW REQUIRED'}", '',
             str(counts), '', 'This verifies software behavior, not manufacturing defect accuracy or competitor superiority.', '',
             '| Capability | Passed / total |', '|---|---|']
    for suite, title in SUITES.items():
        selected = [c for c in cases if c.get('classname', '').split('.')[-1] == 'test_' + suite]
        passed = sum(not any(c.find(tag) is not None for tag in ('failure', 'error', 'skipped')) for c in selected)
        lines.append(f'| {title} | {passed} / {len(selected)} |')
    (out / 'report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print(json.dumps({'passed': report['passed'], 'counts': counts, 'output': str(out)}, ensure_ascii=False))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
