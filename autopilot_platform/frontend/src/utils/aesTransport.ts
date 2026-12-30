/**
 * Browser-side WebCrypto AES-256-GCM transport encryption client.
 * Matches backend protocol in `autopilot_platform/core/aes_policy.py` and `aes_transport.py`.
 */

export const AES_HEADER_ENCRYPTED = "X-AP-Encrypted";
export const AES_HEADER_ACCEPT = "X-AP-Accept-Encrypted";
export const AES_HEADER_KEY_ID = "X-AP-Key-Id";
export const AES_ALGORITHM = "AES-256-GCM";
export const AES_VERSION = "aes-256-gcm-v1";
export const HKDF_INFO = "autopilot-aes-transport-v1";

export const MANDATORY_ENCRYPTED_PATHS: readonly string[] = [
  "/api/v1/auth/login",
  "/api/v1/auth/refresh",
  "/api/v1/auth/users",
  "/api/v1/auth/users/*",
  "/api/v1/invites/*/register",
  "/api/v1/auth/ide-handoff/consume",
  "/api/v1/tokens",
];

export const AES_SKIP_PATHS: readonly string[] = [
  "/health",
  "/healthz",
  "/readyz",
  "/api/v1/security/handshake",
  "/api/v1/security/crypto-policy",
];

export interface AesPolicy {
  enabled: boolean;
  enforce_required: boolean;
  whitelist_paths: string[];
  encrypted_paths: string[];
  algorithm?: string;
  version?: string;
}

export interface AesSession {
  keyId: string;
  mode: "ecdh" | "compat";
  key: CryptoKey;
  expiresAt: number;
  policy: AesPolicy;
}

interface HandshakeResponse {
  key_id: string;
  mode: "ecdh" | "compat";
  algorithm?: string;
  version?: string;
  server_pub_key?: string;
  hkdf_salt?: string;
  hkdf_info?: string;
  session_key?: string;
  expires_in?: number;
  enabled: boolean;
  enforce_required: boolean;
  whitelist_paths?: string[];
  encrypted_paths?: string[];
}

interface AesEnvelope {
  alg: string;
  v: string;
  iv: string;
  ct: string;
}

const MAX_KEY_RING_SIZE = 8;
const POLICY_CACHE_TTL_MS = 60_000;
const SESSION_RENEW_SKEW_MS = 60_000;
const HANDSHAKE_BACKOFF_MS = 5_000;

let policyCache: { policy: AesPolicy; fetchedAt: number } | null = null;
let activeSession: AesSession | null = null;
let inFlightHandshake: Promise<AesSession | null> | null = null;
let inFlightForcedHandshake: Promise<AesSession | null> | null = null;
let lastHandshakeFailureAt = 0;
let sessionEpoch = 0;
let warnedNoSubtle = false;
const sessionKeyRing = new Map<string, CryptoKey>();

function getSubtle(): SubtleCrypto | null {
  if (typeof globalThis === "undefined") return null;
  return globalThis.crypto?.subtle ?? null;
}

function utf8ToBytes(text: string): Uint8Array<ArrayBuffer> {
  const encoded = new TextEncoder().encode(text);
  const out = new Uint8Array(new ArrayBuffer(encoded.byteLength));
  out.set(encoded);
  return out;
}

export function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  const chunkSize = 0x8000;
  for (let i = 0; i < bytes.length; i += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize));
  }
  return btoa(binary);
}

export function base64ToBytes(b64: string): Uint8Array<ArrayBuffer> {
  const binary = atob((b64 || "").trim());
  const out = new Uint8Array(new ArrayBuffer(binary.length));
  for (let i = 0; i < binary.length; i++) {
    out[i] = binary.charCodeAt(i);
  }
  return out;
}

/** Normalize an HTTP path or URL to a canonical pathname without trailing slash. */
export function normalizeAesPath(rawPath: string): string {
  let cleaned = (rawPath || "/").trim();
  if (!cleaned) return "/";
  if (cleaned.startsWith("http://") || cleaned.startsWith("https://")) {
    try {
      cleaned = new URL(cleaned).pathname || "/";
    } catch {
      /* fall through */
    }
  }
  const qIdx = cleaned.indexOf("?");
  if (qIdx >= 0) cleaned = cleaned.slice(0, qIdx);
  const hIdx = cleaned.indexOf("#");
  if (hIdx >= 0) cleaned = cleaned.slice(0, hIdx);
  cleaned = cleaned.trim();
  if (!cleaned) return "/";
  if (!cleaned.startsWith("/")) cleaned = `/${cleaned}`;
  if (cleaned !== "/") {
    cleaned = cleaned.replace(/\/+$/, "") || "/";
  }
  return cleaned;
}

