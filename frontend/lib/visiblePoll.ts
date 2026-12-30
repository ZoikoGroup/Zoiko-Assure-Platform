/** Background polling that runs only while the page is visible (T4.2).
 *
 *  The shell header read the record watermark every 10 s in every open tab, hidden ones included, and also for
 *  organisation users, whose header does not show it: 6 requests a minute per idle tab (T4 assessment).
 *  `watermarkPolled` decides whether the header reads it at all; `pollWhileVisible` reads at once and then once per
 *  interval while the page is visible, stops while it is hidden, and resumes when it is shown again: at once if a full
 *  interval has passed since the last read, otherwise when it has. Hiding and showing a tab never reads more often than
 *  once per interval. The page and its timers are passed in, so this runs under Node's test runner
 *  (lib/visiblePoll.test.mjs). */

/** How often the shell header reads the record watermark while it is shown (unchanged from before T4.2). */
export const WATERMARK_POLL_MS = 10_000;

/** Whether the shell header reads the record watermark: only a header that shows it (the staff header; the organisation
 *  header does not), and only for someone the server will serve it to, since every refused read is an audit record. */
export function watermarkPolled({ shown, readable }: { shown: boolean; readable: boolean }): boolean {
  return shown && readable;
}

/** What `pollWhileVisible` needs from the page: its visibility, a clock and one-shot timers. */
export type PollEnv = {
  isVisible: () => boolean;
  /** Calls `listener` on every visibility change; returns the function that removes it. */
  onVisibilityChange: (listener: () => void) => () => void;
  now: () => number;
  setTimer: (fn: () => void, ms: number) => unknown;
  clearTimer: (timer: unknown) => void;
};

/** The browser page: document visibility and window timers. */
export function browserPollEnv(): PollEnv {
  return {
    isVisible: () => document.visibilityState === "visible",
    onVisibilityChange: (listener) => {
      document.addEventListener("visibilitychange", listener);
      return () => document.removeEventListener("visibilitychange", listener);
    },
    now: () => Date.now(),
    setTimer: (fn, ms) => window.setTimeout(fn, ms),
    clearTimer: (timer) => window.clearTimeout(timer as number),
  };
}

/** Runs `read` now and every `intervalMs` while the page is visible, pauses while it is hidden, and resumes when it is
 *  shown (no sooner than `intervalMs` after the previous read). Returns the function that stops it for good. `read`
 *  handles its own failures (the shell's shows no watermark); one that throws anyway counts as a failed read, so it
 *  neither ends the polling nor reaches the caller. */
export function pollWhileVisible(read: () => void, intervalMs: number, env: PollEnv = browserPollEnv()): () => void {
  let timer: unknown = null;
  let last = Number.NEGATIVE_INFINITY;
  let stopped = false;
  const schedule = (ms: number) => {
    if (!stopped && timer === null && env.isVisible()) timer = env.setTimer(tick, ms);
  };
  function tick() {
    timer = null;
    last = env.now();
    try {
      read();
    } catch {
      // A failed read: the next one is still made.
    }
    schedule(intervalMs);
  }
  const resume = () => {
    if (stopped || timer !== null || !env.isVisible()) return;
    const wait = intervalMs - (env.now() - last);
    if (wait <= 0) tick();
    else schedule(wait);
  };
  const pause = () => {
    if (timer === null) return;
    env.clearTimer(timer);
    timer = null;
  };
  const unsubscribe = env.onVisibilityChange(() => (env.isVisible() ? resume() : pause()));
  resume();
  return () => {
    stopped = true;
    pause();
    unsubscribe();
  };
}
