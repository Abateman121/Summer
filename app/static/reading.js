// Reading tab: search, AR level chips and the "by series" view. All
// filtering happens in the browser; the page already lists every book.
(function () {
  var shelf = document.getElementById("shelf");
  if (!shelf) return;
  var books = Array.prototype.slice.call(shelf.querySelectorAll(".book"));
  var seriesBox = document.getElementById("shelf-series");
  var search = document.getElementById("shelf-search");
  var count = document.getElementById("shelf-count");
  var none = document.getElementById("shelf-none");
  var level = "";
  var view = "covers";

  try {
    level = sessionStorage.getItem("shelf-level") || "";
    view = sessionStorage.getItem("shelf-view") || "covers";
  } catch (e) { /* storage may be unavailable */ }

  function save() {
    try {
      sessionStorage.setItem("shelf-level", level);
      sessionStorage.setItem("shelf-view", view);
    } catch (e) { /* ignore */ }
  }

  function matches(b) {
    var q = search.value.trim().toLowerCase();
    if (level && b.dataset.level !== level) return false;
    return !q || b.dataset.search.indexOf(q) !== -1;
  }

  function group(list) {
    // Series in alphabetical order, books by series number; books
    // without a series go last under "Other books".
    var groups = {};
    list.forEach(function (b) {
      var s = b.dataset.series || "";
      (groups[s] = groups[s] || []).push(b);
    });
    var names = Object.keys(groups).sort(function (a, b) {
      if (!a) return 1;
      if (!b) return -1;
      return a.localeCompare(b);
    });
    seriesBox.innerHTML = "";
    names.forEach(function (name) {
      var sec = document.createElement("section");
      sec.className = "series-group";
      var h = document.createElement("h2");
      h.className = "section-title";
      h.textContent = (name || "Other books") + " (" + groups[name].length + ")";
      var grid = document.createElement("div");
      grid.className = "shelf";
      groups[name]
        .sort(function (a, b) { return (parseFloat(a.dataset.sidx) || 0) - (parseFloat(b.dataset.sidx) || 0); })
        .forEach(function (b) { grid.appendChild(b); });
      sec.appendChild(h);
      sec.appendChild(grid);
      seriesBox.appendChild(sec);
    });
  }

  function update() {
    var shown = books.filter(matches);
    books.forEach(function (b) { b.hidden = shown.indexOf(b) === -1; });
    if (view === "series") {
      group(shown);
      shelf.hidden = true;
      seriesBox.hidden = false;
    } else {
      books.forEach(function (b) { shelf.appendChild(b); }); // back in title order
      seriesBox.hidden = true;
      shelf.hidden = false;
    }
    none.hidden = shown.length > 0;
    count.textContent = shown.length + (shown.length === 1 ? " book" : " books");
    document.querySelectorAll("[data-level]").forEach(function (c) {
      if (c.classList.contains("chip")) c.classList.toggle("selected", c.dataset.level === level);
    });
    document.querySelectorAll("[data-view]").forEach(function (c) {
      c.classList.toggle("selected", c.dataset.view === view);
    });
  }

  document.querySelectorAll(".chip[data-level]").forEach(function (c) {
    c.addEventListener("click", function () { level = c.dataset.level; save(); update(); });
  });
  document.querySelectorAll(".chip[data-view]").forEach(function (c) {
    c.addEventListener("click", function () { view = c.dataset.view; save(); update(); });
  });
  search.addEventListener("input", update);
  update();
})();
