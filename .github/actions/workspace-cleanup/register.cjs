const { appendFileSync } = require('node:fs');
const { workspacePath } = require('./cleanup.cjs');

if (process.env.RUNNER_ENVIRONMENT === 'self-hosted') {
  const workspace = workspacePath(process.env);
  appendFileSync(process.env.GITHUB_STATE, `cleanupWorkspace=${workspace}\n`);
}
