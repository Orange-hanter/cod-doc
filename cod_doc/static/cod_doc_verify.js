// COR-047: клавиши экрана проверки. Сами действия — обычные ссылки и формы,
// без скрипта страница работает так же.
(function () {
  'use strict';
  const root = document.getElementById('verify');
  if (!root) return;

  // Физическая клавиша, а не буква: на русской раскладке KeyC печатает «с».
  const KEYS = {
    Digit1: '1', Digit2: '2', Digit3: '3', KeyC: 'C', KeyE: 'E',
    KeyB: 'B', KeyN: 'N', KeyA: 'A', KeyR: 'R', Escape: 'Esc',
  };
  const press = (key) => {
    const el = root.querySelector(`[data-key="${key}"]`);
    if (!el || el.disabled) return false;
    el.click();
    return true;
  };

  document.addEventListener('keydown', (ev) => {
    if (ev.defaultPrevented || ev.repeat || document.querySelector('dialog[open]')) return;
    const field = ev.target.closest('input, textarea, select, [contenteditable]');
    if (field) {
      if (!root.contains(field)) return;
      if (ev.key === 'Enter' && (ev.metaKey || ev.ctrlKey) && field.form) {
        ev.preventDefault();
        field.form.requestSubmit();
      } else if (ev.key === 'Escape' && press('Esc')) {
        ev.preventDefault();
      }
      return;
    }
    if (ev.metaKey || ev.ctrlKey || ev.altKey || ev.shiftKey) return;
    const key = KEYS[ev.code];
    if (key && press(key)) ev.preventDefault();
  });

  // Вторая отправка той же формы, пока страница не сменилась, ничего не даёт.
  root.addEventListener('submit', (ev) => {
    if (ev.target.dataset.sent) ev.preventDefault();
    ev.target.dataset.sent = '1';
  });
  window.addEventListener('pageshow', () => {
    root.querySelectorAll('form[data-sent]').forEach((f) => { delete f.dataset.sent; });
  });

  // На широком экране критерии открыты всегда: их заголовок там скрыт.
  const rail = root.querySelector('.l-verify-rail');
  const narrow = window.matchMedia('(max-width: 899px)');
  narrow.addEventListener('change', () => { if (rail) rail.open = !narrow.matches; });
})();