function fnmatchToRegex(pattern: string): RegExp {
  const escaped = pattern
    .replace(/[.+^${}()|[\]\\]/g, "\\$&")
    .replace(/\*/g, ".*")
    .replace(/\?/g, ".");
  return new RegExp(`^${escaped}$`);
}

/** Match a normalized path against fnmatch-style wildcard patterns (`*`, `?`). */
export function matchesAnyPattern(path: string, patterns: readonly string[]): boolean {
  const normPath = normalizeAesPath(path);
  for (const rawPat of patterns) {
    const pat = (rawPat || "").trim();
    if (!pat) continue;
    const normPat = pat === "/" || pat.endsWith("/*") ? pat : pat.replace(/\/+$/, "") || "/";
    if (normPath === normPat || fnmatchToRegex(normPat).test(normPath)) {
      return true;
    }
  }
  return false;
}

/** Return true if path is a mandatory auth/token endpoint that can never be whitelisted. */
export function isMandatoryEncryptedPath(path: string): boolean {
  return matchesAnyPattern(path, MANDATORY_ENCRYPTED_PATHS);
}

/** Return true if path should bypass AES transport processing (handshake/policy/health). */
export function isAesSkipPath(path: string): boolean {
  return matchesAnyPattern(path, AES_SKIP_PATHS);
}

/** Determine whether a request path should be encrypted under the active policy. */
export function shouldEncryptPath(path: string, policy: AesPolicy): boolean {
  if (!policy || !policy.enabled) return false;
  if (isMandatoryEncryptedPath(path)) return true;
  if (matchesAnyPattern(path, policy.whitelist_paths || [])) return false;
  return matchesAnyPattern(path, policy.encrypted_paths || []);
}

/** Register a session CryptoKey in the bounded ring buffer (max 8 entries). */
export function registerAesSessionKey(keyId: string, key: CryptoKey): void {
  const cleaned = (keyId || "").trim();
  if (!cleaned) return;
  if (sessionKeyRing.has(cleaned)) {
    sessionKeyRing.delete(cleaned);
  }
  sessionKeyRing.set(cleaned, key);
  while (sessionKeyRing.size > MAX_KEY_RING_SIZE) {
    const oldest = sessionKeyRing.keys().next().value;
    if (oldest === undefined) break;
    sessionKeyRing.delete(oldest);
  }
}

/** Return whether an active, non-expired AES session is currently cached. */
export function hasActiveAesSession(): boolean {
  return Boolean(activeSession && activeSession.expiresAt > Date.now() + SESSION_RENEW_SKEW_MS);
}

/** Clear cached policy and active session; preserves session key ring by default for in-flight decryption. */
export function clearAesSession(opts: { clearKeyRing?: boolean } = {}): void {
  sessionEpoch += 1;
  policyCache = null;
  activeSession = null;
  inFlightHandshake = null;
  inFlightForcedHandshake = null;
  lastHandshakeFailureAt = 0;
  if (opts.clearKeyRing) {
    sessionKeyRing.clear();
  }
}

function normalizeBase(apiBase: string): string {
  return (apiBase || "").trim().replace(/\/+$/, "");
}

function parsePolicy(raw: unknown): AesPolicy | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  if (typeof obj.enabled !== "boolean") return null;
  return {
    enabled: obj.enabled,
    enforce_required: Boolean(obj.enforce_required),
    whitelist_paths: Array.isArray(obj.whitelist_paths)
      ? obj.whitelist_paths.map((p) => String(p))
      : [],
    encrypted_paths: Array.isArray(obj.encrypted_paths)
      ? obj.encrypted_paths.map((p) => String(p))
      : [],
    algorithm: typeof obj.algorithm === "string" ? obj.algorithm : AES_ALGORITHM,
    version: typeof obj.version === "string" ? obj.version : AES_VERSION,
  };
}

