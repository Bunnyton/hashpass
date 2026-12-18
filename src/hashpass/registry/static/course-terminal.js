(() => {
  const frame = document.querySelector('iframe');
  const panel = document.querySelector('.console');
  const result = document.querySelector('#result');
  const back = document.querySelector('#return');
  const status = document.querySelector('#state');
  const outcomes = {
    passed: ['✓', 'Задание зачтено', 'Пул подтвердил зачёт.'],
    unfinished: ['↩', 'Вы вышли до решения', 'Задание можно открыть снова со страницы курса.'],
    unconfirmed: ['…', 'Задание выполнено', 'Пул пока не подтвердил зачёт. Проверьте прогресс в курсе.'],
    unavailable: ['×', 'Задание недоступно', 'Проверьте доступность задания на странице курса.'],
    missing: ['!', 'Консоль недоступна', 'Сервер не нашёл ttyd. Сообщите администратору пула.'],
    startup: ['!', 'Консоль недоступна', 'Не удалось открыть веб-терминал. Сообщите администратору пула.'],
    error: ['!', 'Не удалось завершить попытку', 'Вернитесь в курс и откройте задание снова.']
  };
  function finish(outcome) {
    if (!result.hidden) return;
    const [icon, title, description] = outcomes[outcome];
    panel.dataset.state = outcome;
    status.textContent = ['missing', 'startup'].includes(outcome) ? 'Сеанс не начался' : 'Сеанс завершён';
    result.querySelector('.result-icon').textContent = icon;
    document.querySelector('#outcome').textContent = title;
    document.querySelector('#description').textContent = description;
    frame.hidden = true;
    document.querySelector('footer').hidden = true;
    result.hidden = false;
    back.focus();
  }
  function connect() {
    const doc = frame.contentDocument;
    if (!doc || doc.URL === 'about:blank') return;
    const title = doc.querySelector('title');
    if (!title) { finish(doc.body?.dataset.terminalError === 'missing' ? 'missing' : 'startup'); return; }
    // ttyd mirrors xterm's OSC 2 title, followed by its own process title.
    const marker = 'hashpass.' + frame.dataset.run + '.';
    function changed() {
      const current = title.textContent;
      if (!current.startsWith(marker)) return;
      const outcome = current.slice(marker.length).split(' ')[0];
      if (Object.hasOwn(outcomes, outcome)) finish(outcome);
    }
    const observer = new MutationObserver(changed);
    observer.observe(title, { childList: true, subtree: true, characterData: true });
    panel.dataset.state = 'active';
    status.textContent = 'Терминал задания';
    changed();
  }
  if (frame.contentDocument?.readyState === 'complete' && frame.contentDocument.URL !== 'about:blank') connect();
  else frame.addEventListener('load', connect, { once: true });
  back.addEventListener('click', event => {
    try {
      const course = window.opener;
      if (!course || course.closed || course.location.origin !== location.origin ||
          course.location.pathname !== new URL(back.href).pathname) return;
      event.preventDefault();
      if (panel.dataset.state === 'passed') course.location.reload();
      course.focus();
      window.close();
      if (!window.closed) location.replace(back.href);
    } catch { /* The course tab navigated away. Follow the ordinary link. */ }
  });
})();
