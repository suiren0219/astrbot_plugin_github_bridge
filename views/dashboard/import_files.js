export const IMPORT_FILE_LIMIT = 512 * 1024;

// 每一栏只接受当前 reader 的结果。先移除引用，再取消读取，避免旧回调改写新输入。
export function createImportFileReaders(form, onChange, FileReader = globalThis.FileReader) {
  const active = new Map();
  const resets = [];

  for (const type of ['sent', 'failed']) {
    const textarea = form.querySelector(`#import-${type}`);
    const input = form.querySelector(`#import-${type}-file`);
    const hint = form.querySelector(`#import-${type}-file-state`);
    const clear = form.querySelector(`[data-clear-import="${type}"]`);
    const defaultHint = hint.textContent;
    let fromFile = false;

    function reset() {
      const reader = active.get(type);
      active.delete(type);
      if (reader?.readyState === FileReader.LOADING) reader.abort();
      input.value = '';
      hint.textContent = defaultHint;
      clear.hidden = true;
      fromFile = false;
    }
    resets.push(reset);

    textarea.addEventListener('input', () => {
      reset();
      onChange();
    });
    clear.addEventListener('click', () => {
      reset();
      textarea.value = '';
      onChange();
    });
    input.addEventListener('change', () => {
      const file = input.files?.[0];
      if (!file) return;
      // 替换文件时移除旧文件内容，手动粘贴的文本则保留到新文件读取成功。
      if (fromFile) textarea.value = '';
      reset();
      if (file.size > IMPORT_FILE_LIMIT) {
        hint.textContent = '文件超过 512 KiB，未读取。';
        onChange();
        return;
      }

      const reader = new FileReader();
      active.set(type, reader);
      clear.hidden = false;
      hint.textContent = '正在读取本地文件…';
      onChange();

      function finish(success) {
        if (active.get(type) !== reader) return;
        active.delete(type);
        if (success) {
          textarea.value = reader.result;
          fromFile = true;
          hint.textContent = `已读取本地文件：${file.name}`;
        } else {
          clear.hidden = true;
          hint.textContent = '文件读取失败，请重新选择或粘贴内容。';
        }
        onChange();
      }
      reader.addEventListener('load', () => finish(true));
      reader.addEventListener('error', () => finish(false));
      reader.addEventListener('abort', () => finish(false));
      try {
        reader.readAsText(file);
      } catch {
        finish(false);
      }
    });
  }

  return {
    isReading: () => active.size > 0,
    reset: () => resets.forEach((reset) => reset()),
  };
}
