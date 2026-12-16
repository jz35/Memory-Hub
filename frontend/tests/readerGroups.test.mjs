import {test} from 'node:test';
import assert from 'node:assert/strict';
import {groupReaderMessages} from '../src/components/readerGroups.ts';

test('tool call IDs are scoped by session and device; raw view keeps arrival order',()=>{
  const messages=[
    {id:'a',role:'tool',session_id:'one',device_id:'win',evidence:{call_id:'call'}},
    {id:'b',role:'tool',session_id:'two',device_id:'win',evidence:{call_id:'call'}},
    {id:'c',role:'tool',session_id:'one',device_id:'mac',evidence:{call_id:'call'}},
    {id:'d',role:'tool',session_id:'one',device_id:'win',evidence:{call_id:'call'}},
  ];
  const [block] = groupReaderMessages(messages, false);
  assert.equal(block.toolCalls, 3);
  assert.deepEqual(block.messages.map(message => message.id), ['a', 'b', 'c', 'd']);
  assert.deepEqual(groupReaderMessages(messages, true).map(g => g.messages.map(m => m.id)),
    [['a'], ['b'], ['c'], ['d']]);
});

test('dialogue keeps consecutive tool records together and counts calls within each block', () => {
  const record = (id, role, callId) =>
    ({id, role, session_id: 'one', device_id: 'win', evidence: {call_id: callId}});
  const messages = [
    record('a', 'tool', 'call'), record('b', 'tool', 'call'), record('c', 'tool'),
    record('d', 'assistant'), record('e', 'tool', 'call'),
  ];
  const groups = groupReaderMessages(messages, false);
  assert.deepEqual(groups.map(group => group.messages.map(message => message.id)),
    [['a', 'b', 'c'], ['d'], ['e']]);
  assert.deepEqual(groups.map(group => group.toolCalls), [2, 0, 1]);
  assert.deepEqual(groupReaderMessages(messages, true).map(group => group.messages[0].id),
    ['a', 'b', 'c', 'd', 'e']);
});
