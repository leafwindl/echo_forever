import { ChatMessage } from './ApiModels';

export function revealDelay(message: ChatMessage, now: number): number {
  const age = Math.abs(now - Date.parse(message.createdAt));
  if (message.role !== 'assistant' || !message.replyGroupId ||
    !(Number(message.sequenceInGroup) > 0) || !(age <= 10000)) return 0;
  if (message.messageType === 'sticker' || message.stickerUrl) return 400;
  if (message.messageType !== 'text' && message.messageType !== '') return 0;
  const length = Array.from(message.content.replace(/\s/g, '')).length;
  return Math.min(2500, 450 + 65 * length);
}

// The pending list also owns deduplication while a timer is running.
export class ChatRevealQueue {
  private pending: ChatMessage[] = [];
  private timer: number = -1;
  private group: string = '';
  private spent: number = 0;

  hasPending(): boolean {
    return this.pending.length > 0;
  }

  contains(id: number): boolean {
    return this.pending.some((item: ChatMessage) => item.id === id);
  }

  drain(): ChatMessage[] {
    if (this.timer !== -1) clearTimeout(this.timer);
    this.timer = -1;
    const items = this.pending;
    this.pending = [];
    this.group = '';
    this.spent = 0;
    return items;
  }

  enqueue(items: ChatMessage[], visible: ChatMessage[], show: (message: ChatMessage) => void): void {
    const sorted = items.slice().sort((a: ChatMessage, b: ChatMessage) => a.id - b.id);
    sorted.forEach((item: ChatMessage) => {
      if (item.id <= 0 || this.contains(item.id) ||
        visible.some((existing: ChatMessage) => existing.id === item.id)) return;
      this.pending.push(item);
    });
    if (this.timer === -1) this.advance(show);
  }

  private advance(show: (message: ChatMessage) => void): void {
    while (this.pending.length > 0) {
      const item = this.pending[0];
      const group = item.replyGroupId ?? '';
      if (group !== this.group) {
        this.group = group;
        this.spent = 0;
      }
      const delay = Math.min(8000 - this.spent, revealDelay(item, Date.now()));
      if (delay > 0) {
        this.spent += delay;
        this.timer = setTimeout(() => {
          this.timer = -1;
          this.pending.shift();
          show(item);
          this.advance(show);
        }, delay);
        return;
      }
      this.pending.shift();
      show(item);
    }
  }
}
