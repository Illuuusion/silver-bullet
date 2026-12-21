"use client";
import { createContext, useContext } from "react";

export const ReadOnlyContext = createContext(false);
export const useReadOnly = () => useContext(ReadOnlyContext);

export const AccountContext = createContext<string | undefined>(undefined);
export const useSocialAccount = () => useContext(AccountContext);

// Before changing the mounted account, the editor saves its dirty note to the
// original account. A pending command can refuse the switch until it is accepted.
export async function prepareAccountSwitch() {
  const waits: Promise<unknown>[] = [];
  window.dispatchEvent(new CustomEvent("silver-bullet:account-switch", { detail: waits }));
  await Promise.all(waits);
}
