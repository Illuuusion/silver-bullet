import { authApi } from "./auth";
export type LegalDocument = {
  document_id: string; version: string; language: "ru" | "en"; sha256: string;
  kind: "agreement" | "privacy" | "consent"; title: string; content: string;
  status: "draft" | "approved" | "active" | "retired"; effective_at: string | null;
};
export type LegalCatalog = { enabled: boolean; documents: LegalDocument[] };
export type LegalProof = {
  agreement: Pick<LegalDocument, "document_id" | "version" | "language" | "sha256">;
  accepted: boolean;
  privacy: Pick<LegalDocument, "document_id" | "version" | "language" | "sha256">;
  privacy_acknowledged: boolean;
};
export function reference(document: LegalDocument) {
  const { document_id, version, language, sha256 } = document;
  return { document_id, version, language, sha256 };
}
export function documentLink(document: LegalDocument) {
  return `/legal/${document.kind === "privacy" ? "privacy" : "terms"}?version=${encodeURIComponent(document.version)}&language=${document.language}`;
}
export const legalCatalog = () => authApi<LegalCatalog>("legal/documents");
