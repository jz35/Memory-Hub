type EvidenceMessage = {
  id: string;
  role: string;
  session_id: string;
  device_id: string;
  evidence: Record<string, unknown>;
};

export function groupReaderMessages<T extends EvidenceMessage>(messages: T[], raw: boolean) {
  const blocks: {messages: T[]; toolCalls: Set<string>}[] = [];
  for (const message of messages) {
    const isTool = message.role === 'tool';
    let block = blocks.at(-1);
    if (!block || raw || !isTool || block.toolCalls.size === 0) {
      block = {messages: [], toolCalls: new Set()};
      blocks.push(block);
    }
    block.messages.push(message);
    if (isTool) {
      const callId = message.evidence.call_id;
      const key = typeof callId === 'string' && callId
        ? ['call', callId] : ['message', message.id];
      block.toolCalls.add(JSON.stringify([message.session_id, message.device_id, ...key]));
    }
  }
  return blocks.map(block => ({messages: block.messages, toolCalls: block.toolCalls.size}));
}
