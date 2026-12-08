import { describe, it, expect, vi, afterEach } from "vitest";
import { forward, routes } from "../../src/server/bff";
import { DRAFT_NARRATIVE_TIMEOUT_MS } from "../../src/server/report-routes";
import { csrfToken } from "../../src/server/security";

const settings = {
  origin: "https://console.test",
  apiOrigin: "https://api.test",
  supabaseUrl: "https://auth.test",
  supabaseKey: "key",
  csrfSecret: "x".repeat(32),
  local: false,
};
const userId = "11111111-1111-4111-8111-111111111111";
const org = "22222222-2222-4222-8222-222222222222";
const loc = "33333333-3333-4333-8333-333333333333";
const rev = "44444444-4444-4444-8444-444444444444";
const locals = (): App.Locals => ({
  settings,
  userId,
  token: "server-only-token",
  binding: "session-1",
  csrf: "",
  correlationId: "journey-1",
  auth: {} as App.Locals["auth"],
});
const reply = () =>
  new Response('{"data":{}}', {
    headers: { "Content-Type": "application/json" },
  });

afterEach(() => vi.restoreAllMocks());

describe("BFF request timeouts", () => {
  it("gives only the AI drafting routes a longer timeout", () => {
    const longer = routes.filter((route) => "timeoutMs" in route);
    expect(longer).toHaveLength(2);
    const narrative = longer.find((r) =>
      r.pattern.test(
        `organizations/${org}/command-center/reports/2026-09/previous/1/draft-narrative/`,
      ),
    );
    const reviewDraft = longer.find((r) =>
      r.pattern.test(
        `organizations/${org}/locations/${loc}/reviews/${rev}/responses/ai-draft/`,
      ),
    );
    expect((narrative as { timeoutMs: number } | undefined)?.timeoutMs).toBe(
      DRAFT_NARRATIVE_TIMEOUT_MS,
    );
    expect((reviewDraft as { timeoutMs: number } | undefined)?.timeoutMs).toBe(
      120_000,
    );
    expect(DRAFT_NARRATIVE_TIMEOUT_MS).toBe(200_000);
  });

  it("applies route timeouts to AI POSTs and keeps 25 s GET / 30 s POST defaults", async () => {
    const timeout = vi.spyOn(AbortSignal, "timeout");
    const base = `organizations/${org}/command-center/reports`;
    const post = (body = "{}") =>
      new Request("https://console.test/api/action/", {
        method: "POST",
        headers: {
          origin: "https://console.test",
          "Content-Type": "application/json",
          "X-CSRF-Token": csrfToken("session-1", userId, settings.csrfSecret),
        },
        body,
      });
    const run = async (request: Request, path: string) => {
      timeout.mockClear();
      const fetcher = vi.fn(async (_i: unknown, _init: RequestInit = {}) =>
        reply(),
      );
      expect((await forward(request, path, locals(), fetcher)).status).toBe(
        200,
      );
      return timeout.mock.calls[0][0];
    };
    expect(
      await run(post(), `${base}/2026-09/previous/1/draft-narrative/`),
    ).toBe(200_000);
    expect(
      await run(
        post(
          JSON.stringify({
            review_revision_id: rev,
            idempotency_key: "idem-key-1234",
          }),
        ),
        `organizations/${org}/locations/${loc}/reviews/${rev}/responses/ai-draft/`,
      ),
    ).toBe(120_000);
    expect(await run(post(), `${base}/2026-09/previous/1/approve/`)).toBe(
      30_000,
    );
    expect(
      await run(new Request("https://console.test/api/action/"), `${base}/`),
    ).toBe(25_000);
  });
});
