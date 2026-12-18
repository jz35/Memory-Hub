import type {Message} from '../api/types';

export function dialogue(messages: Message[]) {
  const result: Message[] = [];
  for (const msg of messages) {
    if (msg.role !== 'user' && msg.role !== 'assistant') continue;
    const last = result.at(-1);
    if (last?.id === msg.id && last.session_id === msg.session_id && last.device_id === msg.device_id && msg.text_offset) last.text += msg.text;
    else result.push({...msg});
  }
  return result;
}