async function performHandshake(
  base: string,
  subtle: SubtleCrypto,
  epoch: number,
): Promise<{ session: AesSession | null; policyDisabled?: boolean }> {
  const handshakeUrl = `${base}/api/v1/security/handshake`;

  // Attempt ECDH P-256 handshake first
  let allowCompatFallback = false;
  let keyPair: CryptoKeyPair | null = null;
  let clientPubB64 = "";
  try {
    keyPair = await subtle.generateKey(
      { name: "ECDH", namedCurve: "P-256" },
      true,
      ["deriveBits"],
    );
    const rawClientPub = new Uint8Array(await subtle.exportKey("raw", keyPair.publicKey));
    clientPubB64 = bytesToBase64(rawClientPub);
  } catch {
    allowCompatFallback = true;
  }

  if (!allowCompatFallback && keyPair) {
    let res: Response;
    try {
      res = await fetch(handshakeUrl, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: "ecdh", client_pub_key: clientPubB64 }),
      });
    } catch {
      return { session: null };
    }

    if (res.ok) {
      try {
        const data = (await res.json()) as HandshakeResponse;
        const policy = parsePolicy(data);
        if (!policy || !policy.enabled) {
          if (policy && epoch === sessionEpoch) {
            policyCache = { policy, fetchedAt: Date.now() };
          }
          return { session: null, policyDisabled: Boolean(policy && !policy.enabled) };
        }

        let aesKey: CryptoKey;
        let mode: "ecdh" | "compat" = "ecdh";
        if (data.mode === "ecdh" && data.server_pub_key && data.hkdf_salt) {
          const serverPubBytes = base64ToBytes(data.server_pub_key);
          const serverPubKey = await subtle.importKey(
            "raw",
            serverPubBytes,
            { name: "ECDH", namedCurve: "P-256" },
            false,
            [],
          );
          const sharedBits = await subtle.deriveBits(
            { name: "ECDH", public: serverPubKey },
            keyPair.privateKey,
            256,
          );
          const hkdfKey = await subtle.importKey("raw", sharedBits, "HKDF", false, ["deriveKey"]);
          aesKey = await subtle.deriveKey(
            {
              name: "HKDF",
              hash: "SHA-256",
              salt: base64ToBytes(data.hkdf_salt),
              info: utf8ToBytes(data.hkdf_info || HKDF_INFO),
            },
            hkdfKey,
            { name: "AES-GCM", length: 256 },
            false,
            ["encrypt", "decrypt"],
          );
        } else if (data.session_key) {
          mode = "compat";
          aesKey = await subtle.importKey(
            "raw",
            base64ToBytes(data.session_key),
            { name: "AES-GCM" },
            false,
            ["encrypt", "decrypt"],
          );
        } else {
          throw new Error("Invalid handshake response payload");
        }

        const ttlSec = typeof data.expires_in === "number" && data.expires_in > 0 ? data.expires_in : 7200;
        const session: AesSession = {
          keyId: data.key_id,
          mode,
          key: aesKey,
          expiresAt: Date.now() + ttlSec * 1000,
          policy,
        };
        return { session };
      } catch {
        allowCompatFallback = true;
      }
    } else if (res.status === 400 || res.status === 422 || res.status === 501) {
      // Only downgrade ecdh -> compat on explicit 400/unsupported, not on transient 429/5xx
      allowCompatFallback = true;
    } else {
      return { session: null };
    }
  }

  if (!allowCompatFallback) {
    return { session: null };
  }

  // Fallback: compat mode handshake (still requires subtle for AES-GCM operations)
  try {
    const res = await fetch(handshakeUrl, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode: "compat" }),
    });
    if (!res.ok) return { session: null };
    const data = (await res.json()) as HandshakeResponse;
    const policy = parsePolicy(data);
    if (!policy || !policy.enabled || !data.session_key || !data.key_id) {
      if (policy && epoch === sessionEpoch) {
        policyCache = { policy, fetchedAt: Date.now() };
      }
      return { session: null, policyDisabled: Boolean(policy && !policy.enabled) };
    }
    const aesKey = await subtle.importKey(
      "raw",
      base64ToBytes(data.session_key),
      { name: "AES-GCM" },
      false,
      ["encrypt", "decrypt"],
    );
    const ttlSec = typeof data.expires_in === "number" && data.expires_in > 0 ? data.expires_in : 7200;
    return {
      session: {
        keyId: data.key_id,
        mode: "compat",
        key: aesKey,
        expiresAt: Date.now() + ttlSec * 1000,
        policy,
      },
    };
  } catch {
    return { session: null };
  }
}

/**
 * Ensure an active AES-256-GCM transport session if enabled by server policy.
 * Returns `null` immediately when policy is disabled, backed off, or WebCrypto is unavailable.
 */
