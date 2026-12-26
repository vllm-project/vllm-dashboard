"use client";

import { useSearchParams } from "next/navigation";
import { withUrlFilters, type UrlFilterValue } from "@/lib/url-filters";

/**
 * Reads the current location rather than the rendered parameters, so several
 * changes from one event add up. Uses the History API because these filters
 * only affect client-side requests; the router would refetch the page.
 */
function setUrlFilters(changes: Record<string, UrlFilterValue>) {
  const search = withUrlFilters(window.location.search, changes);
  window.history.replaceState(
    null,
    "",
    `${window.location.pathname}${search ? `?${search}` : ""}${window.location.hash}`,
  );
}

/** Page filters kept in the URL, so a reload or a shared link restores them. */
export function useUrlFilters() {
  return [useSearchParams(), setUrlFilters] as const;
}
