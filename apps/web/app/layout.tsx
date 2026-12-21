import type { Metadata } from "next";
import { cookies } from "next/headers";
import { languageCookie } from "@/lib/locale-store";
import { LocaleProvider } from "./locale-provider";
import { TrendsPreviewProvider } from "./trends-preview-context";
import "./styles.css";

export const metadata: Metadata = {
  title: "Silver Bullet",
  description: "Creator recommendations and observed experiment results",
};

export default async function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  const saved = (await cookies()).get(languageCookie)?.value;
  const language = saved === "ru" ? "ru" : "en";
  return <html lang={language}><body><LocaleProvider initialLanguage={language}>
    <TrendsPreviewProvider enabled={process.env.SB_TRENDS_PREVIEW === "1"}>{children}</TrendsPreviewProvider>
  </LocaleProvider></body></html>;
}
