const el = id => document.getElementById(id);
const Recognizer = window.SpeechRecognition || window.webkitSpeechRecognition;
const permissionDenied = '未获得麦克风权限。请检查浏览器或系统设置。';
const serviceUnavailable = '语音识别服务不可用。可输入文字或使用键盘听写。';
const noSpeech = '没有识别到文字，请重说或输入。';

function recognitionError(code, fallback = '语音识别中断。草稿保留，可修改后发送。') {
  switch (code) {
    case 'not-allowed':
    case 'NotAllowedError':
    case 'SecurityError':
      return permissionDenied;
    case 'service-not-allowed':
    case 'network':
    case 'language-not-supported':
      return serviceUnavailable;
    case 'no-speech':
      return noSpeech;
    default:
      return fallback;
  }
}

export function voice({editable, connected, save, redraw, error}) {
  let recorder = null;
  let consent = false;

  function update() {
    el('mic').disabled = !recorder && !editable();
    el('mic').setAttribute('aria-label', recorder ? '停止语音' : '语音');
    el('mic').setAttribute('aria-pressed', String(Boolean(recorder)));
    el('draft').readOnly = Boolean(recorder);
  }

  function startVoice() {
    if (el('consent').open) el('consent').close();
    if (!editable() || !connected() || !Recognizer || recorder) return;
    const start = el('draft').value;
    try {
      const active = new Recognizer();
      recorder = active;
      let recognized = false;
      active.lang = el('language').value;
      active.interimResults = false;
      active.onresult = event => {
        if (recorder !== active) return;
        const words = Array.from(event.results).filter(item => item.isFinal)
          .map(item => item[0].transcript.trim()).filter(Boolean).join(' ');
        if (words) {
          recognized = true;
          el('draft').value = [start, words].filter(Boolean).join(' ');
          save();
        }
      };
      active.onerror = event => {
        if (recorder !== active) return;
        recorder = null;
        error(recognitionError(event.error));
        redraw();
      };
      active.onend = () => {
        if (recorder !== active) return;
        recorder = null;
        if (!recognized) error(noSpeech);
        redraw();
      };
      error('');
      active.start();
    } catch (failure) {
      recorder = null;
      error(recognitionError(failure?.name, serviceUnavailable));
    }
    redraw();
  }

  el('mic').onclick = () => {
    if (recorder) recorder.stop();
    else if (!Recognizer || !connected() || !window.isSecureContext) {
      error('语音暂不可用，可用键盘听写。');
      el('draft').focus();
    } else if (consent) startVoice();
    else if (!el('consent').open) el('consent').showModal();
  };
  el('agree').onclick = () => { consent = true; startVoice(); };
  return {
    update,
    recording: () => Boolean(recorder),
    reset() {
      const active = recorder;
      recorder = null;
      active?.abort();
      if (el('consent').open) el('consent').close();
    },
  };
}
