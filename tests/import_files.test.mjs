import assert from 'node:assert/strict';
import test from 'node:test';
import { createImportFileReaders, IMPORT_FILE_LIMIT } from '../views/dashboard/import_files.js';

function setup() {
  const elements = new Map();
  const reads = [];
  const changes = [];
  function field(selector) {
    const el = Object.assign(new EventTarget(), { value: '', textContent: '默认提示', hidden: true });
    elements.set(selector, el);
    return el;
  }
  function column(type) {
    const text = field(`#import-${type}`);
    const file = field(`#import-${type}-file`);
    const hint = field(`#import-${type}-file-state`);
    const clear = field(`[data-clear-import="${type}"]`);
    function select(name, size = 10) {
      file.files = [{ name, size }];
      file.value = name;
      file.dispatchEvent(new Event('change'));
    }
    return { text, file, hint, clear, select };
  }
  class Reader extends EventTarget {
    static LOADING = 1;
    readAsText(file) {
      if (file.name === 'throws.json') throw new Error('read failed');
      this.readyState = Reader.LOADING;
      reads.push(this);
    }
    abort() {
      this.aborted = true;
      this.readyState = 2;
      this.dispatchEvent(new Event('abort'));
    }
    // 即使已取消也能手动触发迟到的回调，避免测试依赖实际文件读取速度。
    finish(value) {
      this.result = value;
      this.readyState = 2;
      this.dispatchEvent(new Event('load'));
    }
  }
  const sent = column('sent');
  const failed = column('failed');
  const form = { querySelector: (selector) => elements.get(selector) };
  const files = createImportFileReaders(form, () => changes.push(files.isReading()), Reader);
  return { files, sent, failed, reads, changes };
}

test('同一栏只采用最后一次选择，忽略旧的成功和失败回调', () => {
  const { sent, reads, changes } = setup();
  sent.select('old.json');
  sent.select('new.json');
  assert.equal(reads[0].aborted, true);
  reads[1].finish('{"new":1}');
  reads[0].finish('{"old":1}');
  reads[0].dispatchEvent(new Event('error'));
  assert.equal(sent.text.value, '{"new":1}');
  assert.match(sent.hint.textContent, /new\.json/);
  assert.deepEqual(changes, [true, true, false]);
});

test('两栏独立读取，最后一份结束才解除等待', () => {
  const { sent, failed, reads, changes } = setup();
  sent.select('sent.json');
  failed.select('failed.json');
  reads[1].finish('[]');
  reads[0].finish('{}');
  assert.equal(sent.text.value, '{}');
  assert.equal(failed.text.value, '[]');
  assert.deepEqual(changes, [true, true, true, false]);
});

test('粘贴和清除各自取消当前读取', () => {
  const { files, sent, failed, reads } = setup();
  sent.select('a.json');
  failed.select('b.json');
  sent.text.value = '{"manual":true}';
  sent.text.dispatchEvent(new Event('input'));
  assert.equal(files.isReading(), true);
  assert.equal(failed.clear.hidden, false);
  failed.clear.dispatchEvent(new Event('click'));
  reads[0].finish('{}');
  reads[1].finish('[1]');
  assert.equal(sent.text.value, '{"manual":true}');
  assert.equal(failed.text.value, '');
  assert.equal(files.isReading(), false);
  assert.equal(failed.clear.hidden, true);
  assert.equal(sent.hint.textContent, '默认提示');
});

test('重置后旧读取不会污染下一次导入', () => {
  const { files, sent, failed, reads } = setup();
  sent.select('old.json');
  failed.select('old-failed.json');
  files.reset();
  assert.ok(reads.every((r) => r.aborted));
  assert.equal(files.isReading(), false);
  sent.select('new.json');
  reads[0].finish('{"old":true}');
  reads[1].finish('[1]');
  assert.equal(files.isReading(), true);
  assert.equal(failed.text.value, '');
  reads[2].finish('{}');
  assert.equal(sent.text.value, '{}');
});

test('超限文件不会沿用旧文件内容，也不占用另一栏的额度', () => {
  const { sent, failed, reads, files } = setup();
  failed.select('old.json');
  reads[0].finish('[1]');
  failed.select('huge.json', 3 * 1024 * 1024);
  assert.equal(failed.text.value, '');
  assert.equal(failed.file.value, '');
  assert.match(failed.hint.textContent, /512 KiB/);
  assert.equal(files.isReading(), false);
  sent.select('ok.json', IMPORT_FILE_LIMIT);
  assert.equal(reads.length, 2);
  reads[1].finish('{}');
  assert.equal(sent.text.value, '{}');
});

test('同步异常、异步失败和中止后保留手动输入并可重选', () => {
  const { sent, files, reads } = setup();
  sent.text.value = '{}';
  sent.select('throws.json');
  assert.equal(files.isReading(), false);
  for (const event of ['error', 'abort']) {
    sent.select('retry.json');
    reads.at(-1).dispatchEvent(new Event(event));
    assert.equal(files.isReading(), false);
    assert.equal(sent.text.value, '{}');
    assert.match(sent.hint.textContent, /读取失败/);
  }
  sent.select('retry.json');
  reads.at(-1).finish('{"ok":true}');
  assert.equal(sent.text.value, '{"ok":true}');
});
