// Choremeleon — small client-side helpers.
//
// We intentionally keep this minimal: no framework, no build step. The app
// works without JS; this is just progressive enhancement.

(function () {
  "use strict";

  // Auto-dismiss flash messages after a few seconds.
  document.addEventListener("DOMContentLoaded", function () {
    var flashes = document.querySelectorAll(".flash");
    flashes.forEach(function (el) {
      setTimeout(function () {
        el.style.transition = "opacity 0.4s, max-height 0.4s";
        el.style.opacity = "0";
        el.style.maxHeight = "0";
        el.style.padding = "0";
        el.style.margin = "0";
        el.style.border = "0";
        setTimeout(function () { el.remove(); }, 500);
      }, 5000);
    });
  });

  // Sanitize form submits on PIN field: only allow digits.
  var pinInput = document.getElementById("pin");
  if (pinInput) {
    pinInput.addEventListener("input", function () {
      this.value = this.value.replace(/\D/g, "").slice(0, 12);
    });
  }

  // Sanitize kid PIN fields (rq-pin, rr-pin, rd-pin in submission
  // forms; k-pin, kp-pin-* in the parent manage-kids form): only allow digits.
  document.querySelectorAll('input[name="kid_pin"], input[name="pin"]').forEach(function (input) {
    input.setAttribute("inputmode", "numeric");
    input.setAttribute("pattern", "[0-9]*");
    input.addEventListener("input", function () {
      this.value = this.value.replace(/\D/g, "").slice(0, 12);
    });
  });

  // Dark mode toggle. theme.js applies the persisted theme
  // synchronously before paint; here we handle the click and persist.
  var themeBtn = document.querySelector(".theme-toggle");
  if (themeBtn) {
    themeBtn.addEventListener("click", function () {
      var isDark = document.documentElement.getAttribute("data-theme") === "dark";
      if (isDark) {
        document.documentElement.removeAttribute("data-theme");
        try { localStorage.setItem("summer-theme", "light"); } catch (e) {}
      } else {
        document.documentElement.setAttribute("data-theme", "dark");
        try { localStorage.setItem("summer-theme", "dark"); } catch (e) {}
      }
    });
  }

  // Emoji picker for forms that declare [data-emoji-form]. Each form has a
  // hidden input (the form declares which via [data-emoji-target="<name>"],
  // defaulting to "avatar_emoji" for the kid form) and a grid of buttons;
  // clicking a button sets the hidden input and marks the button selected.
  document.querySelectorAll("[data-emoji-form]").forEach(function (form) {
    var targetName = form.getAttribute("data-emoji-target") || "avatar_emoji";
    var hidden = form.querySelector('input[name="' + targetName + '"]');
    if (!hidden) return;
    var buttons = form.querySelectorAll(".emoji-option");

    function setSelected(emoji) {
      buttons.forEach(function (btn) {
        var match = btn.getAttribute("data-emoji") === emoji;
        btn.classList.toggle("selected", match);
        btn.setAttribute("aria-checked", match ? "true" : "false");
      });
    }

    // If the hidden input already has a value (e.g. editing an existing
    // record), highlight the matching button so the picker shows the
    // current selection.
    if (hidden.value) setSelected(hidden.value);

    buttons.forEach(function (btn) {
      btn.addEventListener("click", function () {
        var emoji = btn.getAttribute("data-emoji");
        hidden.value = emoji;
        setSelected(emoji);
      });
    });
  });

  // Confirm-before-delete. The inline onsubmit="return confirm(...)" pattern
  // is unreliable on some mobile browsers (notably Brave on iOS/Android) when
  // the form is nested inside a <details> element. Using a real submit event
  // listener with preventDefault() is much more robust across browsers.
  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.addEventListener("submit", function (e) {
      if (!window.confirm(form.getAttribute("data-confirm"))) {
        e.preventDefault();
      }
    });
  });

  // Small page actions. The Content-Security-Policy blocks inline handlers
  // (onclick="..."), so templates mark elements with data attributes instead.
  document.querySelectorAll("[data-print]").forEach(function (btn) {
    btn.addEventListener("click", function () { window.print(); });
  });
  document.querySelectorAll("[data-select-all]").forEach(function (input) {
    input.addEventListener("click", function () { input.select(); });
  });
  document.querySelectorAll("[data-autosubmit]").forEach(function (field) {
    field.addEventListener("change", function () { field.form.submit(); });
  });

  // Quiz answers: one tap only. A double tap would otherwise land on the
  // next question.
  document.querySelectorAll("form[data-once]").forEach(function (f) {
    f.addEventListener("submit", function () {
      setTimeout(function () {
        f.querySelectorAll("button").forEach(function (b) { b.disabled = true; });
      }, 0);
    });
  });

  // Quiz start page: show the points for the kid being picked (their
  // multiplier and level).
  var pointsBadge = document.getElementById("points-badge");
  var readers = document.querySelectorAll(".reader-option[data-points]");
  if (pointsBadge && readers.length) {
    var showPoints = function () {
      readers.forEach(function (o) {
        if (o.querySelector("input").checked) pointsBadge.textContent = o.dataset.points;
      });
    };
    readers.forEach(function (o) { o.querySelector("input").addEventListener("change", showPoints); });
    showPoints();
  }

  // Copy buttons: <button data-copy-target="input-id">. navigator.clipboard
  // only exists on https/localhost, and Choremeleon is often opened over plain
  // http on the LAN, so fall back to execCommand("copy") on the selected
  // field. Only claim success when a copy actually happened.
  document.querySelectorAll("[data-copy-target]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var input = document.getElementById(btn.getAttribute("data-copy-target"));
      if (!input) return;
      input.focus();
      input.select();
      input.setSelectionRange(0, input.value.length);
      var done = function (ok) {
        btn.textContent = ok ? "✅ Copied" : "Selected: press Ctrl+C (⌘C on Mac)";
      };
      var fallback = function () {
        var ok = false;
        try { ok = document.execCommand("copy"); } catch (err) { ok = false; }
        done(ok);
      };
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(input.value).then(function () { done(true); }, fallback);
      } else {
        fallback();
      }
    });
  });
})();

