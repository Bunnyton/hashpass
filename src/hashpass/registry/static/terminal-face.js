(() => {
  const expression = document.querySelector('.terminal-expression');
  if (!expression) return;

  const eyes = expression.querySelector('.face-eyes');
  const mouth = expression.querySelector('.face-mouth');
  const idle = eyes.textContent;
  const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
  const controls = '.brand, a[href], button, input, select, textarea, summary, [role="button"], [role="switch"], [role="tab"]';
  let timer;
  let nextControlReaction = 0;
  let controlReactions = 0;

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
    if (canAnimate()) show(' ^   ^ ', 1200, rest, 'w');
  }

  function reactToControl(event) {
    if (!canAnimate() || event.pointerType === 'touch') return;
    const target = event.target.closest(controls);
    if (!target || target.matches(':disabled, [aria-disabled="true"]') || target.contains(event.relatedTarget)) return;
    if (target.contains(expression)) {
      greet();
      return;
    }
    const now = performance.now();
    if (now < nextControlReaction) return;
    nextControlReaction = now + 3000;
    controlReactions += 1;
    if (controlReactions % 4 === 0) greet();
    else show(' -   ^ ', 1200);
  }

  document.addEventListener('pointerover', reactToControl);
  document.addEventListener('focusin', event => {
    if (event.target.matches(':focus-visible')) reactToControl(event);
  });
  document.addEventListener('visibilitychange', rest);
  reducedMotion.addEventListener('change', rest);
  window.addEventListener('pagehide', () => clearTimeout(timer));
  window.addEventListener('pageshow', event => {
    if (event.persisted) greet();
  });
  greet();
})();
