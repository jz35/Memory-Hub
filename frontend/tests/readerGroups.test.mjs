import {test} from 'node:test';
import assert from 'node:assert/strict';
import {dialogue} from '../src/components/readerGroups.ts';

test('only user and assistant messages are rendered in arrival order', () => {
  const messages = ['system','user','tool','assistant','tool'].map((role,id) => ({id,role}));
  assert.deepEqual(dialogue(messages), [messages[1],messages[3]]);
});

test('reassemble Markdown across pages within the same device and session without mutating the page', () => {
  const start = {id:'a', role:'assistant', session_id:'one', device_id:'win', text:'**a'};
  const end = {...start, text_offset:3, text:'b**'};
  assert.deepEqual(dialogue([start,end]), [{...start, text:'**ab**'}]);
  assert.equal(start.text, '**a');
  assert.equal(dialogue([start,{...end,device_id:'mac'}]).length, 2);
  assert.equal(dialogue([start,{...end,session_id:'two'}]).length, 2);
});
