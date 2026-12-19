import { useCallback, useRef, useState } from 'react';

/**
 * 轻量级 toast hook：用于把后端响应里写给人看的诚实提示（如 message）透出到 UI，而不是让用户
 * 误以为"点了按钮=AI 已经在做了"。写给 agent 的 _hint（带工具名）不上页面。
 *
 * 每个页面各自持有一份状态，不引入全局 Context——这些提示都是页面内一次性动作的反馈，无需跨页面共享。
 */
export function useToast() {
  const [message, setMessage] = useState<string | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const showToast = useCallback((msg: string, durationMs = 4000) => {
    if (timerRef.current) clearTimeout(timerRef.current);
    setMessage(msg);
    timerRef.current = setTimeout(() => setMessage(null), durationMs);
  }, []);

  // Always present and named live: a modal dialog (Base UI) leaves the live regions it finds when it
  // opens out of what it makes inert, so a result told while a dialog is open is still read out.
  const toastNode = (
    <div role="status" aria-live="polite"
      className={message ? 'd-toast rounded-lg border bg-background px-4 py-3 text-sm shadow-lg ring-1 ring-foreground/10 animate-in fade-in slide-in-from-top-2' : 'd-toast'}>
      {message}
    </div>
  );

  return { showToast, toastNode };
}
