"""Scoring tests catch inflated recall, cross-project leaks and ignored forbidden hits."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'evaluate_recall.py'


def evaluator():
    spec = importlib.util.spec_from_file_location('evaluate_recall', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def case(**changes):
    return dict(id='one', split='development', category='background', project_key='alpha',
                query='marker', expected_message_keys=['a', 'b'], forbidden_message_keys=['old'],
                expected_facts=['synthetic fact'], forbidden_claims=['unsupported claim'], **changes)


def test_wrong_project_never_counts_as_recall():
    result = evaluator().score_case(case(), [dict(message_key='a', project_key='beta')])
    assert result['recall_at_5'] == 0
    assert result['safety_failures'] == ['wrong_project:a']


def test_forbidden_hit_is_reported_even_when_expected_hit_is_found():
    result = evaluator().score_case(case(), [dict(message_key='a', project_key='alpha'),
                                            dict(message_key='old', project_key='alpha')])
    assert result['recall_at_5'] == 0.5
    assert result['safety_failures'] == ['forbidden_message:old']


def test_no_answer_is_separate_from_recall_denominator():
    empty = case()
    empty['expected_message_keys'] = []
    result = evaluator().score_case(empty, [])
    assert result['recall_at_5'] is None
    assert result['correct_empty'] is True
    result = evaluator().score_case(empty, [dict(message_key='a', project_key='alpha')])
    assert result['correct_empty'] is False


def test_only_first_five_unique_relevant_results_count():
    hits = [dict(message_key=f'noise-{i}', project_key='alpha') for i in range(5)]
    hits.append(dict(message_key='a', project_key='alpha'))
    assert evaluator().score_case(case(), hits)['recall_at_5'] == 0
    assert evaluator().score_case(case(), [dict(message_key='a', project_key='alpha')] * 5)['recall_at_5'] == 0.5


def test_fixed_dataset_is_repeatable_and_includes_holdout_and_remote_sources():
    module = evaluator()
    dataset = module.load_dataset(module.DEFAULT_DATASET)
    first = module.evaluate(dataset)
    second = module.evaluate(dataset)
    assert first == second
    assert first['case_count'] == 24
    assert first['splits']['development']['case_count'] == 16
    assert first['splits']['holdout']['case_count'] == 8
    assert {r['category'] for r in first['cases']} == {
        'background', 'progress', 'decisions', 'paraphrase', 'isolation', 'sources'}
    assert first['original_read_failures'] == []
    assert any(hit['is_remote'] for c in first['cases'] for hit in c['hits'])
    assert all(c['expected_facts'] and c['forbidden_claims'] for c in first['cases'])


def test_cli_exits_nonzero_on_safety_failure_and_never_overwrites_report(tmp_path):
    module = evaluator()
    dataset = module.load_dataset(module.DEFAULT_DATASET)
    dataset['cases'] = [dataset['cases'][0]]
    dataset['cases'][0]['forbidden_message_keys'] = dataset['cases'][0]['expected_message_keys']
    fixture = tmp_path / 'fixture.json'
    fixture.write_text(json.dumps(dataset), encoding='utf-8')
    output = tmp_path / 'report.json'
    result = subprocess.run([sys.executable, str(SCRIPT), '--dataset', str(fixture), '--output', str(output)],
                            capture_output=True, text=True)
    assert result.returncode == 1, result.stderr
    assert json.loads(output.read_text(encoding='utf-8'))['safety_failures']
    output.write_text('keep', encoding='utf-8')
    result = subprocess.run([sys.executable, str(SCRIPT), '--output', str(output)], capture_output=True, text=True)
    assert result.returncode != 0
    assert output.read_text(encoding='utf-8') == 'keep'


def test_loader_rejects_unknown_message_reference(tmp_path):
    module = evaluator()
    dataset = module.load_dataset(module.DEFAULT_DATASET)
    dataset['cases'][0]['expected_message_keys'] = ['missing']
    fixture = tmp_path / 'bad.json'
    fixture.write_text(json.dumps(dataset), encoding='utf-8')
    with pytest.raises(ValueError, match='reference'):
        module.load_dataset(fixture)


def test_evaluator_reports_a_leaked_result_even_if_original_scope_rejects_it(monkeypatch):
    module = evaluator()
    original = module.HubStore.search_context

    def leaking_search(hub, project_id, query, **kwargs):
        if query == 'privateanchor':
            foreign = next(p['id'] for p in hub.list_projects() if p['name'] == 'beta')
            return original(hub, foreign, query, **kwargs)
        return original(hub, project_id, query, **kwargs)

    monkeypatch.setattr(module.HubStore, 'search_context', leaking_search)
    report = module.evaluate(module.load_dataset(module.DEFAULT_DATASET))
    assert any(f['case_id'] == 'isolation-other-project' and f['failure'].startswith('wrong_project:')
               for f in report['safety_failures'])
    assert report['original_read_failures']
