"use client";
import { useState } from "react";
import { useRouter } from "next/navigation";
export function PreviewStart() {
  const router = useRouter();
  const [pending, setPending] = useState(false), [failed, setFailed] = useState(false);
  async function start() {
    setPending(true); setFailed(false);
    try {
      const response = await fetch("/api/preview", { method: "POST", credentials: "same-origin", cache: "no-store" });
      if (!response.ok) throw Error("Unavailable");
      router.replace("/");
    } catch { setFailed(true); setPending(false); }
  }
  return <><button disabled={pending} onClick={start}>{pending ? "Открываем…" : "Открыть юридический шаг"}</button>{failed && <p role="alert">Не удалось открыть синтетический аккаунт. Проверьте локальные сервисы и повторите.</p>}</>;
}
