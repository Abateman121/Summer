// E-reader page, on top of epub.js (static/vendor). Taps and swipes land on
// a transparent layer above the book: Safari doesn't deliver touches from
// inside the script-less frame the book is shown in.
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var setup = JSON.parse($("er-setup").textContent);
  var status = $("er-status");
  var PAPERS = {
    light: { bg: "#f7f3e9", ink: "#2b2735" },
    sepia: { bg: "#efe0c2", ink: "#43331d" },
    night: { bg: "#14101d", ink: "#cfc8dd" }
  };

  function recall(key, fallback) {
    try { return localStorage.getItem("er-" + key) || fallback; } catch (e) { return fallback; }
  }
  function remember(key, value) {
    try { localStorage.setItem("er-" + key, value); } catch (e) { /* storage may be unavailable */ }
  }

  $("er-back").href = setup.back;

  // epub.js picks a parser by file extension and gives up on chapters without
  // one, or with a small markup mistake. Treat unknown files as chapters, and
  // read broken XHTML as plain HTML.
  function load(url, type) {
    return fetch(url, { credentials: "same-origin" }).then(function (r) {
      if (!r.ok) throw new Error(r.status + " " + url);
      if (type === "blob") return r.blob();
      if (type === "binary") return r.arrayBuffer();
      if (type === "json") return r.json();
      return r.text().then(function (text) {
        if (type === "text") return text;
        text = text.replace(/^﻿/, "");
        var name = url.split(/[?#]/)[0].split("/").pop();
        var ext = type || (name.lastIndexOf(".") > 0 ? name.split(".").pop().toLowerCase() : "");
        var xml = ext === "xml" || ext === "opf" || ext === "ncx";
        var parser = new DOMParser();
        var doc = parser.parseFromString(text, xml ? "application/xml" : "application/xhtml+xml");
        if (!xml && doc.getElementsByTagName("parsererror").length) doc = parser.parseFromString(text, "text/html");
        return doc;
      });
    });
  }

  // ---- the book ----------------------------------------------------------
  // A PDF is shown one page picture at a time, by a stand-in for the epub.js view.
  var book = setup.pages ? null : ePub(setup.files, { requestMethod: load });
  var view = book ? book.renderTo("er-view", {
    width: "100%", height: "100%", flow: "paginated", spread: "auto", minSpreadWidth: 900
  }) : pageView();

  function pageView() {
    var img = document.createElement("img"), at = 1, moved = function () {}, got = {};
    img.className = "er-pic";
    $("er-view").appendChild(img);
    function fetchPage(n) {
      if (n < 1 || n > setup.pages) return null;
      if (!got[n]) {
        got[n] = fetch(setup.page + n).then(function (r) {
          if (r.status === 403) location.reload();
          if (!r.ok) throw new Error("page " + n + ": " + r.status);
          return r.blob();
        }).then(function (b) { return URL.createObjectURL(b); });
        got[n].catch(function () { delete got[n]; });
      }
      return got[n];
    }
    function show(n) {
      at = Math.min(setup.pages, Math.max(1, n));
      var want = at;
      return fetchPage(want).then(function (url) {
        if (want !== at) return; // turned again meanwhile
        img.src = url;
        img.alt = "Page " + want;
        status.textContent = "";
        moved({ page: want });
        fetchPage(want + 1);
        fetchPage(want - 1);
        Object.keys(got).forEach(function (k) {
          if (Math.abs(k - want) < 4) return;
          got[k].then(URL.revokeObjectURL);
          delete got[k];
        });
      }).catch(function (e) {
        console.error(e);
        if (want === at) status.textContent = "This page didn't load. Tap to try again.";
        at = want > 1 ? want - 1 : 1;
      });
    }
    return {
      on: function (name, fn) { moved = fn; },
      display: function (place) { return show(parseInt(String(place || "").replace(/^page:/, ""), 10) || 1); },
      next: function () { if (at < setup.pages) show(at + 1); },
      prev: function () { if (at > 1) show(at - 1); },
      getContents: function () { return []; }
    };
  }
  var size = parseInt(recall("size", "110"), 10) || 110;
  var paper = PAPERS[recall("paper", "light")] ? recall("paper", "light") : "light";
  var here = null;
  var ready = false;
  var fixed = false; // fixed-page book (picture books): pages are shown as printed

  if (book) view.hooks.content.register(function (contents) {
    paint(contents);
    if (spotAt === contents.sectionIndex) highlight(contents.document, setup.find.text);
  });

  // ---- "See it in the book" ----------------------------------------------
  // The server says which chapter has the sentence. Compare letters and digits
  // only (like booksearch.plain) and mark the text it covers.
  var spotAt = -1;
  function plain(c) { return c.normalize("NFKD").toLowerCase().replace(/[^a-z0-9]/g, ""); }
  function highlight(doc, wanted) {
    var walk = doc.createTreeWalker(doc.body || doc.documentElement, NodeFilter.SHOW_TEXT), node;
    var text = "", from = []; // from[i] = where letter i of text came from
    while ((node = walk.nextNode())) {
      if (/^(script|style)$/i.test(node.parentNode.nodeName)) continue;
      for (var i = 0; i < node.data.length; i++) {
        var p = plain(node.data[i]);
        for (var k = 0; k < p.length; k++) from.push([node, i]);
        text += p;
      }
    }
    var at = text.indexOf(wanted);
    if (at < 0) return;
    var parts = [];
    for (var j = at; j < at + wanted.length; j++) {
      var last = parts[parts.length - 1];
      if (last && last.node === from[j][0]) last.end = from[j][1] + 1;
      else parts.push({ node: from[j][0], start: from[j][1], end: from[j][1] + 1 });
    }
    parts.forEach(function (part, n) {
      var range = doc.createRange(), mark = doc.createElement("mark");
      range.setStart(part.node, part.start);
      range.setEnd(part.node, part.end);
      if (!n) mark.id = "er-spot";
      mark.style.setProperty("background-color", "#ffe066", "important");
      mark.style.setProperty("color", "#2b2735", "important");
      range.surroundContents(mark);
    });
  }
  function showSpot() {
    var found = null;
    book.spine.each(function (s) { if (!found && setup.find.files.indexOf(fileOf(s)) >= 0) found = s; });
    if (!found) return view.display();
    spotAt = found.index;
    var target = found.href + (fixed ? "" : "#er-spot");
    return view.display(target).then(function () {
      // The book's own fonts can move the text after the page is laid out.
      return Promise.all(view.getContents().map(function (c) { return c.document.fonts && c.document.fonts.ready; }));
    }).then(function () { return view.display(target); });
  }

  // One <style> per chapter for paper color, picture size and text size.
  function paint(contents) {
    if (fixed) return;
    var doc = contents.document;
    var el = doc.getElementById("er-style");
    if (!el) {
      el = doc.createElement("style");
      el.id = "er-style";
      (doc.head || doc.documentElement).appendChild(el);
    }
    var p = PAPERS[paper];
    var css = "html{background:" + p.bg + "!important;-webkit-text-size-adjust:none}" +
      "body{background:" + p.bg + "!important;color:" + p.ink + "!important}" +
      "img,svg{max-width:100%!important;max-height:95vh!important;object-fit:contain}";
    if (paper !== "light") css += "body *:not(img):not(svg):not(svg *){color:inherit!important;background-color:transparent!important}";
    el.textContent = css;
  }

  function look() {
    document.body.dataset.paper = paper;
    document.querySelector('meta[name="theme-color"]').content = PAPERS[paper].bg;
    $("er-size").textContent = size + "%";
    document.querySelectorAll("[data-paper-pick]").forEach(function (b) {
      b.classList.toggle("selected", b.dataset.paperPick === paper);
    });
    view.getContents().forEach(paint);
  }

  function resize(step) {
    size = Math.min(220, Math.max(70, size + step));
    remember("size", size);
    var at = here;
    view.themes.fontSize(size + "%");
    look();
    if (at) view.display(at);
  }

  // epub.js puts a fixed page at the left edge; move a single one to the middle.
  function center() {
    var el = $("er-view"), frames = el.querySelectorAll("iframe");
    var shift = 0;
    if (frames.length === 1 && frames[0].contentDocument) {
      var page = frames[0].contentDocument.body.getBoundingClientRect();
      shift = Math.max(0, (el.offsetWidth - page.width) / 2 - page.left);
    }
    el.style.transform = shift ? "translateX(" + shift + "px)" : "";
  }

  // ---- progress ----------------------------------------------------------
  // Chapters are weighed by their size in the EPUB: exact enough for a
  // percentage, without loading the whole book.
  var weights = [], total = 0;
  function fileOf(s) {
    var name = s.url.slice(s.url.indexOf(setup.files) + setup.files.length);
    try { return decodeURIComponent(name); } catch (e) { return name; }
  }
  function weigh() {
    book.spine.each(function (s) {
      var w = setup.sizes[fileOf(s)] || 1;
      weights[s.index] = w;
      total += w;
    });
  }
  function percentAt(loc) {
    if (loc.atEnd) return 100;
    var before = 0;
    for (var i = 0; i < loc.start.index; i++) before += weights[i] || 0;
    var d = loc.start.displayed;
    var part = d.total ? (d.page - 1) / d.total : 0;
    return Math.min(99.9, 100 * (before + part * (weights[loc.start.index] || 0)) / (total || 1));
  }

  var saveTimer = null, unsaved = null;
  function save(leaving) {
    clearTimeout(saveTimer);
    if (!setup.save || !unsaved) return;
    var body = JSON.stringify(unsaved);
    unsaved = null;
    fetch(setup.save, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: body, keepalive: !!leaving
    }).then(function (r) {
      // Signed out, or the quiz on this book was started: the server decides where to go.
      if (r.status === 403) { ready = false; location.reload(); }
    }).catch(function () { /* offline for a moment; the next page saves again */ });
  }

  view.on("relocated", function (loc) {
    if (!ready) return;
    here = loc.page ? "page:" + loc.page : loc.start.cfi;
    if (fixed && book) center();
    var pct = loc.page ? 100 * loc.page / setup.pages : percentAt(loc);
    $("er-percent").textContent = Math.round(pct) + "%";
    var ch = loc.page ? "Page " + loc.page + " of " + setup.pages : chapterFor(loc.start.href);
    $("er-chapter").textContent = ch ? ch + " ·" : "";
    if ($("er-quiz")) $("er-quiz").hidden = pct < 97;
    unsaved = { cfi: here, percent: Math.round(pct * 10) / 10 };
    clearTimeout(saveTimer);
    saveTimer = setTimeout(save, 800);
  });
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "hidden") save(true);
    else if (setup.save && here) { unsaved = unsaved || { cfi: here, percent: parseFloat($("er-percent").textContent) || 0 }; save(); }
  });
  window.addEventListener("pagehide", function () { save(true); });

  // ---- chapters ----------------------------------------------------------
  var chapters = [];
  function chapterFor(href) {
    var name = "";
    chapters.forEach(function (c) { if (c.file === href) name = name || c.label; });
    return name;
  }
  function fillToc(items, list) {
    items.forEach(function (it) {
      var label = (it.label || "").trim();
      chapters.push({ file: (it.href || "").split("#")[0], label: label });
      var li = document.createElement("li");
      var b = document.createElement("button");
      b.type = "button";
      b.className = "er-btn";
      b.textContent = label || "…";
      b.addEventListener("click", function () { closePanels(); go(it.href); });
      li.appendChild(b);
      if (it.subitems && it.subitems.length) {
        var ul = document.createElement("ul");
        fillToc(it.subitems, ul);
        li.appendChild(ul);
      }
      list.appendChild(li);
    });
  }
  function go(target) {
    view.display(target).catch(function () {
      // Some books list chapters relative to the contents file: match the name.
      var file = target.split("#")[0].split("/").pop();
      var found = null;
      book.spine.each(function (s) { if (!found && s.href.split("/").pop() === file) found = s; });
      if (found) view.display(found.href);
    });
  }

  // ---- turning pages -----------------------------------------------------
  function next() { closePanels(); if (ready) view.next(); }
  function prev() { closePanels(); if (ready) view.prev(); }
  $("er-next").addEventListener("click", next);
  $("er-prev").addEventListener("click", prev);
  document.addEventListener("keydown", function (e) {
    if (e.key === "ArrowRight" || e.key === "PageDown") next();
    else if (e.key === "ArrowLeft" || e.key === "PageUp") prev();
    else if (e.key === "Escape") closePanels();
  });

  // A tap on a link in the book follows it (contents pages, "turn to page 12").
  function linkAt(x, y) {
    var frames = $("er-view").querySelectorAll("iframe");
    for (var i = 0; i < frames.length; i++) {
      var r = frames[i].getBoundingClientRect();
      if (x < r.left || x > r.right || y < r.top || y > r.bottom || !frames[i].contentDocument) continue;
      var scale = r.width / (frames[i].offsetWidth || r.width);
      var el = frames[i].contentDocument.elementFromPoint((x - r.left) / scale, (y - r.top) / scale);
      var a = el && el.closest && el.closest("a[href]");
      if (a && a.onclick) return a;
    }
    return null;
  }
  var touch = $("er-touch"), down = null;
  // Pages shown as printed can be pinched bigger. While zoomed in, one finger
  // moves around the page instead of turning it.
  function zoomed() { return window.visualViewport && window.visualViewport.scale > 1.05; }
  if (window.visualViewport) {
    window.visualViewport.addEventListener("resize", function () {
      touch.style.touchAction = zoomed() ? "auto" : (fixed ? "pinch-zoom" : "none");
    });
  }
  touch.addEventListener("pointerdown", function (e) { down = e.isPrimary ? { x: e.clientX, y: e.clientY } : null; });
  touch.addEventListener("pointercancel", function () { down = null; });
  touch.addEventListener("pointerup", function (e) {
    if (!down || zoomed()) return;
    var dx = e.clientX - down.x, dy = e.clientY - down.y;
    down = null;
    if (Math.abs(dx) > 40 && Math.abs(dx) > Math.abs(dy)) { if (dx < 0) next(); else prev(); return; }
    if (Math.abs(dx) > 12 || Math.abs(dy) > 12) return;
    if (closePanels()) return;
    var a = linkAt(e.clientX, e.clientY);
    if (a) { a.onclick(); return; }
    if (e.clientX < window.innerWidth * 0.33) prev(); else next();
  });

  // Mouse wheel: down = next page. One page per notch; a touchpad swipe, which
  // sends a long stream of small steps, turns one page until it goes quiet.
  var wheelLast = 0, wheelTurned = 0, wheelSum = 0;
  touch.addEventListener("wheel", function (e) {
    if (e.ctrlKey || zoomed()) return; // zooming
    e.preventDefault();
    var by = Math.abs(e.deltaY) >= Math.abs(e.deltaX) ? e.deltaY : e.deltaX;
    var notch = e.deltaMode !== 0 || Math.abs(by) >= 80;
    var now = Date.now();
    if (now - wheelLast > 200) wheelSum = 0;
    wheelLast = now;
    if (wheelSum === null) { // already turned during this swipe
      if (!notch || now - wheelTurned < 250) return;
      wheelSum = 0;
    }
    wheelSum += by;
    if (!notch && Math.abs(wheelSum) < 30) return;
    closePanels();
    if (wheelSum > 0) next(); else prev();
    wheelSum = null;
    wheelTurned = now;
  }, { passive: false });

  // ---- panels ------------------------------------------------------------
  function closePanels() {
    var open = false;
    [["er-toc", "er-toc-btn"], ["er-look", "er-look-btn"]].forEach(function (p) {
      if (!$(p[0]).hidden) open = true;
      $(p[0]).hidden = true;
      $(p[1]).setAttribute("aria-expanded", "false");
    });
    return open;
  }
  function toggle(panel, button) {
    $(button).addEventListener("click", function () {
      var show = $(panel).hidden;
      closePanels();
      $(panel).hidden = !show;
      $(button).setAttribute("aria-expanded", String(show));
    });
  }
  toggle("er-toc", "er-toc-btn");
  toggle("er-look", "er-look-btn");
  $("er-bigger").addEventListener("click", function () { resize(10); });
  $("er-smaller").addEventListener("click", function () { resize(-10); });
  document.querySelectorAll("[data-paper-pick]").forEach(function (b) {
    b.addEventListener("click", function () { paper = b.dataset.paperPick; remember("paper", paper); look(); });
  });

  // ---- open --------------------------------------------------------------
  function failed(e) {
    console.error(e);
    status.textContent = "This book won't open. Tell a parent.";
  }
  function fixedPages() {
    fixed = true;
    $("er-size-row").hidden = true;
    touch.style.touchAction = "pinch-zoom";
  }
  if (!book) {
    fixedPages();
    look();
    ready = true;
    view.display(setup.place);
    return;
  }
  book.on("openFailed", failed);
  book.loaded.navigation.then(function (nav) {
    fillToc(nav.toc || [], $("er-toc").querySelector("ul"));
    if (!chapters.length) $("er-toc-btn").hidden = true;
  }).catch(function () { $("er-toc-btn").hidden = true; });
  book.ready.then(function () {
    if (book.packaging.metadata.layout === "pre-paginated") fixedPages();
    else view.themes.fontSize(size + "%");
    look();
    weigh();
    ready = true;
    if (setup.find) return showSpot();
    return setup.place
      ? view.display(setup.place).catch(function () { return view.display(); })
      : view.display();
  }).then(function () { status.textContent = ""; }).catch(failed);
})();
