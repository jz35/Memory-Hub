import {test} from 'node:test';
import assert from 'node:assert/strict';
import {
  CAPABILITY_KEYS,
  CAPABILITY_LABELS,
  CAPABILITY_REASON_LABELS,
  capabilityReasonText,
} from '../src/features/projects/capabilities.ts';

test('all five capabilities have non-empty Chinese and English labels', () => {
  assert.deepEqual([...CAPABILITY_KEYS], ['capture', 'recall', 'handoff', 'execute', 'review']);
  for (const key of CAPABILITY_KEYS) {
    assert.ok(CAPABILITY_LABELS[key].zh.trim().length > 0);
    assert.ok(CAPABILITY_LABELS[key].en.trim().length > 0);
  }
});

test('all backend capability reason codes have Chinese and English labels', () => {
  const expected = [
    'unsupported',
    'project_paused',
    'source_not_configured',
    'source_paused',
    'handoff_writes_disabled',
    'collaboration_disabled',
    'runner_not_authorized',
    'reviewer_not_configured',
    'experimental',
    'unavailable',
    'unauthorized',
    'revoked',
  ];
  for (const code of expected) {
    assert.ok(CAPABILITY_REASON_LABELS[code], `missing reason label: ${code}`);
    assert.ok(capabilityReasonText(code, 'zh').length > 0);
    assert.ok(capabilityReasonText(code, 'en').length > 0);
  }
  assert.equal(capabilityReasonText('', 'zh'), '可用');
  assert.equal(capabilityReasonText('', 'en'), 'Enabled');
});
