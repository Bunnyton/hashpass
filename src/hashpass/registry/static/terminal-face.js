(() => {
  const expression = document.querySelector('.terminal-expression');
  if (!expression) return;

  const eyes = expression.querySelector('.face-eyes');
  const mouth = expression.querySelector('.face-mouth');
  const idle = eyes.textContent;
  const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
  const livelyUntil = performance.now() + 30000;
  let timer;

  function canAnimate() {
    return !document.hidden && !reducedMotion.matches;
  }

  function rest() {
    clearTimeout(timer);
    eyes.textContent = idle;
    mouth.textContent = '_';
    if (canAnimate()) {
      const minPause = performance.now() < livelyUntil ? 4000 : 12000;
      timer = setTimeout(animate, minPause * (1 + Math.random()));
    }
  }

  function show(gaze, duration, next = rest, smile = '_') {
    clearTimeout(timer);
    eyes.textContent = gaze;
    mouth.textContent = smile;
    timer = setTimeout(next, duration);
  }

  function animate() {
    const choice = Math.random();
    if (choice < 0.5) {
      show('o   o  ', 350, () => show('  o   o', 400));
    } else if (choice < 0.85) {
      show(' -   ^ ', 1200);
    } else {
      greet();
    }
  }

  function greet() {
    if (canAnimate()) show(' ^   ^ ', 1200, rest, 'w');
  }

  expression.closest('.terminal-face').addEventListener('pointerenter', event => {
    if (event.pointerType !== 'touch') greet();
  });
  document.addEventListener('visibilitychange', rest);
  reducedMotion.addEventListener('change', rest);
  window.addEventListener('pagehide', () => clearTimeout(timer));
  window.addEventListener('pageshow', event => {
    if (event.persisted) greet();
  });
  greet();
})();
