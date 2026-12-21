import { describe, expect, it, vi } from "vitest";
import { readBoundedBody } from "../lib/request-body";

describe("bounded proxy body", () => {
  it("accepts no body and counts UTF-8 bytes at the exact limit", async () => {
    expect(await readBoundedBody(new Request("https://creator.example"), 4)).toEqual(new Uint8Array());
    const bytes = new TextEncoder().encode("ЯЯ");
    const request = () => new Request("https://creator.example", { method: "POST", body: bytes });
    const result = await readBoundedBody(request(), 4);
    expect(result).not.toBeNull();
    expect(Array.from(result!)).toEqual(Array.from(bytes));
    expect(await readBoundedBody(request(), 3)).toBeNull();
  });

  it("cancels a streamed request when accumulated chunks exceed the limit", async () => {
    const cancel = vi.fn();
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new Uint8Array(3));
        controller.enqueue(new Uint8Array(2));
      },
      cancel,
    });
    const request = new Request("https://creator.example", { method: "POST", body: stream, duplex: "half" } as RequestInit);
    expect(await readBoundedBody(request, 4)).toBeNull();
    expect(cancel).toHaveBeenCalledOnce();
  });
});
