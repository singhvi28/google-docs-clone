import * as Y from 'yjs';
import { decodeYjsUpdate } from './yjsSync';

export function createViewerReplay(
  ydoc: Y.Doc,
  maxDurationMs = 2500,
  maxStepMs = 180,
) {
  let pending: string[] = [];
  let timer: number | null = null;

  const clearTimer = () => {
    if (timer !== null) {
      window.clearTimeout(timer);
      timer = null;
    }
  };

  const applyOne = (b64: string) => {
    Y.applyUpdate(ydoc, decodeYjsUpdate(b64), 'remote');
  };

  const flushNow = () => {
    clearTimer();
    const rest = pending;
    pending = [];
    for (const u of rest) applyOne(u);
  };

  const enqueueBatch = (updates: string[]) => {
    if (updates.length === 0) return;
    flushNow();
    if (updates.length === 1) {
      applyOne(updates[0]);
      return;
    }

    const stepMs = Math.max(
      16,
      Math.min(maxStepMs, Math.floor(maxDurationMs / updates.length)),
    );
    pending = updates.slice(1);
    applyOne(updates[0]);

    const tick = () => {
      const next = pending.shift();
      if (!next) {
        timer = null;
        return;
      }
      applyOne(next);
      if (pending.length > 0) {
        timer = window.setTimeout(tick, stepMs);
      } else {
        timer = null;
      }
    };
    timer = window.setTimeout(tick, stepMs);
  };

  return {
    enqueueBatch,
    flushNow,
    destroy: () => {
      clearTimer();
      pending = [];
    },
  };
}
