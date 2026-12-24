export interface TransitionPlan {
  crossfadeSeconds: number;
  prefetchLeadSeconds: number;
}

export function prefetchQueueIndex(
  queue: readonly string[],
  currentIndex: number,
  shuffle: boolean,
  repeat: "off" | "all" | "one",
  sleepTimerEndTrackId: string | null,
): number | null {
  if (!queue.length || shuffle || repeat === "one" || currentIndex < 0 || currentIndex >= queue.length) return null;
  if (sleepTimerEndTrackId && sleepTimerEndTrackId === queue[currentIndex]) return null;
  const next = (currentIndex + 1) % queue.length;
  return queue[next] && queue[next] !== queue[currentIndex] ? next : null;
}

/** Bound overlap and keep short tracks from losing most of their play time. */
export function planAudioTransition(
  durationSeconds: number,
  enabled: boolean,
  requestedSeconds: number,
): TransitionPlan {
  const requested = Number.isFinite(requestedSeconds)
    ? Math.max(1, Math.min(12, Math.round(requestedSeconds)))
    : 3;
  const crossfadeSeconds = enabled && Number.isFinite(durationSeconds) && durationSeconds > requested * 2 + 1
    ? requested
    : 0;

  // Start standby authorization and metadata discovery well before the fade.
  // The controller keeps preload="metadata" until fade + 5 seconds remain, so
  // this earlier lead does not eagerly download the full next track on mobile.
  // It gives slower/high-latency connections time to obtain a valid B2 lease.
  const prefetchLeadSeconds = crossfadeSeconds > 0
    ? Math.min(29, Math.max(20, crossfadeSeconds + 17))
    : 5;

  return { crossfadeSeconds, prefetchLeadSeconds };
}

/** Allow one delayed retry after a standby lease failure, then stop retrying this track. */
export function planStandbyLeaseRetry(nowMs: number, retryCount: number): number {
  return retryCount <= 1 ? nowMs + 3_000 : Number.POSITIVE_INFINITY;
}

/** True when the buffered range containing the playhead has enough audio ahead. */
export function hasBufferedAudioLead(
  currentTime: number,
  ranges: readonly { start: number; end: number }[],
  requiredSeconds: number,
): boolean {
  if (!Number.isFinite(currentTime) || !Number.isFinite(requiredSeconds) || requiredSeconds < 0) return false;
  return ranges.some((range) =>
    Number.isFinite(range.start) &&
    Number.isFinite(range.end) &&
    currentTime >= range.start - 0.05 &&
    range.end - currentTime >= requiredSeconds,
  );
}
