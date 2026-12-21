"use client";
import { useState } from "react";
import { useRouter } from "next/navigation";
export function StartTrendsPreview() {
  const router = useRouter();
  const [pending, setPending] = useState(false), [error, setError] = useState(false);
  async function start() {
    setPending(true); setError(false);
    try {
      const response = await fetch("/api/trends-preview", { method: "POST", credentials: "same-origin", cache: "no-store" });
      if (!response.ok) throw Error("preview_unavailable");
      router.replace("/#trends");
    } catch { setError(true); setPending(false); }
  }
  return <><button disabled={pending} onClick={() => { void start(); }}>Открыть «Тренды»</button>{error && <p role="alert">Не удалось открыть preview. Проверьте локальные сервисы.</p>}</>;
}
