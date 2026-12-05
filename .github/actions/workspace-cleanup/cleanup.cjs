const fs = require('node:fs');
const path = require('node:path');

function samePath(left, right) {
  return path.relative(left, right) === '';
}

function workspacePath(env) {
  const { GITHUB_WORKSPACE: workspace, RUNNER_TEMP: temp, GITHUB_REPOSITORY: repository } = env;
  const name = /^[^/]+\/([a-z0-9_.-]+)$/i.exec(repository || '')?.[1];
  if (!workspace || !temp || !name || name === '.' || name === '..' ||
      !path.isAbsolute(workspace) || !path.isAbsolute(temp) || /[\r\n]/.test(workspace) ||
      path.basename(temp) !== '_temp' ||
      !samePath(path.join(path.dirname(temp), name, name), workspace)) {
    throw new Error('Refusing cleanup outside the runner repository workspace');
  }
  return path.resolve(workspace);
}

function cleanWorkspace(env, registeredPath) {
  const workspace = workspacePath(env);
  if (!samePath(workspace, registeredPath)) throw new Error('The registered workspace changed');

  const root = fs.realpathSync(path.dirname(env.RUNNER_TEMP));
  const outer = path.dirname(workspace);
  for (const folder of [outer, workspace]) {
    const stat = fs.lstatSync(folder, { throwIfNoEntry: false });
    if (!stat) return;
    const expected = path.join(root, path.relative(path.dirname(env.RUNNER_TEMP), folder));
    if (!stat.isDirectory() || stat.isSymbolicLink() || !samePath(fs.realpathSync(folder), expected)) {
      throw new Error('Refusing cleanup through a replaced workspace directory');
    }
  }

  // Keep the directory itself available for the runner's remaining teardown.
  // rmSync unlinks symlinks within the checkout without following them.
  for (const entry of fs.readdirSync(workspace)) {
    fs.rmSync(path.join(workspace, entry), { recursive: true, force: true, maxRetries: 3 });
  }
}

const isRunnerHook = process.argv[2] === '--runner-hook';
if (require.main === module && (isRunnerHook || process.env.RUNNER_ENVIRONMENT === 'self-hosted')) {
  try {
    const registeredPath = isRunnerHook
      ? workspacePath(process.env)
      : process.env.STATE_cleanupWorkspace;
    if (!registeredPath) throw new Error('No registered workspace');
    cleanWorkspace(process.env, registeredPath);
    console.log('Runner repository workspace is empty.');
  } catch (error) {
    console.error(`Runner workspace cleanup failed: ${error.message}`);
    process.exitCode = 1;
  }
}

module.exports = { cleanWorkspace, workspacePath };
