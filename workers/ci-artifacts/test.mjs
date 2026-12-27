// node workers/ci-artifacts/test.mjs — signs real RS256 tokens and checks auth + paths.
import assert from 'node:assert/strict';
import { webcrypto } from 'node:crypto';
import { verifyToken, parsePath, authorize } from './src/index.js';
const { subtle } = webcrypto;
const kp = await subtle.generateKey({ name: 'RSASSA-PKCS1-v1_5', modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: 'SHA-256' }, true, ['sign', 'verify']);
const jwk = { ...(await subtle.exportKey('jwk', kp.publicKey)), kid: 'k1' };
const enc = (o) => Buffer.from(JSON.stringify(o)).toString('base64url');
async function sign(claims, kid = 'k1') {
  const h = enc({ alg: 'RS256', kid }), p = enc(claims);
  const s = await subtle.sign('RSASSA-PKCS1-v1_5', kp.privateKey, new TextEncoder().encode(`${h}.${p}`));
  return `${h}.${p}.${Buffer.from(s).toString('base64url')}`;
}
const loader = async () => [jwk];
const now = 1_800_000_000;
const good = { iss: 'https://token.actions.githubusercontent.com', aud: 'tanvrit-artifacts', exp: now + 300, repository_owner: 'Tanvrit', repository: 'Tanvrit/app-lekhita', run_id: '42' };
assert.ok(await verifyToken(await sign(good), now, loader));
for (const bad of [{ aud: 'sts.amazonaws.com' }, { iss: 'https://evil' }, { exp: now - 100 }, { repository_owner: 'someone' }]) {
  assert.equal(await verifyToken(await sign({ ...good, ...bad }), now, loader), null, JSON.stringify(bad));
}
assert.equal(await verifyToken(await sign(good, 'unknown'), now, loader), null);
const t = await sign(good); const tampered = t.split('.'); tampered[1] = enc({ ...good, repository: 'Tanvrit/app-jashva' });
assert.equal(await verifyToken(tampered.join('.'), now, loader), null, 'tampered payload');
const p = parsePath('/v1/app-lekhita/42/lekhita-msix/Lekhita-1.0.msix');
assert.equal(p.key, 'ci/tanvrit/app-lekhita/42/lekhita-msix/Lekhita-1.0.msix');
for (const bad of ['/v1/../x/1/n/f', '/v1/r/abc/n/f', '/v1/r/1/n/f/extra', '/v2/r/1/n/f', '/v1/r/1/n%2F../f']) assert.equal(parsePath(bad), null, bad);
assert.ok(authorize(good, p, true));
assert.ok(!authorize(good, parsePath('/v1/app-lekhita/43/n/f'), true), 'other run write');
assert.ok(authorize(good, parsePath('/v1/app-lekhita/43/n/f'), false), 'other run read');
assert.ok(!authorize(good, parsePath('/v1/app-jashva/42/n/f'), false), 'other repo read');
console.log('ci-artifacts worker: all checks passed');
