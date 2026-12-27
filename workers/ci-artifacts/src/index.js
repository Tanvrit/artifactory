// CI artifact store: ci-artifacts.tanvrit.com → private R2 bucket tanvrit-ci-artifacts.
// The bucket is bound to this Worker only; tanvrit-artifacts is shared with a
// public download host and must never hold CI files.
//
// Why it exists: the org's GitHub Actions artifact quota is full, and the GX10
// runners (Linux ARM64 VMs and the Windows VM) cannot complete a TLS handshake
// to *.r2.cloudflarestorage.com, while they reach *.tanvrit.com normally.
//
// Auth is the job's GitHub OIDC token, so no shared secret exists:
//   - issuer token.actions.githubusercontent.com, audience AUDIENCE, RS256;
//   - repository_owner must be OWNER;
//   - a job may write only under its own repository and its own run id;
//   - a job may read any run of its own repository (promotion jobs).
//
// Keys: ci/<owner>/<repo>/<run_id>/<name>/<file>. A bucket lifecycle rule
// deletes ci/ after 14 days.
//
// Upload protocol (Worker request bodies are capped near 100 MB):
//   PUT    /v1/<repo>/<run>/<name>/<file>                     body ≤ 90 MB
//   POST   /v1/<repo>/<run>/<name>/<file>?mpu=create          → {uploadId}
//   PUT    /v1/...?mpu=<uploadId>&part=<n>                    body ≤ 90 MB → {etag}
//   POST   /v1/...?mpu=<uploadId>&complete  body [{partNumber,etag}]
//   GET    /v1/<repo>/<run>/<name>/                           → list (JSON)
//   GET    /v1/<repo>/<run>/<name>/<file>                     → bytes

const ISSUER = 'https://token.actions.githubusercontent.com';
const AUDIENCE = 'tanvrit-artifacts';
const OWNER = 'tanvrit';
const MAX_BODY = 90 * 1024 * 1024;
const SEGMENT = /^[A-Za-z0-9._-]{1,200}$/;

let jwksCache = { at: 0, keys: [] };

function json(status, body) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json', 'cache-control': 'no-store' },
  });
}

function b64url(s) {
  const pad = s.length % 4 ? '='.repeat(4 - (s.length % 4)) : '';
  const bin = atob(s.replace(/-/g, '+').replace(/_/g, '/') + pad);
  return Uint8Array.from(bin, (c) => c.charCodeAt(0));
}

async function jwks(force) {
  if (!force && Date.now() - jwksCache.at < 3600_000 && jwksCache.keys.length) return jwksCache.keys;
  const res = await fetch(`${ISSUER}/.well-known/jwks`);
  if (!res.ok) throw new Error('jwks fetch failed');
  jwksCache = { at: Date.now(), keys: (await res.json()).keys || [] };
  return jwksCache.keys;
}

