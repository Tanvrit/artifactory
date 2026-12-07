'use strict';

// Synthetic release lookup only. No network, manifests or deployed state are changed.
const assert = require('node:assert/strict');
const { test } = require('node:test');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const vm = require('node:vm');
const { EventEmitter } = require('node:events');

const root = resolve(__dirname, '..');
function loadGenerator(assets = {}) {
  const source = readFileSync(resolve(__dirname, 'update-manifest.js'), 'utf8');
  const lookup = (url, options, callback) => {
    const filename = url.split('/').pop();
    const checksum = filename.endsWith('.sha256');
    const asset = assets[checksum ? filename.slice(0, -7) : filename];
    const request = new EventEmitter();
    request.end = () => {};
    request.destroy = () => {};
    queueMicrotask(() => {
      const response = new EventEmitter();
      response.statusCode = asset ? 200 : 404;
      response.headers = asset ? { 'content-length': String(asset.size) } : {};
      response.resume = () => {};
      callback(response);
      queueMicrotask(() => {
        if (asset && checksum && options.method !== 'HEAD') response.emit('data', asset.sha256);
        response.emit('end');
      });
    });
    return request;
  };
  const module = { exports: {} };
  function localRequire(name) {
    if (name === 'https') return { get: lookup, request: lookup };
    return require(name);
  }
  localRequire.main = {};
  vm.runInNewContext(source, { require: localRequire, module, __dirname,
    process: { stdout: { write() {} } }, console, queueMicrotask }, { filename: 'update-manifest.js' });
  return module.exports;
}

for (const file of ['worker/src/index.js', 'functions/_shared/constants.js', 'functions/_middleware.js']) {
  test(`${file} registers Jashva and preserves Wedding`, () => {
    const source = readFileSync(resolve(root, file), 'utf8');
    const list = source.match(/const VALID_PRODUCTS = (\[[\s\S]*?\]);/)[1];
    const products = vm.runInNewContext(list);
    assert.equal(products.filter(value => value === 'jashva').length, 1);
    assert.ok(products.includes('wedding'));
  });
}

test('Jashva generator uses actual brand and app web target without claiming unavailable installers', async () => {
  const { PRODUCT_META, PLATFORM_CONFIGS, PLATFORM_EXT, buildManifest } = loadGenerator();
  assert.equal(PRODUCT_META.jashva.display_name, 'Jashva');
  assert.deepEqual([...PLATFORM_CONFIGS.jashva], [...PLATFORM_CONFIGS.wedding]);
  const manifest = await buildManifest('jashva', '1.0.0', 12345, '2026-11-14T00:00:00Z', '', '', false);
  assert.equal(manifest.product, 'jashva');
  assert.equal(manifest.version, '1.0.0');
  assert.equal(manifest.build, 12345);
  assert.equal(manifest.platforms.web.url, 'https://jashva.com/app/');
  for (const [platform, entry] of Object.entries(manifest.platforms)) {
    if (!PLATFORM_EXT[platform]) continue;
    assert.equal(entry.available, false, platform);
    assert.equal(entry.sha256, '', platform);
    assert.equal(entry.size_bytes, 0, platform);
  }
});

test('both edge implementations accept the actual AppImage manifest key and preserve the alias', () => {
  for (const file of ['worker/src/index.js', 'functions/_shared/constants.js']) {
    const source = readFileSync(resolve(root, file), 'utf8');
    assert.match(source, /'linux-x64-app':\s*\{ ext: 'AppImage'/);
    assert.match(source, /'linux-x64-appimage':\s*\{ ext: 'AppImage'/);
  }
});

test('Jashva missing manifest is an API 404 rather than a portal page', async () => {
  const source = readFileSync(resolve(root, 'worker/src/index.js'), 'utf8');
  const worker = (await import(require('node:url').pathToFileURL(resolve(root, 'worker/src/index.js')).href)).default;
  const keys = [];
  const response = await worker.fetch(new Request('https://artifacts.tanvrit.com/jashva/latest.json'),
    { ARTIFACTS: { async get(key) { keys.push(key); return null; } } }, {});
  assert.equal(response.status, 404);
  assert.match(response.headers.get('content-type'), /application\/json/);
  assert.deepEqual(keys, ['manifests/jashva/latest.json']);
});


test('MeritDay publishes the two ARM64 formats independently with immutable versioned URLs', async () => {
  const files = {
    'school-1.0.1-linux-arm64.deb': { size: 96, sha256: 'a'.repeat(64) },
    'school-1.0.1-linux-arm64.AppImage': { size: 110, sha256: 'b'.repeat(64) },
    'school-1.0.1-linux-x64.AppImage': { size: 100, sha256: 'c'.repeat(64) },
  };
  const { PLATFORM_CONFIGS, buildManifest } = loadGenerator(files);
  const version = '1.0.1';
  const manifest = await buildManifest('school', version, 10001, '2026-12-07T00:00:00Z', '', '', false);
  assert.equal(manifest.display_name, 'MeritDay');
  assert.equal(manifest.platforms.web.url, 'https://meritday.com/app/');
  assert.ok(!PLATFORM_CONFIGS.jashva.includes('linux-arm64'));
  assert.equal(manifest.platforms['linux-x64'].available, false);
  assert.equal(manifest.platforms['linux-x64-app'].sha256, files['school-1.0.1-linux-x64.AppImage'].sha256);
  for (const [key, extension] of [['linux-arm64', 'deb'], ['linux-arm64-app', 'AppImage']]) {
    const filename = `school-${version}-linux-arm64.${extension}`;
    const entry = manifest.platforms[key];
    assert.equal(entry.url, `https://dl.tanvrit.com/releases/school/${version}/${filename}`);
    assert.equal(entry.r2_url, entry.url);
    assert.ok(entry.direct_url.endsWith(`/school-v${version}/${filename}`));
    assert.equal(entry.sha256, files[filename].sha256);
    assert.equal(entry.size_bytes, files[filename].size);
    assert.equal(entry.format, extension);
    assert.equal(entry.available, true);
  }
});

test('both edge implementations recognize MeritDay ARM64 installer shortcuts', async () => {
  const moduleUrl = file => require('node:url').pathToFileURL(resolve(root, file)).href;
  const worker = (await import(moduleUrl('worker/src/index.js'))).default;
  const pages = await import(moduleUrl('functions/[product]/[version]/[platform].js'));
  for (const [platform, extension] of [['linux-arm64', 'deb'], ['linux-arm64-app', 'AppImage']]) {
    const version = '1.0.1';
    const filename = `school-${version}-linux-arm64.${extension}`;
    const r2Url = `https://dl.tanvrit.com/releases/school/${version}/${filename}`;
    const githubUrl = `https://github.com/Tanvrit/artifactory/releases/download/school-v${version}/${filename}`;
    const env = { ARTIFACTS: { async get(key) {
      assert.equal(key, `manifests/school/${version}.json`);
      return { async json() { return { platforms: { [platform]: { available: true, r2_url: r2Url, direct_url: githubUrl } } }; } };
    } } };
    const request = new Request(`https://artifacts.tanvrit.com/school/${version}/${platform}`);
    const workerResponse = await worker.fetch(request, env, {});
    assert.equal(workerResponse.status, 302);
    assert.equal(workerResponse.headers.get('location'), r2Url);
    const pagesResponse = await pages.onRequest({ request, env, params: { product: 'school', version, platform } });
    assert.equal(pagesResponse.status, 302);
    assert.equal(pagesResponse.headers.get('location'), githubUrl);
  }
});
