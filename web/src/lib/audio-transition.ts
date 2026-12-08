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
  return {
    crossfadeSeconds,
    prefetchLeadSeconds: Math.min(17, Math.max(5, crossfadeSeconds + 5)),
  };
}
