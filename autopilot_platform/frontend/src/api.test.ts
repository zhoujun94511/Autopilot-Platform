import { afterEach, expect, it, vi } from "vitest";
import {
  clearSession,
  loadJwt,
  noteRefreshCookieActive,
  postLogout,
  saveJwt,
  saveOrgId,
  sessionFetch,
  tryRefreshSession,
} from "./api";

afterEach(() => {
  saveOrgId("");
  clearSession();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it("clears local login immediately and bounds a stalled logout", async () => {
  vi.useFakeTimers();
  const fetchLogout = vi.fn((_input: RequestInfo | URL, init?: RequestInit) =>
    new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
    }),
  );
  vi.stubGlobal("fetch", fetchLogout);
  saveJwt("fixture-access-token");
  noteRefreshCookieActive();
  const logout = postLogout();
  expect(loadJwt()).toBe("");
  expect(postLogout()).toBe(logout);

  await vi.advanceTimersByTimeAsync(5_000);
  await logout;
  expect(fetchLogout).toHaveBeenCalledOnce();
  expect(fetchLogout.mock.calls[0][1]?.signal?.aborted).toBe(true);
});

it("retains refresh capability after a temporary server error", async () => {
  const refresh = vi.fn()
    .mockResolvedValueOnce(new Response(null, { status: 503 }))
    .mockResolvedValueOnce(Response.json({ access_token: "new-fixture-token" }));
  vi.stubGlobal("fetch", refresh);
  saveJwt("fixture-access-token");
  noteRefreshCookieActive();
  expect(await tryRefreshSession()).toBe(false);
  expect(loadJwt()).toBe("fixture-access-token");
  expect(await tryRefreshSession()).toBe(true);
  expect(loadJwt()).toBe("new-fixture-token");
});

it("aborts an in-flight refresh when the local session ends", async () => {
  const fetchRefresh = vi.fn((_input: RequestInfo | URL, init?: RequestInit) =>
    new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
    }),
  );
  vi.stubGlobal("fetch", fetchRefresh);
  saveJwt("fixture-access-token");
  noteRefreshCookieActive();
  const refresh = tryRefreshSession();
  clearSession();
  expect(fetchRefresh.mock.calls[0][1]?.signal?.aborted).toBe(true);
  expect(await refresh).toBe(false);
  expect(loadJwt()).toBe("");
});

it("does not replay sessionFetch after 401 refresh if active org changed mid-flight", async () => {
  const validAccess = [
    btoa(JSON.stringify({ alg: "HS256" })),
    btoa(JSON.stringify({ typ: "access", exp: Math.floor(Date.now() / 1000) + 3600 })),
    "sig",
  ].join(".");
  saveJwt(validAccess);
  saveOrgId("org-a");
  noteRefreshCookieActive();

  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/auth/refresh")) {
      // Simulate user switching org while 401 refresh is in flight
      saveOrgId("org-b");
      return Response.json({ access_token: validAccess });
    }
    return new Response("unauthorized", { status: 401 });
  });
  vi.stubGlobal("fetch", fetchMock);

  const res = await sessionFetch("/api/v1/jobs");
  expect(res.status).toBe(401);
  // 1 initial /api/v1/jobs + 1 /auth/refresh, NO replay under mismatched org
  expect(fetchMock).toHaveBeenCalledTimes(2);
});
