(() => {
  const expression = document.querySelector('.terminal-expression');
  if (!expression) return;

  const eyes = expression.querySelector('.face-eyes');
  const mouth = expression.querySelector('.face-mouth');
  const idle = eyes.textContent;
  const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
  const livelyUntil = performance.now() + 30000;
  const gestures = [
    () => show('o   o  ', 350, () => show('  o   o', 400)),
    () => show(' -   ^ ', 1200),
    greet,
    () => show(' O   O ', 1000, rest, 'o'),
    () => show(' -   O ', 1000),
    doubleBlink,
  ];
  let timer;

  function canAnimate() {
    return !document.hidden && !reducedMotion.matches;
  }

  function rest() {
    clearTimeout(timer);
    eyes.textContent = idle;
    mouth.textContent = '_';
    if (canAnimate()) {
      const pause = performance.now() < livelyUntil
        ? 4000 + Math.random() * 4000
        : 7000 + Math.random() * 3000;
      timer = setTimeout(animate, pause);
    }
  }

  function show(gaze, duration, next = rest, smile = '_') {
    clearTimeout(timer);
    eyes.textContent = gaze;
    mouth.textContent = smile;
    timer = setTimeout(next, duration);
  }

  function animate() {
    const gesture = gestures[Math.floor(Math.random() * gestures.length)];
    gesture();
  }

  function doubleBlink() {
    const blinkAgain = () => show(' -   - ', 160);
    show(' -   - ', 160, () => show(idle, 140, blinkAgain));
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
