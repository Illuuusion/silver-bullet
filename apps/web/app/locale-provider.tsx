"use client";
import { useEffect, useState, type ReactNode } from "react";
import { type Language } from "@/lib/i18n";
import { createLocaleStore } from "@/lib/locale-store";
import { LocaleContext, useLanguage } from "@/lib/use-language";
function DocumentLanguage() {
  const [language] = useLanguage();
  useEffect(() => { document.documentElement.lang = language; }, [language]);
  return null;
}
export function LocaleProvider({ initialLanguage, children }: { initialLanguage: Language; children: ReactNode }) {
  const [store] = useState(() => createLocaleStore(initialLanguage));
  return <LocaleContext.Provider value={store}><DocumentLanguage />{children}</LocaleContext.Provider>;
}
