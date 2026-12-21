"use client";

import { useEffect, useState } from "react";
import type { Language } from "@/lib/i18n";
import { documentLink, legalCatalog, reference, type LegalCatalog, type LegalProof } from "@/lib/legal";

export function LegalLinks({ language }: { language: Language }) {
  return <p className="help-copy legal-links"><a href="/legal/terms" target="_blank" rel="noopener noreferrer">{language === "ru" ? "Пользовательское соглашение" : "User agreement"}</a>{" · "}<a href="/legal/privacy" target="_blank" rel="noopener noreferrer">{language === "ru" ? "Политика обработки персональных данных" : "Privacy policy"}</a></p>;
}

export function LegalConfirmation({ language, onChange }: { language: Language; onChange: (proof: LegalProof | null, required: boolean) => void }) {
  const ru = language === "ru";
  const [catalog, setCatalog] = useState<LegalCatalog | null>(null);
  const [failed, setFailed] = useState(false);
  const [acceptedVersion, setAcceptedVersion] = useState(""), [acknowledgedVersion, setAcknowledgedVersion] = useState("");
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    let active = true;
    void legalCatalog().then(value => { if (active) { setCatalog(value); setFailed(false); } }).catch(() => { if (active) setFailed(true); });
    return () => { active = false; };
  }, [retry]);
  const choose = (kind: "agreement" | "privacy") => catalog?.documents.find(d => d.status === "active" && d.kind === kind && d.language === language) ?? catalog?.documents.find(d => d.status === "active" && d.kind === kind && d.language === "ru");
  const agreement = choose("agreement"), privacy = choose("privacy");
  const agreementKey = agreement ? JSON.stringify(reference(agreement)) : "", privacyKey = privacy ? JSON.stringify(reference(privacy)) : "";
  const accepted = Boolean(agreementKey && acceptedVersion === agreementKey), acknowledged = Boolean(privacyKey && acknowledgedVersion === privacyKey);
  useEffect(() => {
    onChange(catalog?.enabled && agreement?.status === "active" && privacy?.status === "active" && accepted && acknowledged ? {
      agreement: reference(agreement), accepted: true, privacy: reference(privacy), privacy_acknowledged: true,
    } : null, catalog?.enabled !== false);
  }, [catalog, agreement, privacy, accepted, acknowledged, onChange]);
  if (failed) return <div role="alert"><p>{ru ? "Не удалось загрузить документы. Повторите перед подтверждением." : "Could not load legal documents. Retry before confirming."}</p><button type="button" onClick={() => setRetry(v => v + 1)}>{ru ? "Повторить" : "Retry"}</button></div>;
  if (!catalog) return <p role="status">{ru ? "Загрузка документов…" : "Loading documents…"}</p>;
  if (!catalog.enabled) return <><LegalLinks language={language} /><p className="help-copy">{ru ? "Документы подготовлены для согласования и пока не действуют." : "Draft documents are under review and are not effective yet."}</p></>;
  if (!agreement || !privacy || agreement.status !== "active" || privacy.status !== "active") return <p role="alert">{ru ? "Утверждённые документы пока недоступны. Регистрация приостановлена." : "Approved documents are unavailable. Registration is paused."}</p>;
  return <fieldset className="legal-confirmation"><legend>{ru ? "Документы" : "Legal documents"}</legend>
    {agreement.language !== language && <p className="help-copy">{ru ? "Полный текст на русском языке." : "The full legal text is available in Russian."}</p>}
    <label><input type="checkbox" checked={accepted} onChange={e => setAcceptedVersion(e.target.checked ? agreementKey : "")} /><span>{ru ? "Принимаю " : "I accept the "}<a target="_blank" rel="noopener noreferrer" href={documentLink(agreement)}>{ru ? "Пользовательское соглашение" : "User agreement"}</a> ({agreement.version})</span></label>
    <label><input type="checkbox" checked={acknowledged} onChange={e => setAcknowledgedVersion(e.target.checked ? privacyKey : "")} /><span>{ru ? "Ознакомлен(а) с " : "I have read the "}<a target="_blank" rel="noopener noreferrer" href={documentLink(privacy)}>{ru ? "Политикой обработки персональных данных" : "Privacy policy"}</a> ({privacy.version})</span></label>
    <p className="help-copy">{ru ? "Ознакомление с политикой не является согласием на дополнительные цели обработки." : "Reading the policy does not give consent to additional processing purposes."}</p>
  </fieldset>;
}
