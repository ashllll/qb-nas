from __future__ import annotations

import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_tracker_settings_actions():
    """加载独立 static/tracker_ui.js 模块，验证声明式状态锁、MagnetTime 格式化、失败回读与错误上报。"""
    time_source = (ROOT / "static/time_format.js").read_text(encoding="utf-8")
    tracker_source = (ROOT / "static/tracker_ui.js").read_text(encoding="utf-8")
    script = r"""
const assert = require('node:assert/strict');
global.window = global;
"""
    checks = r"""
const makeNode = () => ({
  dataset: {},
  attrs: {},
  setAttribute(k, v) { this.attrs[k] = String(v); },
});
const nodes = Object.fromEntries(
  ['trackerEnabled', 'trackerStatus', 'trackerSource', 'refreshTrackersBtn', 'reloadTrackersBtn']
    .map(id => [id, makeNode()])
);
const doc = { getElementById: id => nodes[id] };
let authorized = true;
let readonly = false;
let reportedErrors = [];
let status = {
  enabled: true,
  count: 2,
  last_success: '2026-11-01T08:00:00+00:00',
  next_refresh: '2026-11-02T08:00:00+00:00',
  last_error: null,
  source: 'https://example.test',
};
let fail = false;
let loseWriteResponse = false;
let calls = [];
const apiClient = {
  fetch: async (url, options = {}) => {
    calls.push([url, options]);
    if (fail) throw new Error('offline');
    if (options.method === 'PUT') {
      status.enabled = JSON.parse(options.body).enabled;
      if (loseWriteResponse) throw new Error('response lost');
    }
    return status;
  },
};

const ctrl = window.MagnetTrackerUI.createTrackerController({
  document: doc,
  apiClient,
  ensureWriteAuth: async () => authorized,
  isReadOnly: () => readonly,
  reportError: (err, opts) => reportedErrors.push([err.message, opts.key]),
});

(async () => {
  await ctrl.load();
  assert.equal(nodes.trackerEnabled.checked, true);
  assert.equal(nodes.trackerEnabled.disabled, false);
  assert.equal(nodes.refreshTrackersBtn.disabled, false);
  assert.match(nodes.trackerStatus.textContent, /缓存 2 条/);
  assert.doesNotMatch(nodes.trackerStatus.textContent, /暂无/);

  // 只读态统一禁用切换与刷新按钮，但允许读取状态
  readonly = true;
  ctrl.syncControls();
  assert.equal(nodes.trackerEnabled.disabled, true);
  assert.equal(nodes.refreshTrackersBtn.disabled, true);
  assert.equal(nodes.reloadTrackersBtn.disabled, false);
  readonly = false;
  ctrl.syncControls();

  // 正常切换保存
  nodes.trackerEnabled.checked = false;
  await ctrl.save();
  assert.equal(status.enabled, false);
  assert.equal(calls.at(-1)[1].method, 'PUT');

  // 写响应丢失：上报错误并回读服务端真相
  loseWriteResponse = true;
  nodes.trackerEnabled.checked = true;
  await ctrl.save();
  assert.equal(status.enabled, true);
  assert.equal(nodes.trackerEnabled.checked, true);
  assert.equal(nodes.trackerEnabled.indeterminate, false);
  assert.equal(calls.at(-1)[0], '/api/trackers');
  assert.equal(calls.at(-1)[1].method, undefined);
  assert.match(nodes.trackerStatus.textContent, /已重新读取/);
  assert.ok(reportedErrors.some(([, k]) => k === 'tracker:save'));

  // 回读也失败：known=false，同时禁用开关与「立即刷新」（对齐 P2-9 契约），仅留「读取状态」
  loseWriteResponse = false;
  fail = true;
  nodes.trackerEnabled.checked = false;
  await ctrl.save();
  assert.equal(nodes.trackerEnabled.indeterminate, true);
  assert.equal(nodes.trackerEnabled.disabled, true);
  assert.equal(nodes.refreshTrackersBtn.disabled, true);
  assert.equal(nodes.reloadTrackersBtn.disabled, false);
  assert.match(nodes.trackerStatus.textContent, /当前状态未确认/);

  // 恢复网络后重新读取
  fail = false;
  await ctrl.load();
  assert.equal(nodes.trackerEnabled.checked, true);
  assert.equal(nodes.trackerEnabled.indeterminate, false);
  assert.equal(nodes.refreshTrackersBtn.disabled, false);

  // 未授权写操作被拦截并恢复勾选
  authorized = false;
  const before = calls.length;
  nodes.trackerEnabled.checked = false;
  await ctrl.save();
  assert.equal(nodes.trackerEnabled.checked, true);
  await ctrl.refresh();
  assert.equal(calls.length, before);

  // 立即刷新成功并验证 data-busy / aria-busy 复位
  authorized = true;
  status.last_error = '<script>bad</script>';
  await ctrl.refresh();
  assert.equal(calls.at(-1)[0], '/api/trackers/refresh');
  assert.equal(calls.at(-1)[1].method, 'POST');
  assert.match(nodes.trackerStatus.textContent, /更新提示/);
  assert.equal(nodes.refreshTrackersBtn.disabled, false);
  assert.equal(nodes.refreshTrackersBtn.dataset.busy, 'false');
  assert.equal(nodes.refreshTrackersBtn.attrs['aria-busy'], 'false');

  // 加载失败时 known=false：禁用开关与刷新按钮
  fail = true;
  await ctrl.load();
  assert.equal(nodes.trackerEnabled.disabled, true);
  assert.equal(nodes.refreshTrackersBtn.disabled, true);
  assert.equal(nodes.reloadTrackersBtn.disabled, false);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        ["node", "-e", script + time_source + "\n" + tracker_source + "\n" + checks],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
