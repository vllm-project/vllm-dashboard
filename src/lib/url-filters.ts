/** A filter value for the URL. Null removes it; a list repeats the parameter. */
export type UrlFilterValue = string | readonly string[] | null;

/** `search` with `changes` applied and every other parameter kept. */
export function withUrlFilters(
  search: string,
  changes: Record<string, UrlFilterValue>,
): string {
  const params = new URLSearchParams(search);
  for (const [name, value] of Object.entries(changes)) {
    params.delete(name);
    if (value === null) continue;
    for (const item of typeof value === "string" ? [value] : value) {
      params.append(name, item);
    }
  }
  return params.toString();
}

/** The parameter when it is one of `allowed`, otherwise `fallback`. */
export function urlChoice<T extends string>(
  value: string | null,
  allowed: readonly T[],
  fallback: T,
): T {
  return allowed.find((item) => item === value) ?? fallback;
}

/** A whole number of at least `min`, otherwise `min`. */
export function urlPage(value: string | null, min: number): number {
  const page = Number(value ?? min);
  return Number.isSafeInteger(page) && page >= min ? page : min;
}

/** A date or timestamp the date pickers can show, otherwise `fallback`. */
export function urlDate(value: string | null, fallback: string): string {
  if (value === null) return fallback;
  return value === "" || Number.isFinite(Date.parse(value)) ? value : fallback;
}
