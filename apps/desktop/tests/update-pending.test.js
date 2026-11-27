/* ===========================================================================
 * applyStaging / clearPending 的副作用与顺序（node:test，零第三方依赖）
 * ---------------------------------------------------------------------------
 * 注入假的 fs / spawn / app / backend：**不碰真实磁盘、不起真实进程、
 * 不退出任何东西**。这里断言的是 `src/update.js` 里那条顺序敏感的动作链：
 *
 *   写 pending.json → 停后端 → spawn 安装器 → app.exit(0)
 *
 * 顺序本身是产品约束（先写 marker 才能跨重启记账；Windows 上先停后端子进程
 * 才能让安装器覆盖 exe；最后必须立刻退出），所以用事件序列精确比对，
 * 而不是只断言「每个东西都被调过」。
 * =========================================================================== */

'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const { applyStaging, clearPending } = require('../src/update');

// 绝对路径 + 白名单文件名；用 path.sep 拼，Windows / POSIX 都成立。
const STAGING = path.resolve(path.sep, 'updates', 'VibeAgent-Setup-1.2.3.exe');
const PENDING = path.join(path.dirname(STAGING), 'pending.json');

/** 一个记录调用、可配置 stat 结果的假 fs。 */
function makeFs({ isFile = true, statThrows = false } = {}) {
  const calls = [];
  return {
    calls,
    statSync(target) {
      calls.push(['stat', target]);
      if (statThrows) throw new Error('ENOENT: no such file');
      return { isFile: () => isFile };
    },
    mkdirSync(target, options) {
      calls.push(['mkdir', target, options]);
    },
    writeFileSync(target, data, encoding) {
      calls.push(['write', target, data, encoding]);
    },
    unlinkSync(target) {
      calls.push(['unlink', target]);
    },
  };
}

test('applyStaging：写 pending → 停后端 → spawn 安装器 → app.exit(0)', () => {
  const events = [];
  const io = {
    statSync(target) {
      assert.equal(target, STAGING);
      return { isFile: () => true };
    },
    mkdirSync(target) {
      assert.equal(target, path.dirname(PENDING));
      events.push('mkdir');
    },
    writeFileSync(target, data) {
      assert.equal(target, PENDING);
      events.push('write');
      io.written = data;
    },
  };

  const spawned = [];
  const spawnImpl = (file, args, options) => {
    spawned.push({ file, args, options });
    events.push('spawn');
    return {
      unref() {
        events.push('unref');
      },
    };
  };
  const app = {
    exit(code) {
      events.push(`exit:${code}`);
    },
  };
  const backend = {
    stop() {
      events.push('stop');
    },
  };

  const result = applyStaging({
    stagingPath: STAGING,
    pendingFile: PENDING,
    fromVersion: '1.1.0',
    toVersion: '1.2.3',
    fs: io,
    spawn: spawnImpl,
    app,
    backend,
  });

  assert.deepEqual(events, ['mkdir', 'write', 'stop', 'spawn', 'unref', 'exit:0']);

  // pending.json 是跨重启唯一的记账凭据，字段必须齐。
  const pending = JSON.parse(io.written);
  assert.equal(pending.fromVersion, '1.1.0');
  assert.equal(pending.toVersion, '1.2.3');
  assert.equal(pending.stagingPath, STAGING);
  assert.equal(typeof pending.startedAt, 'string');
  assert.ok(!Number.isNaN(Date.parse(pending.startedAt)));

  assert.deepEqual(spawned, [
    {
      file: STAGING,
      args: ['/S'],
      options: { detached: true, stdio: 'ignore', windowsHide: true },
    },
  ]);

  assert.deepEqual(result, { ok: true, stagingPath: STAGING, version: '1.2.3' });
});

test('applyStaging：没给 toVersion 时从 staging 文件名推导', () => {
  const io = {
    statSync() {
      return { isFile: () => true };
    },
    mkdirSync() {},
    writeFileSync(target, data) {
      io.written = data;
    },
  };
  const events = [];

  const result = applyStaging({
    stagingPath: STAGING,
    pendingFile: PENDING,
    fromVersion: '1.1.0',
    fs: io,
    spawn() {
      events.push('spawn');
      return { unref() {} };
    },
    app: { exit: () => events.push('exit') },
    backend: { stop: () => events.push('stop') },
  });

  assert.equal(JSON.parse(io.written).toVersion, '1.2.3');
  assert.equal(result.version, '1.2.3');
  assert.equal(events.includes('exit'), true);
});

test('applyStaging：安装器路径非法 → 不写 pending、不停后端、不 spawn、不退出', () => {
  const cases = [
    // 相对路径
    { stagingPath: 'VibeAgent-Setup-1.2.3.exe' },
    // 文件名不在白名单里
    { stagingPath: path.resolve(path.sep, 'updates', 'evil.exe') },
    // 形态合法但本机不存在（statSync 抛错）
    { stagingPath: STAGING, statThrows: true },
    // 形态合法但指向目录
    { stagingPath: STAGING, isFile: false },
  ];

  for (const item of cases) {
    const io = makeFs({ isFile: item.isFile !== false, statThrows: Boolean(item.statThrows) });
    const events = [];

    const result = applyStaging({
      stagingPath: item.stagingPath,
      pendingFile: PENDING,
      fromVersion: '1.1.0',
      toVersion: '1.2.3',
      fs: io,
      spawn() {
        events.push('spawn');
        return { unref() {} };
      },
      app: { exit: () => events.push('exit') },
      backend: { stop: () => events.push('stop') },
    });

    assert.equal(result.ok, false, `应拒绝：${item.stagingPath}`);
    assert.ok(result.reason);

    // 只允许 statSync（形态校验）发生，任何副作用都不许有。
    assert.deepEqual(
      io.calls.filter(([name]) => name !== 'stat'),
      [],
      `不该写盘：${item.stagingPath}`
    );
    assert.deepEqual(events, [], `不该 spawn / stop / exit：${item.stagingPath}`);
  }
});

test('clearPending：删掉为 true；文件已不存在时不抛（重复调用幂等）', () => {
  const calls = [];
  let present = true;
  const io = {
    unlinkSync(target) {
      calls.push(target);
      if (!present) {
        const error = new Error('ENOENT: no such file');
        error.code = 'ENOENT';
        throw error;
      }
      present = false;
    },
  };

  assert.equal(clearPending(PENDING, { fs: io }), true);
  // 第二次：marker 已被清掉，仍不抛错（返回值只表示「这次有没有真删掉」）。
  assert.equal(clearPending(PENDING, { fs: io }), false);
  assert.deepEqual(calls, [PENDING, PENDING]);
});
