// On a touchscreen the on-screen keyboard covers the bottom of the page.
// When a text field gets focus, bring it to the middle of what is still
// visible (the viewport tag also asks the browser to shrink the page above
// the keyboard, where it can: interactive-widget=resizes-content).
(() => {
  if (window.__kbdFit) return;
  window.__kbdFit = true;
  const touch = () => window.matchMedia && window.matchMedia("(pointer: coarse)").matches;
  const typing = (el) => el && (el.isContentEditable || el.tagName === "TEXTAREA" ||
    (el.tagName === "INPUT" && !/^(checkbox|radio|button|submit|reset|range|color|file|image)$/i.test(el.type || "")));
  const fit = (el) => { try { el.scrollIntoView({ block: "center", inline: "nearest" }); } catch (_) {} };
  document.addEventListener("focusin", (e) => {
    if (!touch() || !typing(e.target)) return;
    const el = e.target;
    setTimeout(() => fit(el), 350);                 // after the keyboard has opened
  }, true);
  // the keyboard opening shrinks the visual viewport: keep the field in view
  if (window.visualViewport) window.visualViewport.addEventListener("resize", () => {
    const el = document.activeElement;
    if (touch() && typing(el)) fit(el);
  });
})();
