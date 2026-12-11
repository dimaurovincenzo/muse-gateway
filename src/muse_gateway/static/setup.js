// Muse Gateway setup wizard: progressive enhancement only, every step works without JavaScript.
"use strict";
(function () {
  var current = document.querySelector(".steps li.current");
  if (current && current.scrollIntoView) current.scrollIntoView({ block: "nearest", inline: "center" });
  var poll = document.querySelector("[data-poll]");
  if (poll) {
    var timer = setInterval(function () {
      fetch(poll.getAttribute("data-poll"), { credentials: "same-origin", cache: "no-store" })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (s) {
          if (s && s.paired) {
            clearInterval(timer);
            poll.className = "notice ok";
            poll.textContent = "Pairing found. Reloading...";
            window.location.reload();
          }
        })
        .catch(function () {});
    }, 3000);
  }
  document.querySelectorAll("[data-copy]").forEach(function (b) {
    b.addEventListener("click", function () {
      var el = document.getElementById(b.getAttribute("data-copy"));
      if (!el || !navigator.clipboard) return;
      navigator.clipboard.writeText(el.textContent).then(function () {
        b.textContent = "Copied";
        setTimeout(function () { b.textContent = "Copy"; }, 2000);
      });
    });
  });
  document.querySelectorAll("form").forEach(function (f) {
    f.addEventListener("submit", function (e) {
      var b = f.querySelector("button[data-confirm]");
      if (b && !window.confirm(b.getAttribute("data-confirm"))) { e.preventDefault(); return; }
      var busy = f.querySelector("button[data-busy]");
      if (busy) { busy.disabled = true; busy.textContent = busy.getAttribute("data-busy"); }
    });
  });
})();
