/**
 * Geometry of the execution lanes: buckets, marks and the time axis as percentages
 * of the window, plus the tree order of lanes. Pure functions, unit tested in
 * tests/lane-geometry.test.mjs.
 */

import { epochMsToIso, serverTimeMs } from './datetime';

export interface WindowLike {
  start: string;
  end: string;
  bucket_seconds: number;
  bucket_count: number;
}

export interface BucketBox {
  left: number;
  width: number;
}

/** Where bucket `index` of `count` sits, in percent of the width. */
export function bucketBox(index: number, count: number): BucketBox {
  const width = 100 / Math.max(1, count);
  return { left: Math.min(100, Math.max(0, index) * width), width };
}

/** An instant's position in the window, in percent; null when it falls outside. */
export function timePercent(at: string | null | undefined, window: WindowLike): number | null {
  const start = serverTimeMs(window.start);
  const end = serverTimeMs(window.end);
  const value = serverTimeMs(at);
  if (!Number.isFinite(start) || !Number.isFinite(end) || !Number.isFinite(value) || end <= start) return null;
  if (value < start || value > end) return null;
  return ((value - start) / (end - start)) * 100;
}

/** Position of "now" in the window, or null when the window lies wholly in the past. */
export function nowPercent(window: WindowLike, nowMs: number): number | null {
  const start = serverTimeMs(window.start);
  const end = serverTimeMs(window.end);
  if (!(nowMs >= start && nowMs <= end)) return null;
  return ((nowMs - start) / (end - start)) * 100;
}

/** Three shades of activity: by the share of the busiest bucket on screen. */
export function intensityLevel(calls: number, maxCalls: number): 0 | 1 | 2 | 3 {
  if (calls <= 0) return 0;
  const share = calls / Math.max(1, maxCalls);
  if (share > 2 / 3) return 3;
  if (share > 1 / 3) return 2;
  return 1;
}

/** The stretch drawn as "busy but quiet": from the last activity to now, clipped to the window. */
export function quietSpan(lastActiveAt: string | null, window: WindowLike, nowMs: number): BucketBox | null {
  const start = serverTimeMs(window.start);
  const end = serverTimeMs(window.end);
  const from = Math.max(serverTimeMs(lastActiveAt), start);
  const to = Math.min(nowMs, end);
  if (!Number.isFinite(from) || !(to > from)) return null;
  const span = end - start;
  return { left: ((from - start) / span) * 100, width: ((to - from) / span) * 100 };
}

const TICK_STEPS_S = [60, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 604800];

/** Axis ticks on round instants: at most `maxTicks`, as [percent, epoch ms]. */
export function axisTicks(window: WindowLike, maxTicks = 6): [number, number][] {
  const start = serverTimeMs(window.start);
  const end = serverTimeMs(window.end);
  if (!Number.isFinite(start) || !(end > start)) return [];
  const spanS = (end - start) / 1000;
  const fits = (s: number) => Math.floor(spanS / s) + 1 <= maxTicks;
  const step = (TICK_STEPS_S.find(fits) ?? TICK_STEPS_S[TICK_STEPS_S.length - 1]) * 1000;
  const ticks: [number, number][] = [];
  for (let at = Math.ceil(start / step) * step; at <= end; at += step) {
    ticks.push([((at - start) / (end - start)) * 100, at]);
  }
  return ticks;
}

/** A window from `startMs` to `endMs`, as the UTC instants the API takes. */
function windowBetween(startMs: number, endMs: number): { start: string; end: string } {
  return { start: epochMsToIso(startMs) ?? '', end: epochMsToIso(endMs) ?? '' };
}

/** The same span moved one span earlier (-1) or later (+1), at most 24 hours long. */
export function shiftWindow(window: WindowLike, direction: -1 | 1): { start: string; end: string } {
  const start = serverTimeMs(window.start);
  const end = serverTimeMs(window.end);
  const span = Math.min(end - start, 24 * 3600 * 1000);
  const from = direction < 0 ? start - span : end;
  return windowBetween(from, from + span);
}

/** A window of `spanMs` that ends at `endMs`. */
export function windowEndingAt(endMs: number, spanMs: number): { start: string; end: string } {
  return windowBetween(endMs - spanMs, endMs);
}

export interface TreeLane {
  agent_id: string;
  parent_agent_id: string | null;
  kind: string;
  started_at: string;
}

/**
 * Lanes in tree order with their depth: the leader first, each subagent under the
 * lane that dispatched it (when that lane is loaded), siblings by dispatch time.
 */
export function laneTree<T extends TreeLane>(lanes: T[]): { lane: T; depth: number }[] {
  const byStart = [...lanes].sort((a, b) => serverTimeMs(a.started_at) - serverTimeMs(b.started_at));
  const ids = new Set(lanes.map((lane) => lane.agent_id));
  const leaderIds = new Set(lanes.filter((lane) => lane.kind === 'leader').map((lane) => lane.agent_id));
  const children = new Map<string, T[]>();
  const roots: T[] = [];
  for (const lane of byStart) {
    const parent = lane.parent_agent_id;
    if (lane.kind === 'leader' || !parent || !ids.has(parent) || leaderIds.has(parent)) {
      roots.push(lane);
    } else {
      children.set(parent, [...(children.get(parent) ?? []), lane]);
    }
  }
  roots.sort((a, b) => Number(b.kind === 'leader') - Number(a.kind === 'leader'));
  const ordered: { lane: T; depth: number }[] = [];
  const visit = (lane: T, depth: number) => {
    ordered.push({ lane, depth });
    for (const child of children.get(lane.agent_id) ?? []) visit(child, depth + 1);
  };
  for (const root of roots) visit(root, 0);
  return ordered;
}
