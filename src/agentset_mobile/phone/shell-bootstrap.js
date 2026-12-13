__RELOAD_PROMPT__
if (location.pathname === '/reload') history.replaceState(null, '', '/');
window.addEventListener('error', event => {
  if (!event.target?.hasAttribute?.('data-shell-asset')) return;
  if (document.body) showShellReload();
  else document.addEventListener('DOMContentLoaded', showShellReload, {once: true});
}, true);
