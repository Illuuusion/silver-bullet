import type { NextConfig } from "next";

function developmentOrigins(): string[] {
  const value = process.env.NEXT_DEV_ALLOWED_ORIGIN;
  if (!value) return [];
  // One DNS hostname or HTTP(S) origin, with no credentials, port, path or wildcard.
  const match = /^(?:https?:\/\/)?([a-zA-Z0-9.-]+)\/?$/.exec(value);
  const hostname = match?.[1].toLowerCase();
  if (!hostname || hostname.length > 253 || hostname.split(".").some(label =>
    label.length > 63 || !/^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$/.test(label))) {
    throw new Error("NEXT_DEV_ALLOWED_ORIGIN must be one exact DNS hostname or HTTP(S) origin");
  }
  return [hostname];
}

const config: NextConfig = {
  output: "standalone",
  poweredByHeader: false,
  // Supported request-path mitigations; do not patch Next's compiled dependencies.
  compress: false,
  images: { unoptimized: true },
  // Quick Tunnel rotation changes runtime configuration only, never production policy.
  ...(process.env.NODE_ENV === "development" ? {
    allowedDevOrigins: developmentOrigins(),
  } : {}),
  logging: { incomingRequests: { ignore: [/\/auth\/email\/callback/, /\/connect\/instagram\//] } },
  async headers() {
    const common = { source: "/:path*", headers: [
      { key: "X-Content-Type-Options", value: "nosniff" },
      { key: "X-Frame-Options", value: "DENY" },
      { key: "Referrer-Policy", value: "no-referrer" },
      { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
      { key: "X-Robots-Tag", value: "noindex, nofollow" },
      // Short, host-only policy for temporary HTTPS origins; no preload/subdomains.
      { key: "Strict-Transport-Security", value: "max-age=300" },
      ...(process.env.NODE_ENV === "production" ? [
        { key: "Content-Security-Policy", value: "default-src 'self'; script-src 'self' 'unsafe-inline' https://www.instagram.com/embed.js; style-src 'self' 'unsafe-inline'; img-src 'self' data: https://i.ytimg.com; connect-src 'self'; frame-src 'self' https://www.instagram.com; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'" },
      ] : []),
    ] };
    return [...["/auth/email/callback", "/connect/instagram/callback", "/connect/instagram/mock"].map(source => ({ source, headers: [
      { key: "Cache-Control", value: "private, no-store" },
      { key: "Referrer-Policy", value: "no-referrer" },
      { key: "X-Robots-Tag", value: "noindex, nofollow" },
      { key: "Content-Security-Policy", value: "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'" },
    ] })), common];
  },
};
export default config;
