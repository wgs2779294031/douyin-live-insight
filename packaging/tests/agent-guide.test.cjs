'use strict';

// Run with Node only. No real browser, clipboard, child process or installation.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

const template = readFileSync(join(__dirname, '..', 'guide.template.html'), 'utf8');
const page = process.argv[2] ? readFileSync(process.argv[2], 'utf8') : template;
if (process.argv[2]) {
  const manifest = page.match(/const manifest = '([a-f0-9]{64})';/i);
  assert.ok(manifest, 'missing manifest digest');
  const normalize = text => text.replace(/^\uFEFF/, '').replace(/\r\n/g, '\n');
  assert.equal(normalize(page), normalize(template.replace('__BUNDLE_MANIFEST_SHA256__', manifest[1])));
}

function guide() {
  const nodes = new Map(), buttons = [], codes = [];
  const get = id => {
    assert.ok(nodes.has(id), id);
    return nodes.get(id);
  };
  for (const [tag] of page.matchAll(/<[a-z]+ [^>]*(?:\bid|data-copy)="[^"]+"[^>]*>/g)) {
    const attr = key => tag.match(new RegExp(' ' + key + '="([^"]*)"'))?.[1];
    const id = attr('id');
    const dataset = {copy: attr('data-copy'), template: attr('data-template')};
    const node = {dataset, textContent: '', disabled: tag.includes(' disabled'), value: '',
      addEventListener(event, callback) { this[event] = callback; }};
    if (id) {
      assert.ok(!nodes.has(id), id);
      nodes.set(id, node);
    }
    if (dataset.template) codes.push(node);
    if (dataset.copy) buttons.push(node);
  }
  for (const [, id, options] of page.matchAll(/<select id="([^"]+)">([\s\S]+?)<\/select>/g)) {
    get(id).options = Array.from(options.matchAll(/<option value="([^"]*)"/g), m => m[1]);
    get(id).value = get(id).options[0];
  }
  assert.equal(get('agent-access').value, '');
  assert.equal(get('agent-client').value, 'json');
  const clipboard = {async writeText(text) { this.text = text; }};
  const context = {navigator: {clipboard}, document: {
    getElementById: get,
    querySelectorAll: selector => ({'code[data-template]': codes, 'button[data-copy]': buttons})[selector],
  }};
  const scripts = Array.from(page.matchAll(/<script>([\s\S]*?)<\/script>/g));
  assert.equal(scripts.length, 1);
  vm.runInNewContext(scripts[0][1], context, {timeout: 2000});
  function change(id, value) {
    const node = get(id);
    node.value = value;
    if (node.options) node.change();
    else node.input();
  }
  async function copy(id) {
    const button = buttons.find(b => b.dataset.copy === id);
    assert.equal(button.disabled, false);
    clipboard.text = null;
    await button.click();
    assert.equal(clipboard.text, get(id).textContent);
    return clipboard.text;
  }
  return {get, change, copy, clipboard, context, codes};
}

test('both installation presets and PowerShell JSON alternatives remain independent', async () => {
  const {codes, change, copy} = guide();
  for (const [location, target] of [['d', "'D:\\LiveMonitor'"], ['local', "Join-Path $env:LOCALAPPDATA 'LiveMonitor'"]]) {
    change('location', location);
    change('agent-root', "E:\\Different 'path'");
    change('agent-access', 'mcp-manage');
    change('agent-client', 'codex');
    for (const code of codes) {
      assert.ok(code.textContent.startsWith('$target = ' + target + '\n'));
      assert.doesNotMatch(code.textContent, /undefined|Different/);
    }
    for (const [id, name, mode] of [['manage-code', 'live_monitor_manage', 'mcp-manage'], ['mcp-code', 'live_monitor', 'mcp']]) {
      assert.equal(await copy(id), '$target = ' + target + '\n$config = @{ mcpServers = @{ ' + name +
        " = @{ command = (Join-Path $target 'entry\\CustomerLauncher.exe'); args = @('" + mode +
        "', '--target', $target) } } }\n$config | ConvertTo-Json -Depth 5");
    }
  }
});

