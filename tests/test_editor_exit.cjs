const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const lines = fs.readFileSync(path.join(__dirname, '..', 'Math_Bank.py'), 'utf8').split('\n');
const selected = ['let lessonSaveQueue=', 'function saveNow()', 'window.mathbankPrepareExit='];
const code = selected.map(prefix => {
  const line = lines.find(value => value.startsWith(prefix));
  assert.ok(line, `Missing actual application function: ${prefix}`);
  return line.replace(/\{\{url_for\('lesson_save',lesson_id=lesson.id\)\|tojson\}\}/g, '"/lesson/save"');
}).join('\n');

function fixture() {
  const pending = [], sent = [];
  const context = vm.createContext({
    saveVersion: 0, saveTimer: 123, current: 'older text', flushes: 0,
    window: {},
    clearTimeout() {},
    setSaveState() {},
    lessonPayload() { return {content_latex: context.current}; },
    fetch(url, options) {
      sent.push(JSON.parse(options.body).content_latex);
      return new Promise(resolve => pending.push(resolve));
    },
  });
  context.window.flushBookPage = async () => { context.flushes++; return true; };
  vm.runInContext(code, context);
  return {context, pending, sent};
}

(async () => {
  const f = fixture();
  const earlier = vm.runInContext('saveNow()', f.context);
  await new Promise(setImmediate);
  assert.deepEqual(f.sent, ['older text']);
  f.context.current = 'latest text';
  const exit = f.context.window.mathbankPrepareExit();
  await new Promise(setImmediate);
  assert.deepEqual(f.sent, ['older text'], 'exit must wait for the in-flight save');
  assert.equal(f.context.flushes, 0);
  f.pending.shift()({ok: true});
  await earlier;
  await new Promise(setImmediate);
  assert.deepEqual(f.sent, ['older text', 'latest text']);
  assert.equal(f.context.flushes, 0, 'book-page flush must wait for the latest lesson');
  f.pending.shift()({ok: true});
  assert.equal(await exit, true);
  assert.equal(f.context.flushes, 1);
  assert.equal(f.context.saveTimer, null, 'exit must not send a late beforeunload save');

  const failed = fixture();
  const failedExit = failed.context.window.mathbankPrepareExit();
  await new Promise(setImmediate);
  failed.pending.shift()({ok: false});
  assert.equal(await failedExit, false, 'failed save must prevent exit');
  assert.equal(failed.context.flushes, 0);
  console.log('Editor save order and failed-save exit checks passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
