// Formatting, in the active locale.
//
// Durations are the only interesting part: an SLA is read at a glance, so "4h 10m" beats
// "15000000 ms", and a negative remaining time is rendered as how far over it is rather than as a
// minus sign a tired reader can miss.

export function duration(ms: number, locale: string): string {
  const total = Math.abs(Math.round(ms / 1000));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const parts = new Intl.NumberFormat(locale);
  if (hours >= 24) {
    const days = Math.floor(hours / 24);
    return `${parts.format(days)}d ${parts.format(hours % 24)}h`;
  }
  if (hours >= 1) {
    return `${parts.format(hours)}h ${parts.format(minutes)}m`;
  }
  return `${parts.format(minutes)}m`;
}

export function moment(iso: string, locale: string): string {
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) {
    return iso;
  }
  return new Intl.DateTimeFormat(locale, {
    dateStyle: "medium",
    timeStyle: "short",
    timeZone: "UTC",
  }).format(parsed);
}

export function bytes(size: number, locale: string): string {
  const units = ["B", "kB", "MB"];
  let value = size;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${new Intl.NumberFormat(locale, { maximumFractionDigits: 1 }).format(value)} ${units[unit] ?? "B"}`;
}
