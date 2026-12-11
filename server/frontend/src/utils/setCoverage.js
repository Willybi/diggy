/**
 * "% identifié" of a DJ set.
 *
 * TrackID sets carry `coverage` = share of the set DURATION that is identified
 * (0..1, e.g. 50 min identified on a 100 min set = 0.5). The old
 * identified_tracks / total_tracks ratio was always ~100 % because the import only
 * stores identified tracks, so it is only a fallback — for community (YouTube)
 * tracklists, whose lines are "reconnues" one by one.
 *
 * Returns { ratio, pct, label } or null when nothing is known.
 */
export function setCoverage(s) {
  if (!s) return null
  if (s.coverage != null) {
    const pct = Math.round(s.coverage * 100)
    return { ratio: s.coverage, pct, label: `${pct} % de la durée identifiée` }
  }
  if (s.total_tracks) {
    const ratio = s.identified_tracks / s.total_tracks
    return {
      ratio,
      pct: Math.round(ratio * 100),
      label: `${s.identified_tracks} / ${s.total_tracks} tracks reconnues`,
    }
  }
  return null
}