// Riddle note: show what the picked chore will be worth.
document.querySelectorAll("[data-riddle]").forEach((box) => {
  const chore = box.querySelector("select");
  const times = box.querySelector("input");
  const total = box.querySelector("[data-riddle-total]");
  const show = () => {
    const pts = Number(chore.selectedOptions[0].dataset.points);
    // Whole points, at least 1 extra: same sum as riddles.total_points.
    const worth = pts > 0 ? Math.max(pts + 1, Math.floor((pts * Math.round(Number(times.value) * 100) + 50) / 100)) : 0;
    total.textContent = chore.value && times.value && times.checkValidity() ? `🗝️ ${pts} × ${times.value} = ${worth} points for the first to solve it` : "";
  };
  chore.addEventListener("change", show);
  times.addEventListener("input", show);
  show();
});

// Points on hold: a popup the kid has to answer with OK (messages fade away
// by themselves and were missed). Escape doesn't close it.
document.querySelectorAll("[data-held-popup]").forEach((popup) => {
  popup.addEventListener("cancel", (e) => e.preventDefault());
  popup.addEventListener("close", () => {
    // So a reload doesn't show it again.
    const url = new URL(window.location.href);
    url.searchParams.delete("held");
    window.history.replaceState(null, "", url);
  });
  if (popup.showModal) popup.showModal();
  else popup.setAttribute("open", "");
});

// Chores with a minimum time: show the start and end fields and count the
// minutes. Mistakes open a popup that stays until OK, before anything is sent,
// so the kid keeps what they typed. Same rules as app/timed.py.
document.querySelectorAll("[data-timed-form]").forEach((form) => {
  const chore = form.querySelector("select");
  const fields = form.querySelector("[data-timed-fields]");
  const start = form.elements.start_time;
  const end = form.elements.end_time;
  const count = form.querySelector("[data-timed-count]");
  const popup = document.querySelector("[data-timed-popup]");
  const least = () => Number(chore.selectedOptions[0]?.dataset.minMinutes || 0);
  const clock = (value) => value.split(":").reduce((h, m) => Number(h) * 60 + Number(m));
  const minutes = () => clock(end.value) - clock(start.value);
  const plural = (n) => `${n} minute${n === 1 ? "" : "s"}`;
  const problem = () => {
    if (!least()) return "";
    if (!start.value && !end.value) return "Fill in the start time and the end time.";
    if (!start.value) return "Fill in the start time.";
    if (!end.value) return "Fill in the end time.";
    if (minutes() <= 0) return "The end time has to be after the start time. Check AM and PM.";
    const now = new Date();
    if (clock(end.value) > now.getHours() * 60 + now.getMinutes() + 1) return "The end time hasn't happened yet. Check AM and PM.";
    if (minutes() < least()) return `That's only ${plural(minutes())}. This chore needs at least ${least()}, so ${least() - minutes()} more to go.`;
    return "";
  };
  const show = () => {
    fields.hidden = !least();
    if (!start.value || !end.value) count.textContent = `At least ${plural(least())}.`;
    else if (minutes() > 0 && minutes() < least()) count.textContent = `${plural(minutes())}, ${least() - minutes()} more to go`;
    else count.textContent = problem() ? `⚠️ ${problem()}` : `${plural(minutes())} ✅`;
  };
  const open = () => {
    if (popup.showModal) popup.showModal();
    else popup.setAttribute("open", "");
  };
  popup.addEventListener("cancel", (e) => e.preventDefault());
  form.addEventListener("submit", (e) => {
    const text = problem();
    if (!text) return;
    e.preventDefault();
    popup.querySelector("[data-timed-text]").textContent = text;
    open();
  });
  [chore, start, end].forEach((el) => ["input", "change"].forEach((type) => el.addEventListener(type, show)));
  window.addEventListener("pageshow", show);
  show();
  if (popup.hasAttribute("data-show")) open();
  // So a reload doesn't bring the popup or the old times back.
  const url = new URL(window.location.href);
  ["fix", "chore_id", "start_time", "end_time", "note"].forEach((key) => url.searchParams.delete(key));
  if (url.href !== window.location.href) window.history.replaceState(null, "", url);
});
