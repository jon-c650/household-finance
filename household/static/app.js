// Small progressive enhancements. Every page works without JavaScript.
(function () {
  "use strict";
  document.documentElement.classList.add("js");

  // Category menus in transaction lists save as soon as they change, without reloading the page.
  document.querySelectorAll("form[data-autosave]").forEach(function (form) {
    var select = form.querySelector("select");
    var status = form.querySelector(".autosave-status");
    select.addEventListener("change", function () {
      status.textContent = "Saving…";
      fetch(form.action, { method: "POST", body: new FormData(form), credentials: "same-origin" })
        .then(function (response) {
          if (!response.ok) throw new Error(response.status);
          status.textContent = "✓ Saved";
          var swatch = form.querySelector(".swatch");
          var chosen = select.options[select.selectedIndex];
          if (swatch && chosen) swatch.className = "swatch c" + (chosen.getAttribute("data-slot") || "0");
          setTimeout(function () { status.textContent = ""; }, 2500);
        })
        .catch(function () { form.submit(); });
    });
  });

  // Snap-receipt page: show a preview and upload as soon as a photo is taken.
  document.querySelectorAll("form[data-autosubmit]").forEach(function (form) {
    var input = form.querySelector("input[type=file]");
    var preview = form.querySelector(".preview");
    var working = form.querySelector(".working");
    input.addEventListener("change", function () {
      if (!input.files || !input.files[0]) return;
      if (preview && input.files[0].type.indexOf("image/") === 0) {
        preview.src = URL.createObjectURL(input.files[0]);
        preview.hidden = false;
      }
      busy(form);
      form.requestSubmit ? form.requestSubmit() : form.submit();
    });
    form.addEventListener("submit", function () { busy(form); if (working) working.hidden = false; });
  });

  function busy(form) {
    var working = form.querySelector(".working");
    if (working) working.hidden = false;
    form.querySelectorAll("button").forEach(function (b) { b.disabled = true; });
  }

  // Buttons that trigger slow server work show progress and can't be double-submitted.
  document.querySelectorAll("button[data-busy]").forEach(function (button) {
    button.form && button.form.addEventListener("submit", function () {
      setTimeout(function () { button.disabled = true; button.textContent = button.dataset.busy; }, 0);
    });
  });
  document.querySelectorAll("form[enctype='multipart/form-data']:not([data-autosubmit])").forEach(function (form) {
    form.addEventListener("submit", function () {
      setTimeout(function () { form.querySelectorAll("button").forEach(function (b) { b.disabled = true; }); }, 0);
    });
  });

  document.querySelectorAll("[data-print]").forEach(function (button) {
    button.addEventListener("click", function () { window.print(); });
  });

  // Ask box: show progress while the AI reads the question.
  document.querySelectorAll("form[data-ask]").forEach(function (form) {
    form.addEventListener("submit", function () {
      form.querySelectorAll("button").forEach(function (b) { b.disabled = true; b.textContent = "Thinking…"; });
      document.querySelectorAll(".ask-working").forEach(function (p) { p.hidden = false; });
    });
  });

  // Confirm destructive actions.
  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (!window.confirm(form.dataset.confirm)) event.preventDefault();
    });
  });

  if ("serviceWorker" in navigator && window.isSecureContext) {
    navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(function () {});
  }
})();
