"use client";
import { createContext, useContext } from "react";

export const SidebarContext = createContext<{
  compact: boolean;
  accountHost: HTMLDivElement | null;
  historyHost: HTMLDivElement | null;
  newHost: HTMLDivElement | null;
  trashHost: HTMLDivElement | null;
  openStudio: (view?: "studio" | "trash") => void;
} | null>(null);
export const useSidebar = () => useContext(SidebarContext);