export async function verifyToken(token, now = Date.now() / 1000, keyLoader = jwks) {
  const parts = (token || '').split('.');
  if (parts.length !== 3) return null;
  let header, claims;
  try {
    header = JSON.parse(new TextDecoder().decode(b64url(parts[0])));
    claims = JSON.parse(new TextDecoder().decode(b64url(parts[1])));
  } catch {
    return null;
  }
  if (header.alg !== 'RS256' || !header.kid) return null;
  let jwk = (await keyLoader(false)).find((k) => k.kid === header.kid);
  if (!jwk) jwk = (await keyLoader(true)).find((k) => k.kid === header.kid);
  if (!jwk) return null;
  const key = await crypto.subtle.importKey(
    'jwk', { kty: jwk.kty, n: jwk.n, e: jwk.e, alg: 'RS256', ext: true },
    { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' }, false, ['verify']);
  const ok = await crypto.subtle.verify('RSASSA-PKCS1-v1_5', key, b64url(parts[2]),
    new TextEncoder().encode(`${parts[0]}.${parts[1]}`));
  if (!ok) return null;
  const aud = Array.isArray(claims.aud) ? claims.aud : [claims.aud];
  if (claims.iss !== ISSUER || !aud.includes(AUDIENCE)) return null;
  if (typeof claims.exp !== 'number' || claims.exp < now - 30) return null;
  if (typeof claims.nbf === 'number' && claims.nbf > now + 30) return null;
  if (String(claims.repository_owner || '').toLowerCase() !== OWNER) return null;
  return claims;
}

// Returns {repo, run, name, file|null, key|prefix} or null when the path is malformed.
export function parsePath(pathname) {
  const seg = pathname.split('/').slice(1);
  if (seg[0] !== 'v1') return null;
  const [, repo, run, name, file, ...rest] = seg;
  if (rest.length) return null;
  if (!SEGMENT.test(repo || '') || !/^[0-9]{1,20}$/.test(run || '') || !SEGMENT.test(name || '')) return null;
  if (file !== undefined && file !== '' && !SEGMENT.test(file)) return null;
  const prefix = `ci/${OWNER}/${repo.toLowerCase()}/${run}/${name}/`;
  return { repo: repo.toLowerCase(), run, name, file: file || null, prefix, key: file ? prefix + file : null };
}

export function authorize(claims, target, write) {
  const repo = String(claims.repository || '').toLowerCase();
  if (repo !== `${OWNER}/${target.repo}`) return false;
  if (write && String(claims.run_id) !== target.run) return false;
  return true;
}

async function readCapped(request) {
  const len = Number(request.headers.get('content-length') || 'NaN');
  if (!Number.isFinite(len) || len > MAX_BODY) return null;
  return request.body;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === '/healthz') return json(200, { ok: true });
    const target = parsePath(url.pathname);
    if (!target) return json(404, { error: 'not found' });

    const auth = request.headers.get('authorization') || '';
    const claims = auth.startsWith('Bearer ') ? await verifyToken(auth.slice(7)) : null;
    if (!claims) return json(401, { error: 'GitHub OIDC token required (audience tanvrit-artifacts)' });
    const write = request.method === 'PUT' || request.method === 'POST';
    if (!authorize(claims, target, write)) return json(403, { error: 'token does not cover this path' });

    const bucket = env.ARTIFACTS;
    const mpu = url.searchParams.get('mpu');

    if (request.method === 'GET') {
      if (!target.file) {
        const files = [];
        let cursor;
        do {
          const listed = await bucket.list({ prefix: target.prefix, include: ['customMetadata'], cursor });
          for (const o of listed.objects) files.push({ name: o.key.slice(target.prefix.length), size: o.size, sha256: o.customMetadata?.sha256 || null });
          cursor = listed.truncated ? listed.cursor : undefined;
        } while (cursor);
        return json(200, { files });
      }
      const obj = await bucket.get(target.key);
      if (!obj) return json(404, { error: 'no such artifact' });
      const headers = new Headers({ 'content-type': 'application/octet-stream', 'content-length': String(obj.size), 'cache-control': 'no-store' });
      if (obj.customMetadata?.sha256) headers.set('x-artifact-sha256', obj.customMetadata.sha256);
      return new Response(obj.body, { headers });
    }

    if (!target.file) return json(400, { error: 'file name required' });
    // Every file carries its digest so downloads can fail closed. Parts need none.
    const sha256 = request.headers.get('x-artifact-sha256') || '';
    const isPart = request.method === 'PUT' && mpu && mpu !== 'create';
    const isComplete = request.method === 'POST' && mpu && mpu !== 'create';
    if (!isPart && !isComplete && !/^[0-9a-f]{64}$/.test(sha256)) return json(400, { error: 'x-artifact-sha256 (64 lowercase hex) required' });
    const meta = { customMetadata: { sha256 } };

    if (request.method === 'PUT' && !mpu) {
      const body = await readCapped(request);
      if (!body) return json(413, { error: `single PUT is limited to ${MAX_BODY} bytes; use multipart` });
      // R2 verifies the digest on write and rejects a mismatch.
      const obj = await bucket.put(target.key, body, { ...meta, sha256 });
      return json(201, { key: target.key, size: obj.size });
    }
    if (request.method === 'POST' && mpu === 'create') {
      const up = await bucket.createMultipartUpload(target.key, meta);
      return json(201, { uploadId: up.uploadId });
    }
    if (mpu && mpu !== 'create') {
      const up = bucket.resumeMultipartUpload(target.key, mpu);
      if (request.method === 'PUT') {
        const n = Number(url.searchParams.get('part'));
        if (!Number.isInteger(n) || n < 1 || n > 10000) return json(400, { error: 'bad part' });
        const body = await readCapped(request);
        if (!body) return json(413, { error: `a part is limited to ${MAX_BODY} bytes` });
        const part = await up.uploadPart(n, body);
        return json(200, { partNumber: part.partNumber, etag: part.etag });
      }
      if (request.method === 'POST' && url.searchParams.has('complete')) {
        const parts = await request.json();
        if (!Array.isArray(parts) || !parts.length) return json(400, { error: 'parts required' });
        const obj = await up.complete(parts.map((p) => ({ partNumber: Number(p.partNumber), etag: String(p.etag) })));
        return json(201, { key: target.key, size: obj.size });
      }
    }
    return json(405, { error: 'method not allowed' });
  },
};
