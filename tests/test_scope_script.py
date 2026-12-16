"""Execute the scope picker with a synthetic DOM and controlled network responses."""
import json
import shutil
import subprocess

import pytest

from jira_workbench.server import BOARD_SCOPE_SCRIPT, ROW_EDIT_SCROLL_SCRIPT


@pytest.mark.parametrize("mode", ["success", "failure", "network", "filtered", "sections", "config_filtered", "cookie_filtered"])
def test_scope_picker_pending_confirmation_and_recovery(mode: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for JavaScript UI regression tests")
    harness = r'''
const assert = require('node:assert/strict');
const mode = MODE;
let resolveFetch, rejectFetch, reloads = 0, requests = 0;
let navigationUrl = null;
let error = null;
const storage = new Map();
global.sessionStorage = {
  getItem(key) { return storage.get(key) || null; },
  setItem(key, value) { storage.set(key, value); },
  removeItem(key) { storage.delete(key); }
};
const content = {scrollTop: 500, scrollLeft: 25, clientHeight: 800, getBoundingClientRect() { return {top: 0}; }};
const table = {contains() { return true; }, getBoundingClientRect() { return {top: 400 - content.scrollTop}; }};
let label = 'Backlog';
const hidden = {value: 'active'};
const pills = {
  get textContent() { return label; },
  set textContent(value) { label = value; },
  cloneNode() { return {childNodes: [{textContent: label}]}; },
  replaceChildren(...nodes) { label = nodes.map(n => n.textContent).join(''); }
};
const form = {
  action: '/items/SAT-1/board-scope',
  querySelector(selector) {
    if (selector === '[data-scope-error]') return error;
    if (selector === 'input[name="return_to"]') {
      if (mode === 'config_filtered') return {value: '/?board=Team&board_scope=backlog&swimlane=component'};
      if (mode === 'cookie_filtered') return {value: '/?board=Team&board_scope=active&swimlane=component'};
      return null;
    }
    return hidden;
  },
  appendChild(value) { error = value; },
  elements: {namedItem() { return form.querySelector('input[name="return_to"]') || {value: location.href}; }}
};
const option = {dataset: {value: 'active'}, classList: {toggle(name, selected) { this.selected = selected; }}};
const container = {
  dataset: {}, current: '["active"]',
  closest() { return form; },
  querySelector() { return pills; },
  querySelectorAll() { return [option]; },
  setAttribute(name, value) { if (name === 'data-current') this.current = value; },
  removeAttribute() {}
};
global.FormData = class { constructor() { return [['target_scope', hidden.value]]; } };
global.location = {href: 'http://localhost/?board=Team&swimlane=component' + (mode === 'filtered' ? '&board_scope=backlog' : '')};
global.window = {location: {
  reload() { reloads++; navigationUrl = location.href; },
  assign(url) { reloads++; navigationUrl = url; }
}};
global.document = {
  createElement() { return {setAttribute() {}, textContent: ''}; },
  querySelector(selector) {
    if (selector === '.content') return content;
    return mode === 'sections' ? {} : null;
  },
  getElementById() { return table; },
  addEventListener() {}
};
global.fetch = (url, options) => {
  requests++;
  assert.equal(options.headers.Accept, 'application/json');
  assert.equal(options.body.get('target_scope'), 'active');
  return new Promise((resolve, reject) => { resolveFetch = resolve; rejectFetch = reject; });
};
(async () => {
  const pending = jiraWbScopeSelected(container, 'active', ['backlog']);
  assert.equal(label, 'Moving…');
  assert.equal(container.dataset.saving, '1');
  await jiraWbScopeSelected(container, 'active', ['backlog']);
  assert.equal(requests, 1);
  if (mode === 'network') rejectFetch(new Error('connection lost'));
  else resolveFetch({ok: true, json: async () => mode === 'failure'
    ? {ok: false, error: 'move rejected'} : {ok: true, scope: 'active'}});
  await pending;
  assert.equal(container.dataset.saving, undefined);
  if (mode === 'failure' || mode === 'network') {
    assert.equal(label, 'Backlog');
    assert.equal(hidden.value, 'backlog');
    assert.equal(container.current, '["backlog"]');
    assert.match(error.textContent, /Move not confirmed/);
    assert.equal(reloads, 0);
  } else {
    assert.equal(label, 'Active');
    assert.equal(hidden.value, 'active');
    assert.equal(container.current, '["active"]');
    assert.equal(option.classList.selected, true);
    assert.equal(error, null);
    assert.equal(reloads, ['filtered', 'sections', 'config_filtered', 'cookie_filtered'].includes(mode) ? 1 : 0);
    if (reloads) {
      assert.ok(storage.has('jiraWbRowEditScroll'));
      location.href = navigationUrl;
      content.scrollTop = 0;
      content.scrollLeft = 0;
      // Execute the actual page-load restore code after the confirmed move.
      eval(SCROLL_SCRIPT);
      assert.equal(content.scrollTop, 500);
      assert.equal(content.scrollLeft, 25);
      assert.equal(storage.has('jiraWbRowEditScroll'), false);
    }
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
    script = BOARD_SCOPE_SCRIPT.removeprefix("\n<script>\n").removesuffix("\n</script>\n")
    scroll_script = ROW_EDIT_SCROLL_SCRIPT.removeprefix("\n<script>\n").removesuffix("\n</script>\n")
    result = subprocess.run(
        [node], input=harness.replace("MODE", json.dumps(mode)).replace("SCROLL_SCRIPT", json.dumps(scroll_script)) + "\n" + script + "\n" + scroll_script,
        text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
