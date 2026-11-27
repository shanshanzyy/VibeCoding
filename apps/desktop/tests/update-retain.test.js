'use strict';

/* M16 P4：失败回退的壳侧留存逻辑。
 *
 * 这里用**真实临时目录**（而不是假 fs）：搬文件、跨目录改名这些行为本身就是被测对象，
 * 用假 fs 只能验证「我们调了哪个方法」，验证不了「文件真的到了 previous/」。
 * spawn / app 仍然是假的 —— 测试绝不能真的拉起安装器。 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const { retainPreviousInstaller, findPreviousInstaller, applyStaging } = require('../src/update');

function tempDir() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'vibe-update-'));
}

function touch(dir, name) {
  fs.writeFileSync(path.join(dir, name), 'stub', 'utf8');
  return path.join(dir, name);
}

test('安装前把除目标之外的安装包移到 previous/', () => {
  const staging = tempDir();
  const previous = path.join(tempDir(), 'previous');
  touch(staging, 'VibeAgent-Setup-0.14.0.exe');
  const target = touch(staging, 'VibeAgent-Setup-0.15.0.exe');
  touch(staging, 'notes.txt');

  const kept = retainPreviousInstaller(target, previous);

  assert.deepEqual(kept.map((item) => path.basename(item)), ['VibeAgent-Setup-0.14.0.exe']);
  assert.ok(fs.existsSync(path.join(previous, 'VibeAgent-Setup-0.14.0.exe')));
  assert.ok(fs.existsSync(target), '本次要装的包必须留在 staging');
  assert.ok(fs.existsSync(path.join(staging, 'notes.txt')), '非安装包不动');
});

test('回退时取 previous/ 里版本号最大的安装包', () => {
  const dir = tempDir();
  touch(dir, 'VibeAgent-Setup-0.9.0.exe');
  touch(dir, 'VibeAgent-Setup-0.10.0.exe');
  touch(dir, 'readme.txt');

  assert.equal(path.basename(findPreviousInstaller(dir)), 'VibeAgent-Setup-0.10.0.exe');
});

test('previous/ 不存在时回退入口为空（不抛错）', () => {
  assert.equal(findPreviousInstaller(path.join(tempDir(), 'missing')), '');
  assert.equal(findPreviousInstaller(''), '');
});

test('applyStaging 先留存上一版，再写 marker、spawn、退出', () => {
  const staging = tempDir();
  const previous = path.join(tempDir(), 'previous');
  touch(staging, 'VibeAgent-Setup-0.14.0.exe');
  const target = touch(staging, 'VibeAgent-Setup-0.15.0.exe');
  const pending = path.join(tempDir(), 'pending.json');
  const calls = [];

  const result = applyStaging({
    stagingPath: target,
    pendingFile: pending,
    previousDir: previous,
    fromVersion: '0.14.0',
    toVersion: '0.15.0',
    app: { exit: (code) => calls.push(['exit', code]) },
    spawn: () => ({ unref: () => calls.push(['unref']) }),
  });

  assert.equal(result.ok, true, result.reason);
  assert.ok(fs.existsSync(path.join(previous, 'VibeAgent-Setup-0.14.0.exe')));
  assert.equal(JSON.parse(fs.readFileSync(pending, 'utf8')).toVersion, '0.15.0');
  assert.deepEqual(calls, [['unref'], ['exit', 0]]);
});
