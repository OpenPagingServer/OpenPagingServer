(() => {
  const progress = document.getElementById("ops-navigation-progress");
  const show = () => progress.classList.add("is-loading");
  const hide = () => progress.classList.remove("is-loading");

  window.addEventListener("pageshow", hide);

  if (window.navigation) {
    window.navigation.addEventListener("navigate", (event) => {
      if (event.defaultPrevented || event.hashChange || event.destination.sameDocument ||
          event.downloadRequest !== null || new URL(event.destination.url).origin !== location.origin) {
        return;
      }
      show();
      event.signal.addEventListener("abort", hide, {once: true});
    });
    return;
  }

  window.addEventListener("click", (event) => {
    if (event.defaultPrevented || event.button !== 0 || event.altKey || event.ctrlKey ||
        event.metaKey || event.shiftKey) return;
    const link = event.target.closest?.("a[href]");
    if (!link || link.hasAttribute("download") || (link.target && link.target !== "_self")) return;

    const destination = new URL(link.href, location.href);
    if (destination.origin !== location.origin) return;
    if (destination.hash && destination.pathname === location.pathname &&
        destination.search === location.search) return;

    show();
  });
})();
