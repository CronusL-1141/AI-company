import { useCallback, useState, type PointerEvent } from 'react';

// The card's widest (desk.css .d-tip) and the room kept from the window's edge.
const TIP_WIDTH = 420;
const EDGE = 8;

interface Tip {
  text: string;
  left: number;
  top: number;
}

/** A name cut short shows in full in the desk's own little card while the pointer rests on it. */
export function useCutTip() {
  const [tip, setTip] = useState<Tip | null>(null);
  const onPointerOver = useCallback((event: PointerEvent<HTMLElement>) => {
    const target = (event.target as HTMLElement).closest<HTMLElement>('[data-tip]');
    if (!target || event.pointerType === 'touch') return setTip(null);
    const cut = target.scrollHeight > target.clientHeight + 1 || target.scrollWidth > target.clientWidth + 1;
    if (!cut) return setTip(null);
    const box = target.getBoundingClientRect();
    setTip({ text: target.textContent ?? '', left: Math.min(box.left, window.innerWidth - TIP_WIDTH - 2 * EDGE), top: box.bottom + 6 });
  }, []);
  const onPointerLeave = useCallback(() => setTip(null), []);
  const card = tip && (
    <div className="d-tip" role="tooltip" style={{ left: Math.max(EDGE, tip.left), top: tip.top }}>{tip.text}</div>
  );
  return { handlers: { onPointerOver, onPointerLeave }, card };
}
