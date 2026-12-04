(() => {
  const film = document.querySelector('.binding video');
  if (!film) return;

  const picture = film.parentElement.querySelector('picture');
  const poster = picture.querySelector('source[media="(min-width: 721px)"]');
  const desktop = matchMedia('(min-width: 721px) and (prefers-reduced-motion: no-preference)');

  function useAnimatedImage() {
    if (!desktop.matches) return;
    film.hidden = true;
    poster.remove();
  }

  function update() {
    if (!desktop.matches) {
      film.pause();
      return;
    }
    if (film.hidden) return;
    if (film.networkState === HTMLMediaElement.NETWORK_NO_SOURCE) film.load();
    film.play().catch(error => {
      if (error.name !== 'AbortError') useAnimatedImage();
    });
  }

  film.addEventListener('error', useAnimatedImage);
  film.querySelector('source').addEventListener('error', useAnimatedImage);
  desktop.addEventListener('change', update);
  update();
})();
