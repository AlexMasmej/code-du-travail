(() => {
  const figure = document.querySelector('.binding');
  if (!figure) return;
  const film = figure.querySelector('video');
  const replay = figure.querySelector('button');
  const motion = matchMedia('(prefers-reduced-motion: reduce)');
  let visible = false;
  let blocked = false;

  function update() {
    if (motion.matches || document.hidden || !visible) {
      film.pause();
      if (motion.matches) {
        film.hidden = true;
        replay.hidden = true;
      }
      return;
    }
    if (film.error) return;
    if (film.ended || blocked) {
      film.hidden = !film.ended;
      replay.hidden = false;
      return;
    }
    if (!film.hasAttribute('src')) {
      film.poster = figure.querySelector('img').src;
      film.src = film.dataset.src;
    }
    film.hidden = false;
    film.play().catch(error => {
      if (error.name !== 'NotAllowedError') return;
      blocked = true;
      replay.setAttribute('aria-label', 'Lire l’animation');
      replay.title = 'Lire l’animation';
      replay.hidden = motion.matches;
    });
  }

  film.addEventListener('playing', () => {
    film.hidden = motion.matches;
    replay.hidden = true;
  });
  film.addEventListener('ended', () => {
    replay.setAttribute('aria-label', 'Revoir l’animation');
    replay.title = 'Revoir l’animation';
    replay.hidden = motion.matches;
  });
  film.addEventListener('error', () => {
    film.hidden = true;
    replay.hidden = true;
  });
  replay.addEventListener('click', () => {
    blocked = false;
    film.currentTime = 0;
    update();
  });
  motion.addEventListener('change', update);
  document.addEventListener('visibilitychange', update);
  if ('IntersectionObserver' in window) {
    const observer = new IntersectionObserver(([entry]) => {
      visible = entry.isIntersecting && entry.intersectionRatio >= 0.25;
      update();
    }, { threshold: [0, 0.25] });
    observer.observe(figure);
  } else {
    visible = true;
    update();
  }
})();
