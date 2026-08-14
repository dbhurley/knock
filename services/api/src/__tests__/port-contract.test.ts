import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

function read(relativeUrl: string): string {
  return readFileSync(new URL(relativeUrl, import.meta.url), 'utf8');
}

describe('production API port contract', () => {
  it('keeps the application, image, Compose service, and deploy probe on port 4000', () => {
    const app = read('../index.ts');
    const image = read('../../Dockerfile');
    const compose = read('../../../../docker-compose.yml');
    const deploy = read('../../../../.github/workflows/deploy.yml');

    assert.match(app, /process\.env\.PORT \?\? '4000'/, 'application default must be port 4000');
    assert.match(image, /^EXPOSE 4000$/m, 'image must expose port 4000');
    assert.match(image, /localhost:4000\/health/, 'image health check must probe port 4000');
    assert.match(compose, /^\s+PORT: \$\{PORT:-4000\}$/m, 'Compose must set PORT to 4000 by default');
    assert.match(compose, /^\s+- "127\.0\.0\.1:4000:4000"$/m, 'Compose must publish port 4000');
    assert.match(compose, /localhost:4000\/health/, 'Compose health check must probe port 4000');
    assert.match(deploy, /localhost:4000\/health/, 'deploy gate must probe port 4000');

    assert.doesNotMatch(compose, /API_PORT/, 'Compose must not use the ignored API_PORT variable');
    assert.doesNotMatch(image, /localhost:3000\/health|EXPOSE 3000/, 'image must not retain port 3000');
  });
});
