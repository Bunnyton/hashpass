(() => {
  const expression = document.querySelector('.terminal-expression');
  if (!expression) return;

  const eyes = expression.querySelector('.face-eyes');
  const mouth = expression.querySelector('.face-mouth');
  const idle = eyes.textContent;
  const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
  const controls = 'a[href], button, input, select, textarea, summary, [role="button"], [role="switch"], [role="tab"]';
  let timer;

  function canAnimate() {
    return !document.hidden && !reducedMotion.matches;
  }

  function rest() {
    clearTimeout(timer);
    eyes.textContent = idle;
    mouth.textContent = '_';
    if (canAnimate()) timer = setTimeout(glance, 12000 + Math.random() * 12000);
  }

  function show(gaze, duration, next = rest, smile = '_') {
    clearTimeout(timer);
    eyes.textContent = gaze;
    mouth.textContent = smile;
    timer = setTimeout(next, duration);
  }

  function glance() {
    show('o   o  ', 350, () => show('  o   o', 400));
  }

  function greet() {
    if (canAnimate()) show(' ^   ^ ', 850, rest, 'w');
  }

  function wink(event) {
    if (!canAnimate() || event.pointerType === 'touch') return;
    const target = event.target.closest(controls);
    if (!target || target.matches(':disabled, [aria-disabled="true"]') || target.contains(event.relatedTarget)) return;
    show(' -   ^ ', 400);
  }

  document.addEventListener('pointerover', wink);
  document.addEventListener('focusin', event => {
    if (event.target.matches(':focus-visible')) wink(event);
  });
  document.addEventListener('visibilitychange', rest);
  reducedMotion.addEventListener('change', rest);
  window.addEventListener('pagehide', () => clearTimeout(timer));
  window.addEventListener('pageshow', event => {
    if (event.persisted) greet();
  });
  greet();
})();
