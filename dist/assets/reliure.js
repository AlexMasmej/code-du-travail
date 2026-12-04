(() => {
  const figure = document.querySelector('.binding');
  if (!figure) return;
  const film = figure.querySelector('video');
  const toggle = figure.querySelector('.binding-toggle');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  let inView = false;
  let pausedByUser = false;

  function showControl(paused) {
    toggle.toggleAttribute('data-paused', paused);
    const label = paused ? 'Lire l’animation' : 'Mettre l’animation en pause';
    toggle.setAttribute('aria-label', label);
    toggle.title = label;
    toggle.hidden = reduced.matches;
  }

  function update() {
    if (reduced.matches || document.hidden || !inView) {
      film.pause();
      if (reduced.matches) {
        film.hidden = true;
        toggle.hidden = true;
      }
      return;
    }
    if (film.error) return;
    if (pausedByUser) {
      film.pause();
      showControl(true);
      return;
    }
    if (!film.hasAttribute('src')) {
      film.poster = figure.querySelector('img').src;
      film.src = film.dataset.src;
    }
    film.hidden = false;
    film.play().catch(error => {
      if (error.name === 'NotAllowedError') {
        pausedByUser = true;
        showControl(true);
      }
    });
  }

  film.addEventListener('playing', () => showControl(false));
  film.addEventListener('error', () => {
    film.hidden = true;
    toggle.hidden = true;
  });
  toggle.addEventListener('click', () => {
    pausedByUser = !pausedByUser;
    update();
  });
  reduced.addEventListener('change', update);
  document.addEventListener('visibilitychange', update);
  if ('IntersectionObserver' in window) {
    new IntersectionObserver(([entry]) => {
      inView = entry.intersectionRatio >= 0.25;
      update();
    }, { threshold: [0, 0.25] }).observe(figure);
  } else {
    inView = true;
    update();
  }
})();
