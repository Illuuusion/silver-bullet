"use client";
import { createContext, type ReactNode } from "react";

export const TrendsPreviewContext = createContext(false);

export function TrendsPreviewProvider({ enabled, children }: { enabled: boolean; children: ReactNode }) {
  return <TrendsPreviewContext.Provider value={enabled}>{children}</TrendsPreviewContext.Provider>;
}