export async function ensureAesSession(
  apiBase = "",
  options: { force?: boolean } = {},
): Promise<AesSession | null> {
  const now = Date.now();
  const force = Boolean(options.force);

  if (force) {
    if (inFlightForcedHandshake) {
      return inFlightForcedHandshake;
    }
    activeSession = null;
    policyCache = null;
  } else {
    if (activeSession && activeSession.expiresAt > now + SESSION_RENEW_SKEW_MS) {
      return activeSession;
    }
    if (
      policyCache &&
      !policyCache.policy.enabled &&
      now - policyCache.fetchedAt < POLICY_CACHE_TTL_MS
    ) {
      return null;
    }
    if (lastHandshakeFailureAt > 0 && now - lastHandshakeFailureAt < HANDSHAKE_BACKOFF_MS) {
      return null;
    }
    if (inFlightHandshake) {
      return inFlightHandshake;
    }
  }

  const base = normalizeBase(apiBase);
  const epoch = sessionEpoch;

  let task!: Promise<AesSession | null>;
  task = (async (): Promise<AesSession | null> => {
    try {
      const policyRes = await fetch(`${base}/api/v1/security/crypto-policy`, {
        method: "GET",
        credentials: "include",
      });
      if (!policyRes.ok) {
        if (epoch === sessionEpoch) lastHandshakeFailureAt = Date.now();
        return null;
      }
      const policy = parsePolicy(await policyRes.json());
      if (!policy) {
        if (epoch === sessionEpoch) lastHandshakeFailureAt = Date.now();
        return null;
      }
      if (epoch !== sessionEpoch) return null;

      policyCache = { policy, fetchedAt: Date.now() };
      if (!policy.enabled) {
        activeSession = null;
        lastHandshakeFailureAt = 0;
        return null;
      }

      const subtle = getSubtle();
      if (!subtle) {
        if (!warnedNoSubtle) {
          warnedNoSubtle = true;
          console.warn(
            "[aesTransport] WebCrypto subtle API unavailable (non-HTTPS context); skipping AES transport encryption.",
          );
        }
        if (epoch === sessionEpoch) lastHandshakeFailureAt = Date.now();
        return null;
      }

      const { session, policyDisabled } = await performHandshake(base, subtle, epoch);
      if (epoch !== sessionEpoch) return null;
      if (!session) {
        if (!policyDisabled) {
          lastHandshakeFailureAt = Date.now();
        }
        return null;
      }

      lastHandshakeFailureAt = 0;
      activeSession = session;
      policyCache = { policy: session.policy, fetchedAt: Date.now() };
      registerAesSessionKey(session.keyId, session.key);
      return session;
    } catch {
      if (epoch === sessionEpoch) lastHandshakeFailureAt = Date.now();
      return null;
    } finally {
      if (inFlightHandshake === task) {
        inFlightHandshake = null;
      }
      if (inFlightForcedHandshake === task) {
        inFlightForcedHandshake = null;
      }
    }
  })();

  inFlightHandshake = task;
  if (force) {
    inFlightForcedHandshake = task;
  }
  return task;
}

/** Encrypt a UTF-8 JSON string into an AES-256-GCM JSON envelope string. */
export async function encryptJsonBody(plaintext: string, session: AesSession): Promise<string> {
  const subtle = getSubtle();
  if (!subtle) {
    throw new Error("WebCrypto subtle API is not available");
  }
  const iv = globalThis.crypto.getRandomValues(new Uint8Array(new ArrayBuffer(12)));
  const plaintextBytes = utf8ToBytes(plaintext);
  const cipherBuf = await subtle.encrypt({ name: "AES-GCM", iv }, session.key, plaintextBytes);
  const envelope: AesEnvelope = {
    alg: AES_ALGORITHM,
    v: AES_VERSION,
    iv: bytesToBase64(iv),
    ct: bytesToBase64(new Uint8Array(cipherBuf)),
  };
  return JSON.stringify(envelope);
}

/** Authenticate and decrypt an AES-256-GCM JSON envelope string using the key ring. */
export async function decryptJsonEnvelope(rawText: string, keyId: string): Promise<string> {
  const subtle = getSubtle();
  if (!subtle) {
    throw new Error("WebCrypto subtle API is not available");
  }
  const cleanedKeyId = (keyId || "").trim();
  const key =
    sessionKeyRing.get(cleanedKeyId) ??
    (activeSession && activeSession.keyId === cleanedKeyId ? activeSession.key : undefined);
  if (!key) {
    throw new Error(`AES session key not found for keyId: ${cleanedKeyId}`);
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(rawText);
  } catch {
    throw new Error("Encrypted envelope is not valid JSON");
  }
  if (!parsed || typeof parsed !== "object") {
    throw new Error("Encrypted envelope must be a JSON object");
  }
  const env = parsed as Partial<AesEnvelope>;
  if (env.v !== AES_VERSION) {
    throw new Error(`Unsupported AES envelope version: ${String(env.v)}`);
  }
  if (typeof env.iv !== "string" || typeof env.ct !== "string") {
    throw new Error("Encrypted envelope missing iv or ct");
  }

  const iv = base64ToBytes(env.iv);
  const ct = base64ToBytes(env.ct);
  if (iv.byteLength !== 12 || ct.byteLength < 16) {
    throw new Error("Invalid AES-GCM iv or ciphertext length");
  }

  const plainBuf = await subtle.decrypt({ name: "AES-GCM", iv }, key, ct);
  return new TextDecoder().decode(plainBuf);
}
