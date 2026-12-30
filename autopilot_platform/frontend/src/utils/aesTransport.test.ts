import { afterEach, describe, expect, it, vi } from "vitest";
import {
  AES_ALGORITHM,
  AES_VERSION,
  HKDF_INFO,
  base64ToBytes,
  bytesToBase64,
  clearAesSession,
  decryptJsonEnvelope,
  encryptJsonBody,
  ensureAesSession,
  hasActiveAesSession,
  registerAesSessionKey,
  shouldEncryptPath,
  type AesPolicy,
  type AesSession,
} from "./aesTransport";

afterEach(() => {
  clearAesSession({ clearKeyRing: true });
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("shouldEncryptPath", () => {
  const basePolicy: AesPolicy = {
    enabled: true,
    enforce_required: true,
    whitelist_paths: [
      "/health",
      "/api/v1/webhooks/public",
      "/api/v1/jobs/*/logs/stream",
      "/api/v1/auth/login", // mandatory path must NOT be bypassed by whitelist
    ],
    encrypted_paths: [
      "/api/v1/auth/login",
      "/api/v1/ops/runtime-config",
      "/api/v1/webhooks",
      "/api/v1/webhooks/*",
    ],
  };

  it("returns false for all paths when policy is disabled", () => {
    const disabled: AesPolicy = { ...basePolicy, enabled: false };
    expect(shouldEncryptPath("/api/v1/auth/login", disabled)).toBe(false);
    expect(shouldEncryptPath("/api/v1/ops/runtime-config", disabled)).toBe(false);
    expect(shouldEncryptPath("/api/v1/webhooks/123", disabled)).toBe(false);
  });

  it("matches exact paths, trailing slashes, and query strings", () => {
    expect(shouldEncryptPath("/api/v1/ops/runtime-config", basePolicy)).toBe(true);
    expect(shouldEncryptPath("/api/v1/ops/runtime-config/", basePolicy)).toBe(true);
    expect(shouldEncryptPath("/api/v1/ops/runtime-config?foo=1", basePolicy)).toBe(true);
    expect(shouldEncryptPath("/api/v1/other-endpoint", basePolicy)).toBe(false);
  });

  it("matches wildcard * patterns and respects whitelist overrides", () => {
    expect(shouldEncryptPath("/api/v1/webhooks/abc-123", basePolicy)).toBe(true);
    expect(shouldEncryptPath("/api/v1/webhooks/public", basePolicy)).toBe(false);
    expect(shouldEncryptPath("/api/v1/jobs/job-99/logs/stream", basePolicy)).toBe(false);
  });

  it("always encrypts mandatory auth/token paths even if listed in whitelist", () => {
    expect(shouldEncryptPath("/api/v1/auth/login", basePolicy)).toBe(true);
    expect(shouldEncryptPath("/api/v1/auth/refresh", basePolicy)).toBe(true);
    expect(shouldEncryptPath("/api/v1/auth/users", basePolicy)).toBe(true);
    expect(shouldEncryptPath("/api/v1/auth/users/u-123", basePolicy)).toBe(true);
    expect(shouldEncryptPath("/api/v1/invites/tok-1/register", basePolicy)).toBe(true);
    expect(shouldEncryptPath("/api/v1/auth/ide-handoff/consume", basePolicy)).toBe(true);
    expect(shouldEncryptPath("/api/v1/tokens", basePolicy)).toBe(true);
  });
});

describe("encryptJsonBody & decryptJsonEnvelope", () => {
  it("roundtrips JSON payloads including Unicode with WebCrypto AES-256-GCM", async () => {
    const rawKey = globalThis.crypto.getRandomValues(new Uint8Array(new ArrayBuffer(32)));
    const cryptoKey = await globalThis.crypto.subtle.importKey(
      "raw",
      rawKey,
      { name: "AES-GCM" },
      false,
      ["encrypt", "decrypt"],
    );
    const keyId = "k_0123456789abcdef0123";
    registerAesSessionKey(keyId, cryptoKey);

    const session: AesSession = {
      keyId,
      mode: "ecdh",
      key: cryptoKey,
      expiresAt: Date.now() + 3600_000,
      policy: {
        enabled: true,
        enforce_required: true,
        whitelist_paths: [],
        encrypted_paths: ["/api/v1/auth/login"],
      },
    };

    const plaintext = JSON.stringify({ username: "admin", note: "测试加密负载🔐", count: 42 });
    const env1 = await encryptJsonBody(plaintext, session);
    const env2 = await encryptJsonBody(plaintext, session);

    const parsed1 = JSON.parse(env1) as { alg: string; v: string; iv: string; ct: string };
    const parsed2 = JSON.parse(env2) as { alg: string; v: string; iv: string; ct: string };

    expect(parsed1.alg).toBe(AES_ALGORITHM);
    expect(parsed1.v).toBe(AES_VERSION);
    expect(base64ToBytes(parsed1.iv).byteLength).toBe(12);
    expect(parsed1.iv).not.toBe(parsed2.iv);

    const decrypted = await decryptJsonEnvelope(env1, keyId);
    expect(decrypted).toBe(plaintext);

    // Tampered ciphertext must fail authentication
    const ctBytes = base64ToBytes(parsed1.ct);
    ctBytes[0] ^= 0xff;
    const tampered = JSON.stringify({ ...parsed1, ct: bytesToBase64(ctBytes) });
    await expect(decryptJsonEnvelope(tampered, keyId)).rejects.toThrow();

    // Unknown keyId must reject
    await expect(decryptJsonEnvelope(env1, "k_ffffffffffffffffffff")).rejects.toThrow();
  });
});

describe("ensureAesSession & clearAesSession", () => {
  it("caches disabled policy and resets cleanly on clearAesSession", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/v1/security/crypto-policy")) {
        return Response.json({
          enabled: false,
          enforce_required: false,
          whitelist_paths: [],
          encrypted_paths: [],
        });
      }
      return new Response("not found", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    expect(await ensureAesSession("")).toBeNull();
    expect(await ensureAesSession("")).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    clearAesSession();
    expect(hasActiveAesSession()).toBe(false);
    expect(await ensureAesSession("")).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("performs real WebCrypto ECDH P-256 + HKDF-SHA256 handshake and clears session state", async () => {
    const subtle = globalThis.crypto.subtle;
    const serverKeyPair = await subtle.generateKey(
      { name: "ECDH", namedCurve: "P-256" },
      true,
      ["deriveBits"],
    );
    const serverPubRaw = new Uint8Array(await subtle.exportKey("raw", serverKeyPair.publicKey));
    const hkdfSalt = globalThis.crypto.getRandomValues(new Uint8Array(new ArrayBuffer(32)));
    let serverAesKey: CryptoKey | null = null;
    const issuedKeyId = "k_abcdef0123456789abcd";

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/api/v1/security/crypto-policy")) {
        return Response.json({
          enabled: true,
          enforce_required: true,
          whitelist_paths: ["/health"],
          encrypted_paths: ["/api/v1/auth/login", "/api/v1/ops/runtime-config"],
        });
      }
      if (url.endsWith("/api/v1/security/handshake")) {
        const body = JSON.parse(String(init?.body || "{}")) as {
          mode: string;
          client_pub_key: string;
        };
        expect(body.mode).toBe("ecdh");
        const clientPubBytes = base64ToBytes(body.client_pub_key);
        expect(clientPubBytes.byteLength).toBe(65);
        expect(clientPubBytes[0]).toBe(0x04);

        const clientPubKey = await subtle.importKey(
          "raw",
          clientPubBytes,
          { name: "ECDH", namedCurve: "P-256" },
          false,
          [],
        );
        const sharedBits = await subtle.deriveBits(
          { name: "ECDH", public: clientPubKey },
          serverKeyPair.privateKey,
          256,
        );
        const hkdfBase = await subtle.importKey("raw", sharedBits, "HKDF", false, ["deriveKey"]);
        serverAesKey = await subtle.deriveKey(
          {
            name: "HKDF",
            hash: "SHA-256",
            salt: hkdfSalt,
            info: new TextEncoder().encode(HKDF_INFO),
          },
          hkdfBase,
          { name: "AES-GCM", length: 256 },
          false,
          ["encrypt", "decrypt"],
        );

        return Response.json({
          key_id: issuedKeyId,
          mode: "ecdh",
          algorithm: AES_ALGORITHM,
          version: AES_VERSION,
          server_pub_key: bytesToBase64(serverPubRaw),
          hkdf_salt: bytesToBase64(hkdfSalt),
          hkdf_info: HKDF_INFO,
          expires_in: 7200,
          enabled: true,
          enforce_required: true,
          whitelist_paths: ["/health"],
          encrypted_paths: ["/api/v1/auth/login", "/api/v1/ops/runtime-config"],
        });
      }
      return new Response("not found", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    const session = await ensureAesSession("");
    expect(session).not.toBeNull();
    expect(session!.keyId).toBe(issuedKeyId);
    expect(session!.mode).toBe("ecdh");
    expect(hasActiveAesSession()).toBe(true);
    expect(serverAesKey).not.toBeNull();

    // Verify client-encrypted payload can be decrypted by server-derived AES key
    const payload = JSON.stringify({ secret: "hello-aes-gcm" });
    const encrypted = await encryptJsonBody(payload, session!);
    const env = JSON.parse(encrypted) as { iv: string; ct: string };
    const serverPlainBuf = await subtle.decrypt(
      { name: "AES-GCM", iv: base64ToBytes(env.iv) },
      serverAesKey!,
      base64ToBytes(env.ct),
    );
    expect(new TextDecoder().decode(serverPlainBuf)).toBe(payload);

    // Default clearAesSession() preserves sessionKeyRing for concurrent in-flight decryption
    clearAesSession();
    expect(hasActiveAesSession()).toBe(false);
    expect(await decryptJsonEnvelope(encrypted, issuedKeyId)).toBe(payload);

    // Explicit clearKeyRing: true removes key from key ring
    clearAesSession({ clearKeyRing: true });
    await expect(decryptJsonEnvelope(encrypted, issuedKeyId)).rejects.toThrow();
  });

  it("coalesces concurrent forced ensureAesSession({ force: true }) into a single handshake", async () => {
    const rawKey = globalThis.crypto.getRandomValues(new Uint8Array(new ArrayBuffer(32)));
    const sessionKeyB64 = bytesToBase64(rawKey);
    let policyCalls = 0;
    let handshakeCalls = 0;
    let releaseHandshake!: () => void;
    const handshakeGate = new Promise<void>((resolve) => {
      releaseHandshake = resolve;
    });

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/v1/security/crypto-policy")) {
        policyCalls += 1;
        return Response.json({
          enabled: true,
          enforce_required: true,
          whitelist_paths: [],
          encrypted_paths: ["/api/v1/auth/login"],
        });
      }
      if (url.endsWith("/api/v1/security/handshake")) {
        handshakeCalls += 1;
        await handshakeGate;
        return Response.json({
          key_id: "k_coalesced_1234567890",
          mode: "compat",
          session_key: sessionKeyB64,
          expires_in: 7200,
          enabled: true,
          enforce_required: true,
          whitelist_paths: [],
          encrypted_paths: ["/api/v1/auth/login"],
        });
      }
      return new Response("not found", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    const p1 = ensureAesSession("", { force: true });
    const p2 = ensureAesSession("", { force: true });
    const p3 = ensureAesSession("", { force: true });
    releaseHandshake();

    const [s1, s2, s3] = await Promise.all([p1, p2, p3]);
    expect(s1).not.toBeNull();
    expect(s1!.keyId).toBe("k_coalesced_1234567890");
    expect(s2).toBe(s1);
    expect(s3).toBe(s1);
    expect(policyCalls).toBe(1);
    expect(handshakeCalls).toBe(1);
  });

  it("applies negative backoff on 429/500 and does not downgrade ecdh to compat on transient errors", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-30T00:00:00Z"));

    let policyCalls = 0;
    let handshakeCalls = 0;
    let handshakeStatus = 429;

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/v1/security/crypto-policy")) {
        policyCalls += 1;
        return Response.json({
          enabled: true,
          enforce_required: true,
          whitelist_paths: [],
          encrypted_paths: ["/api/v1/auth/login"],
        });
      }
      if (url.endsWith("/api/v1/security/handshake")) {
        handshakeCalls += 1;
        return new Response("rate limited", { status: handshakeStatus });
      }
      return new Response("not found", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    // 429 on ECDH handshake must NOT fall back to compat (only 1 handshake call)
    expect(await ensureAesSession("")).toBeNull();
    expect(policyCalls).toBe(1);
    expect(handshakeCalls).toBe(1);

    // Subsequent calls within 5s backoff window must return null with 0 network calls
    expect(await ensureAesSession("")).toBeNull();
    expect(await ensureAesSession("")).toBeNull();
    expect(policyCalls).toBe(1);
    expect(handshakeCalls).toBe(1);

    // After 5s backoff expires, next call retries; 500 also must not downgrade to compat
    handshakeStatus = 500;
    vi.advanceTimersByTime(5_001);
    expect(await ensureAesSession("")).toBeNull();
    expect(policyCalls).toBe(2);
    expect(handshakeCalls).toBe(2);

    // Backed off again immediately after 500
    expect(await ensureAesSession("")).toBeNull();
    expect(policyCalls).toBe(2);
    expect(handshakeCalls).toBe(2);
  });
});