test('each profile generates matching client entries, probe and quoted local check', async () => {
  const {get, change, copy} = guide();
  const special = "E:\\A'B & (demo) $var; #";
  const paths = [
    ['D:\\LiveMonitor', 'D:\\LiveMonitor'],
    ['"C:\\我的 软件\\录音\\"', 'C:\\我的 软件\\录音'],
    ['"C:\\项目 空间\\entry\\CustomerLauncher.exe"', 'C:\\项目 空间'],
    ['D:/LiveMonitorAgent/', 'D:\\LiveMonitorAgent'],
    [special, special], ['c:\\new version\\🚀', 'c:\\new version\\🚀'],
  ];
  assert.deepEqual(get('agent-client').options, ['json', 'codex', 'vscode', 'fields']);
  assert.deepEqual(get('agent-access').options, ['', 'mcp', 'mcp-manage']);
  for (const [path, root] of paths) {
    change('agent-root', path);
    for (const [mode, key, tool, count] of [['mcp', 'live_monitor', 'materials_status', 4],
      ['mcp-manage', 'live_monitor_manage', 'application_status', 12]]) {
      change('agent-access', mode);
      const command = root + '\\entry\\CustomerLauncher.exe';
      const args = [mode, '--target', root];
      change('agent-client', 'json');
      assert.deepEqual(JSON.parse(await copy('agent-json')), {mcpServers: {[key]: {command, args}}});
      change('agent-client', 'vscode');
      assert.deepEqual(JSON.parse(await copy('agent-json')), {servers: {[key]: {type: 'stdio', command, args}}});
      change('agent-client', 'codex');
      const toml = (await copy('agent-json')).split('\n');
      assert.equal(toml.length, 3);
      assert.equal(toml[0], '[mcp_servers.' + key + ']');
      assert.equal(JSON.parse(toml[1].match(/^command = (.+)$/)[1]), command);
      assert.deepEqual(JSON.parse(toml[2].match(/^args = (.+)$/)[1]), args);
      change('agent-client', 'fields');
      assert.deepEqual((await copy('agent-json')).split('\n').map(line => line.split('：')[1]),
        [key, 'stdio', command, ...args]);
      assert.ok(get('agent-probe').textContent.includes(key + ' 的 ' + tool));
      const quoted = root.replace(/'/g, "''");
      assert.equal(await copy('agent-check'),
        "& '" + quoted + "\\entry\\CustomerLauncher.exe' mcp-check --target '" + quoted + "' --profile " + mode);
      assert.ok(get('agent-expected').textContent.includes('tool_count 为 ' + count + '，probe 为 ' + tool));
    }
  }
  change('agent-root', 'D:\\A’; $x; #');
  assert.equal(await copy('agent-check'), "& ('D:\\A' + [char]8217 + '; $x; #\\entry\\CustomerLauncher.exe')" +
    " mcp-check --target ('D:\\A' + [char]8217 + '; $x; #') --profile mcp-manage");
});

test('missing permission and invalid inputs clear both previews and disable copy', async () => {
  const {get, change, clipboard} = guide();
  async function blocked() {
    for (const button of [get('agent-copy'), get('agent-check-copy')]) {
      assert.equal(button.disabled, true);
      assert.equal(get(button.dataset.copy).textContent, '');
      await button.click();
      assert.equal(clipboard.text, undefined);
    }
    assert.equal(get('agent-expected').textContent, '');
  }
  change('agent-root', 'D:\\LiveMonitor');
  await blocked();
  change('agent-access', 'mcp');
  for (const value of ['', '\\\\server\\share', '..\\test', 'C:\\', 'C:\\abc\\..\\def', 'Z:\\broken"\\path',
    'D:\\some.exe', 'D:\\abc\\bad.', 'D:\\\\abc', 'file:///C:/fake', 'D:\\x:<value>', 'https://example.invalid',
    'C:\\x\nx', 'C:\\x\u2028x']) {
    change('agent-root', 'D:\\LiveMonitor');
    assert.ok(get('agent-check').textContent);
    change('agent-root', value);
    await blocked();
  }
  change('agent-root', 'D:\\LiveMonitor');
  change('agent-access', 'unknown');
  await blocked();
  change('agent-access', 'mcp');
  change('agent-client', '__proto__');
  await blocked();
});

test('stale clipboard promises cannot mark a new preview copied, and fallback selects the right text', async () => {
  const {get, change, context, clipboard} = guide();
  change('agent-root', 'D:\\LiveMonitor');
  change('agent-access', 'mcp');
  for (const button of [get('agent-copy'), get('agent-check-copy')]) {
    let release;
    clipboard.writeText = () => new Promise(resolve => { release = resolve; });
    const pending = button.click();
    change('agent-access', 'mcp-manage');
    release();
    await pending;
    assert.doesNotMatch(button.textContent, /已复制/);
    assert.match(get(button.dataset.copy).textContent, /mcp-manage/);
    change('agent-access', 'mcp');
  }
  context.navigator.clipboard = null;
  let selected;
  context.window = {getSelection: () => ({removeAllRanges() {}, addRange() {}})};
  context.document.createRange = () => ({selectNodeContents: code => { selected = code; }});
  context.document.execCommand = () => false;
  for (const button of [get('agent-copy'), get('agent-check-copy')]) {
    await button.click();
    assert.equal(selected, get(button.dataset.copy));
    assert.match(button.textContent, /Ctrl\+C/);
  }
});
