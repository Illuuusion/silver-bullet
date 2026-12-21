// Node's fetch may replace Host with the URL authority. Use the built-in HTTP
// client for the explicit loopback hop, retaining the backend's literal Host gate.
import http from "node:http";

export async function pilotUpstream(url: string, options: RequestInit, host: string): Promise<Response> {
  const target = new URL(url);
  if (target.protocol !== "http:" || !["127.0.0.1", "localhost"].includes(target.hostname) || target.username || target.password) throw Error("Invalid pilot upstream");
  const socketPath = process.env.PILOT_API_SOCKET;
  if (socketPath !== undefined && socketPath !== "/run/pilot-api/api.sock") throw Error("Invalid pilot socket");
  return new Promise((resolve, reject) => {
    const headers = new Headers(options.headers);
    headers.set("Host", host);
    const request = http.request(target, { socketPath, method: options.method, headers: Object.fromEntries(headers), signal: options.signal ?? undefined }, incoming => {
      const chunks: Buffer[] = []; let size = 0;
      incoming.on("data", (chunk: Buffer) => { size += chunk.length; if (size > 2 * 1024 * 1024) { incoming.destroy(Error("Upstream response too large")); } else chunks.push(chunk); });
      incoming.on("error", reject);
      incoming.on("end", () => {
        const responseHeaders = new Headers();
        for (const [name, value] of Object.entries(incoming.headers)) {
          if (Array.isArray(value)) for (const entry of value) responseHeaders.append(name, entry);
          else if (value !== undefined) responseHeaders.set(name, value);
        }
        const status = incoming.statusCode ?? 502;
        resolve(new Response([204, 205, 304].includes(status) ? null : Buffer.concat(chunks), { status, headers: responseHeaders }));
      });
    });
    request.on("error", reject);
    if (options.body) {
      if (typeof options.body !== "string") { request.destroy(Error("Invalid pilot request body")); return; }
      request.write(options.body);
    }
    request.end();
  });
}
