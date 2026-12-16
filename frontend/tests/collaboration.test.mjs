import test from 'node:test';
import assert from 'node:assert/strict';
import {columnFor, filterTasks, taskKey, mergeEvents, timelineEvent, toTask} from '../src/features/collaboration/boardModel.ts';

const task = {projectId:'a', project:'本地索引', id:'71', goal:'修复检索', lead:'Codex',
  worker:'Claude Code', state:'active', execution:'running', action:'处理数据', recent:true};

test('terminal and blocked states take precedence over execution', () => {
  assert.equal(columnFor({...task, state:'cancelled', wait:'approval'}), 'cancelled');
  assert.equal(columnFor({...task, state:'failed'}), 'failed');
  assert.equal(columnFor({...task, wait:'patch_confirmation'}), 'attention');
  assert.equal(columnFor({...task, execution:'rework'}), 'running');
  assert.equal(columnFor({...task, execution:'finished', review:'approved'}), 'integration');
  assert.equal(columnFor({...task, execution:'finished', review:'pending'}), 'review');
});

test('history and project filters keep identical task IDs in separate projects', () => {
  const old = {...task, projectId:'b', state:'completed', recent:false};
  const failed = {...task, id:'99', state:'failed'};
  const tasks = [task, old, failed];
  assert.notEqual(taskKey(task), taskKey(old));
  assert.deepEqual(filterTasks(tasks, '', 'board', ''), [task]);
  assert.deepEqual(filterTasks(tasks, 'b', 'history', ' CODEX '), [old]);
  assert.deepEqual(filterTasks(tasks, '', 'failed', '检索'), [failed]);
  assert.deepEqual(filterTasks(tasks, 'a', 'history', '#71'), []);
});

test('event cursors tolerate overlap but never mix tasks or skip sequences', () => {
  const first = {task_id:'a', seq:1};
  const second = {...first, seq:2};
  const existing = [first];
  assert.deepEqual(mergeEvents(existing,[first,second,second],'a'), [first,second]);
  assert.deepEqual(existing,[first]);
  assert.throws(() => mergeEvents(existing,[{...first,seq:3}],'a'), /不连续/);
  assert.throws(() => mergeEvents(existing,[{...first,task_id:'b'}],'a'), /不匹配/);
  assert.throws(() => mergeEvents(existing,[],'b'), /不匹配/);
});

test('timeline preserves provenance and incomplete evidence flags', () => {
  const event = {seq:4, revision:2, kind:'diff', gap:1, source:'runner', source_seq:7,
    source_key:'run-1', evidence_id:'ev', payload:{late:true,truncated:true,redacted:true}};
  const item = timelineEvent(event,'Codex');
  assert.match(item.title,/缺口.*延迟.*截断.*脱敏/);
  assert.equal(item.evidence.kind,'diff');
  assert.match(item.evidence.source,/需求 v2.*来源序号 7.*run-1/);
  assert.equal(timelineEvent({...event,kind:'revised'},'Codex').evidence.revision,2);
  assert.match(timelineEvent({...event,kind:'constructor'},'Codex').title,/^constructor/);
});

test('validated integration and read-only review still await confirmation', () => {
  const row = {state:'active', lead:'codex', runner:'claude', review_state:'approved',
    execution_seconds:65, rework_count:1, rework_limit:3};
  const applied = toTask({...row, integration_state:'applied_validated'},'p','Project');
  assert.equal(columnFor(applied),'integration');
  assert.equal(applied.action,'已整合，待主端确认');
  assert.equal(applied.limit,3);
  assert.equal(toTask({...row,readonly:1},'p','Project').action,'只读结果待确认');
});
