from __future__ import annotations

import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_tracker_settings_actions():
    """执行真实前端函数，验证设置/刷新状态及失败回退（不替代浏览器验收）。"""
    source = (ROOT / "static/app.js").read_text()
    functions = source[
        source.index("function renderTrackerSettings") : source.index("async function saveConfig")
    ]
    script = r"""
const assert = require('node:assert/strict');
const nodes = Object.fromEntries(['trackerEnabled', 'trackerStatus', 'trackerSource', 'refreshTrackersBtn', 'reloadTrackersBtn'].map(id => [id, {}]));
const document = {getElementById: id => nodes[id]};
let authorized = true;
const ensureWriteAuth = async () => authorized;
const setButtonBusy = (button, busy) => {button.disabled = busy};
let status = {enabled:true,count:2,last_success:null,next_refresh:null,last_error:null,source:'https://example.test'};
let fail = false;
let loseWriteResponse = false;
let calls = [];
const apiClient = {fetch: async (url, options={}) => {
  calls.push([url,options]);
  if(fail) throw new Error('offline');
  if(options.method === 'PUT') {
    status.enabled = JSON.parse(options.body).enabled;
    if (loseWriteResponse) throw new Error('response lost');
  }
  return status;
}};
"""
    checks = r"""
(async () => {
  await loadTrackerSettings();
  assert.equal(nodes.trackerEnabled.checked, true);
  assert.equal(nodes.trackerEnabled.disabled, false);
  assert.match(nodes.trackerStatus.textContent, /缓存 2 条/);
  nodes.trackerEnabled.checked = false;
  await saveTrackerSettings();
  assert.equal(status.enabled, false);
  assert.equal(calls.at(-1)[1].method, 'PUT');
  loseWriteResponse = true;
  nodes.trackerEnabled.checked = true;
  await saveTrackerSettings();
  assert.equal(status.enabled, true);
  assert.equal(nodes.trackerEnabled.checked, true);
  assert.equal(nodes.trackerEnabled.indeterminate, false);
  assert.equal(calls.at(-1)[0], '/api/trackers');
  assert.equal(calls.at(-1)[1].method, undefined);
  assert.match(nodes.trackerStatus.textContent, /已重新读取/);
  loseWriteResponse = false;
  fail = true;
  nodes.trackerEnabled.checked = false;
  await saveTrackerSettings();
  assert.equal(nodes.trackerEnabled.indeterminate, true);
  assert.equal(nodes.trackerEnabled.disabled, true);
  assert.equal(nodes.reloadTrackersBtn.disabled, false);
  assert.match(nodes.trackerStatus.textContent, /当前状态未确认/);
  fail = false;
  await loadTrackerSettings();
  assert.equal(nodes.trackerEnabled.checked, true);
  assert.equal(nodes.trackerEnabled.indeterminate, false);
  authorized = false;
  const before = calls.length;
  nodes.trackerEnabled.checked = false;
  await saveTrackerSettings();
  assert.equal(nodes.trackerEnabled.checked, true);
  await refreshTrackers();
  assert.equal(calls.length, before);
  authorized = true;
  status.last_error = '<script>bad</script>';
  await refreshTrackers();
  assert.equal(calls.at(-1)[0], '/api/trackers/refresh');
  assert.equal(calls.at(-1)[1].method, 'POST');
  assert.match(nodes.trackerStatus.textContent, /更新提示/);
  assert.equal(nodes.refreshTrackersBtn.disabled, false);
  fail = true;
  await loadTrackerSettings();
  assert.equal(nodes.trackerEnabled.disabled, true);
  assert.equal(nodes.refreshTrackersBtn.disabled, false);
})().catch(error => {console.error(error); process.exitCode=1});
"""
    result = subprocess.run(
        ["node", "-e", script + functions + checks], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
