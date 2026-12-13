function showShellReload() {
  if (document.getElementById('shellReload')) return;
  const dialog = document.createElement('dialog');
  dialog.id = 'shellReload';
  dialog.setAttribute('aria-label', '页面需要更新');
  const message = document.createElement('p');
  message.textContent = '页面资源不完整，请重新加载。';
  const reload = document.createElement('a');
  reload.href = '/reload';
  reload.textContent = '重新加载';
  dialog.append(message, reload);
  dialog.addEventListener('cancel', event => event.preventDefault());
  document.body.prepend(dialog);
  dialog.showModal();
}
