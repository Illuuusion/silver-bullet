"use client";
import { createContext, useContext, useSyncExternalStore } from "react";
import { Language, languageStorageKey, preferredLanguage } from "./i18n";
import type { LocaleStore } from "./locale-store";
export const LocaleContext = createContext<LocaleStore | null>(null);
// Compatibility for isolated components/tests. Every product route inherits
// LocaleProvider from RootLayout; authenticated precedence lives in that store.
let sessionPreference: Language | null = null;
let preferenceWriteFailed = false;
const eventName = "creator-language-change";
function subscribe(callback: () => void) {
  function storageChanged() {
    sessionPreference = null; preferenceWriteFailed = false; callback();
  }
  window.addEventListener(eventName, callback);
  window.addEventListener("storage", storageChanged);
  return () => { window.removeEventListener(eventName, callback); window.removeEventListener("storage", storageChanged); };
}
function snapshot(): Language {
  if (preferenceWriteFailed && sessionPreference) return sessionPreference;
  let storage: Storage | null = null;
  try {
    storage = window.localStorage;
    const stored = storage.getItem(languageStorageKey);
    if (stored === "en" || stored === "ru") return stored;
  } catch { storage = null; /* Preference works without storage. */ }
  if (sessionPreference) return sessionPreference;
  return preferredLanguage(storage, navigator.language);
}
export function useLanguage(): [Language, (value: Language) => void] {
  const store = useContext(LocaleContext);
  const language = useSyncExternalStore(store?.subscribe ?? subscribe, store?.snapshot ?? snapshot, store?.serverSnapshot ?? (() => "en" as Language));
  function changeLanguage(value: Language) {
    sessionPreference = value;
    try { window.localStorage.setItem(languageStorageKey, value); preferenceWriteFailed = false; }
    catch { preferenceWriteFailed = true; /* Preference remains in memory. */ }
    window.dispatchEvent(new Event(eventName));
  }
  return [language, store?.change ?? changeLanguage];
}
export function useLocaleSession() { return useContext(LocaleContext)?.authenticate; }
