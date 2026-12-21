// Tells the server every 10 seconds that the quiz (or its open book) is on
// screen. When the iPad's screen goes off, or another app is opened, the
// reports stop and so does the quiz clock.
(function () {
  var url = document.currentScript.dataset.clock;
  if (!url) return;
  var timer = null;

  function start() {
    if (timer) return;
    fetch(url + "&on=1", { method: "POST", keepalive: true }).catch(function () {});
    timer = setInterval(function () {
      fetch(url + "&on=1", { method: "POST" }).catch(function () {});
    }, 10000);
  }
  function stop() {
    if (!timer) return;
    clearInterval(timer);
    timer = null;
    navigator.sendBeacon(url + "&on=0");
  }
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") start(); else stop();
  });
  window.addEventListener("pagehide", stop);
  window.addEventListener("pageshow", function () {
    if (document.visibilityState === "visible") start();
  });
  if (document.visibilityState === "visible") start();
})();
