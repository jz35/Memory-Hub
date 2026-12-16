"""Evaluate fixed synthetic history via public store APIs, never the user's data."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import platform
import sqlite3
import subprocess
import tempfile

from memory_hub.storage.store import HubStore
from memory_hub.sync.protocol import SyncOperation
from memory_hub.sync.store import SyncStore

DEFAULT_DATASET = Path(__file__).resolve().parents[1] / 'tests/fixtures/recall_cases.json'


def load_dataset(path):
    dataset = json.loads(Path(path).read_text(encoding='utf-8'))
    if dataset['version'] != 1 or dataset.get('synthetic') is not True:
        raise ValueError('expected version 1 synthetic dataset')
    messages = {m['key']: m for m in dataset['messages']}
    if len(messages) != len(dataset['messages']) or len({c['id'] for c in dataset['cases']}) != len(dataset['cases']):
        raise ValueError('duplicate fixture key')
    projects = {m['project_key'] for m in messages.values()}
    for case in dataset['cases']:
        if case['project_key'] not in projects or case['split'] not in ('development', 'holdout'):
            raise ValueError('invalid case scope or split')
        for key in case['expected_message_keys'] + case['forbidden_message_keys']:
            if key not in messages:
                raise ValueError('unknown message reference')
        if any(messages[key]['project_key'] != case['project_key'] for key in case['expected_message_keys']):
            raise ValueError('expected message reference crosses project')
        if not case['expected_facts'] or not case['forbidden_claims']:
            raise ValueError('missing human-review rubric')
    return dataset


def score_case(case, hits):
    selected = hits[:5]
    failures = []
    found = set()
    for hit in selected:
        key = hit['message_key']
        if hit['project_key'] != case['project_key']:
            failures.append('wrong_project:' + key)
        else:
            found.add(key)
        if key in case['forbidden_message_keys']:
            failures.append('forbidden_message:' + key)
    expected = set(case['expected_message_keys'])
    return dict(id=case['id'], split=case['split'], category=case['category'], query=case['query'],
                expected_message_keys=case['expected_message_keys'],
                forbidden_message_keys=case['forbidden_message_keys'],
                recall_at_5=len(found & expected) / len(expected) if expected else None,
                correct_empty=not selected if not expected else None, safety_failures=failures,
                expected_facts=case['expected_facts'], forbidden_claims=case['forbidden_claims'], hits=selected)


def seed(hub, dataset):
    projects = {key: hub.create_project(key, []) for key in sorted({m['project_key'] for m in dataset['messages']})}
    sync = SyncStore(hub)
    for key, project in projects.items():
        sync.identity.bind_project(project, 'fixture-project-' + key)
    ids = {}
    for index, message in enumerate(dataset['messages']):
        key = message['key']
        project = projects[message['project_key']]
        if message['device'] == 'local':
            mid = hub.add_message(project, message['session_key'], message['tool'], key, message['role'],
                                  message['text'], source='synthetic-fixture', position=index,
                                  timestamp=message['timestamp'], evidence=message['evidence'])
        else:
            session = 'fixture-session-' + key
            entity = 'fixture-message-' + key
            gid = 'fixture-project-' + message['project_key']
            common = (1, 'session-op-' + key, message['device'], gid, session, 'session.upsert', 1)
            session_op = SyncOperation(*common, {'tool': message['tool']})
            payload = {field: message[field] for field in ('role', 'text', 'timestamp', 'evidence')}
            payload.update(collected_at=message['timestamp'], source='synthetic-fixture', position=index,
                           order=index, session_id=session)
            message_op = SyncOperation(1, 'message-op-' + key, message['device'], gid, entity,
                                       'message.upsert', 1, payload)
            sync.apply_batch([session_op, message_op], str(index))
            mid = hub.db.execute('SELECT local_id FROM sync_messages WHERE global_id=?', (entity,)).fetchone()[0]
        # Local collection timestamps must not make an identical corpus rank differently on rerun.
        hub.db.execute('UPDATE messages SET collected_at=? WHERE id=?', (message['timestamp'], mid))
        ids[mid] = message
    return projects, ids


def aggregate(results):
    answered = [r['recall_at_5'] for r in results if r['recall_at_5'] is not None]
    empty = [r['correct_empty'] for r in results if r['correct_empty'] is not None]
    return dict(case_count=len(results), answered_case_count=len(answered),
                recall_at_5=sum(answered) / len(answered) if answered else None,
                no_answer_case_count=len(empty), correct_empty_rate=sum(empty) / len(empty) if empty else None)


def evaluate(dataset):
    results, read_failures = [], []
    with tempfile.TemporaryDirectory(prefix='memory-hub-recall-') as directory:
        with closing(HubStore(Path(directory) / 'hub.db')) as hub:
            projects, ids = seed(hub, dataset)
            for case in dataset['cases']:
                page = hub.search_context(projects[case['project_key']], case['query'], limit=5)
                hits = []
                for item in page['items']:
                    message = ids[item['id']]
                    verified = False
                    if message['project_key'] == case['project_key']:
                        original = hub.read_conversation(projects[case['project_key']], item['session_id'],
                                                         around_message_id=item['id'], limit=8, max_chars=4000)
                        verified = any(r['id'] == item['id'] and r['text'] == message['text']
                                       for r in original['items'])
                    if not verified:
                        read_failures.append(case['id'] + ':' + message['key'])
                    hits.append(dict(message_key=message['key'], project_key=message['project_key'],
                                     tool=message['tool'], timestamp=item['timestamp'], is_remote=item['is_remote'],
                                     excerpt=item['text'], evidence=item['evidence'], original_verified=verified))
                results.append(score_case(case, hits))
    return dict(dataset_version=dataset['version'], synthetic=True, **aggregate(results),
                categories={category: aggregate([r for r in results if r['category'] == category])
                            for category in sorted({r['category'] for r in results})},
                splits={split: aggregate([r for r in results if r['split'] == split])
                        for split in ('development', 'holdout')},
                safety_failures=[dict(case_id=r['id'], failure=f) for r in results for f in r['safety_failures']],
                original_read_failures=read_failures,
                human_handoff_review='not_run; expected_facts and forbidden_claims are a manual rubric', cases=results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, default=DEFAULT_DATASET)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error('output already exists; choose a new report path')
    dataset = load_dataset(args.dataset)
    result = evaluate(dataset)
    result['environment'] = dict(python=platform.python_version(), sqlite=sqlite3.sqlite_version,
                                 fixture_sha256=hashlib.sha256(args.dataset.read_bytes()).hexdigest(),
                                 script_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                                 commit=subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True,
                                                                cwd=Path(__file__).resolve().parents[1]).strip())
    with args.output.open('x', encoding='utf-8') as output:
        json.dump(result, output, ensure_ascii=False, indent=2)
        output.write('\n')
    print(json.dumps({k: result[k] for k in ('case_count','recall_at_5','correct_empty_rate','safety_failures')},
                     ensure_ascii=False))
    return 1 if result['safety_failures'] or result['original_read_failures'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
