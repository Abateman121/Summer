// Apply persisted dark mode synchronously before paint to avoid a white
// flash. Loaded in <head> without defer on purpose; the toggle is in app.js.
(function () {
  try {
    if (localStorage.getItem("summer-theme") === "dark") {
      document.documentElement.setAttribute("data-theme", "dark");
    }
  } catch (e) { /* localStorage may be unavailable */ }
})();
