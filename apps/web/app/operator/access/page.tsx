"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { authApi } from "@/lib/auth";
import { useLanguage } from "@/lib/use-language";
import { SignIn } from "@/app/sign-in";

// No public navigation. Existing admission, Origin, expiry and canary isolation
// remain enforced by the backend; this page grants no additional authority.
export default function OperatorAccess() {
  const [language] = useLanguage();
  const [mode, setMode] = useState<{ canary_auth?: boolean; mode: string | null } | null>(null);
  useEffect(() => { void authApi<{ canary_auth?: boolean; mode: string | null }>("pilot-availability").then(setMode).catch(() => {}); }, []);
  return <main>{mode && (mode.canary_auth || mode.mode === "real-user-pilot-v1") ? <SignIn language={language} canary={mode.canary_auth} onAuthenticated={() => window.location.replace("/")} /> : <Link href="/">Silver Bullet</Link>}</main>;
}
