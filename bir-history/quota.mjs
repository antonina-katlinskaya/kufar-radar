// A generic D1 error code is not proof of a daily usage limit.
export function dailyQuotaKind(errors) {
  for (const e of errors) {
    const m=String(e?.message??'').toLowerCase();
    if (/\b(not|never)\s+(exceeded|exhausted|reached|hit)\b/.test(m)) continue;
    if (!/\b(daily|per day|per-day|today|00:00 utc)\b/.test(m) ||
        !/\b(quota|limit)\b/.test(m) ||
        !/\b(exceeded|exhausted|reached|used up|hit)\b/.test(m)) continue;
    if (/\b(rows? (read|reads)|read(s|ing)? (quota|limit)|read rows)\b/.test(m)) return 'read';
    if (/\b(rows? (written|write|writes)|writ(e|es|ing) (quota|limit)|written rows)\b/.test(m)) return 'write';
    if (/\bd1\b/.test(m)) return 'unspecified';
  }
  return null;
}
