const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { cleanWorkspace, workspacePath } = require('./cleanup.cjs');

function fixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'runner-cleanup-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const workspace = path.join(root, '_work', 'example', 'example');
  const temp = path.join(root, '_work', '_temp');
  const sibling = path.join(root, '_work', 'other', 'other');
  const cache = path.join(root, 'gradle-cache');
  for (const folder of [workspace, temp, sibling, cache]) fs.mkdirSync(folder, { recursive: true });
  const environment = { GITHUB_REPOSITORY: 'Tanvrit/example', GITHUB_WORKSPACE: workspace, RUNNER_TEMP: temp };
  return { workspace, temp, sibling, cache, environment };
}

test('removes checkout and build contents, keeping workspace, caches, temp and another checkout', t => {
  const { workspace, temp, sibling, cache, environment } = fixture(t);
  fs.mkdirSync(path.join(workspace, 'web', 'out'), { recursive: true });
  fs.writeFileSync(path.join(workspace, 'web', 'out', 'app.js'), 'artifact');
  fs.writeFileSync(path.join(workspace, '.env.test'), 'job-owned');
  for (const folder of [temp, sibling, cache]) fs.writeFileSync(path.join(folder, 'keep'), 'preserve');
  if (process.platform !== 'win32') fs.symlinkSync(cache, path.join(workspace, 'cache-link'));
  cleanWorkspace(environment, workspacePath(environment));
  assert.deepEqual(fs.readdirSync(workspace), []);
  for (const folder of [temp, sibling, cache]) assert.equal(fs.readFileSync(path.join(folder, 'keep'), 'utf8'), 'preserve');
});

test('refuses a path outside the job checkout, mismatched job state or a swapped workspace', t => {
  const { workspace, sibling, environment } = fixture(t);
  fs.writeFileSync(path.join(sibling, 'keep'), 'preserve');
  assert.throws(() => workspacePath({ ...environment, GITHUB_WORKSPACE: sibling }), /outside/);
  assert.throws(() => cleanWorkspace(environment, sibling), /changed/);
  if (process.platform !== 'win32') {
    fs.rmdirSync(workspace);
    fs.symlinkSync(sibling, workspace);
    assert.throws(() => cleanWorkspace(environment, workspace), /replaced/);
  }
  assert.equal(fs.readFileSync(path.join(sibling, 'keep'), 'utf8'), 'preserve');
});
