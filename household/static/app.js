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

  // Passkeys: ask the device (Face ID, Touch ID, PIN), then send its signed answer with the form.
  function fromB64url(text) {
    var b64 = text.replace(/-/g, "+").replace(/_/g, "/");
    while (b64.length % 4) b64 += "=";
    return Uint8Array.from(atob(b64), function (c) { return c.charCodeAt(0); }).buffer;
  }
  function toB64url(buffer) {
    var bytes = new Uint8Array(buffer), text = "";
    for (var i = 0; i < bytes.length; i++) text += String.fromCharCode(bytes[i]);
    return btoa(text).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }
  function passkeyOptions(raw, create) {
    var o = JSON.parse(raw);
    o.challenge = fromB64url(o.challenge);
    if (create) o.user.id = fromB64url(o.user.id);
    (o.excludeCredentials || o.allowCredentials || []).forEach(function (c) { c.id = fromB64url(c.id); });
    return o;
  }
  function passkeyJSON(cred) {
    var r = cred.response, out = { id: cred.id, rawId: toB64url(cred.rawId), type: cred.type,
      clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {},
      authenticatorAttachment: cred.authenticatorAttachment || null,
      response: { clientDataJSON: toB64url(r.clientDataJSON) } };
    if (r.attestationObject) {
      out.response.attestationObject = toB64url(r.attestationObject);
      out.response.transports = r.getTransports ? r.getTransports() : [];
    } else {
      out.response.authenticatorData = toB64url(r.authenticatorData);
      out.response.signature = toB64url(r.signature);
      if (r.userHandle) out.response.userHandle = toB64url(r.userHandle);
    }
    return out;
  }
  document.querySelectorAll("form[data-passkey]").forEach(function (form) {
    var create = form.getAttribute("data-passkey") === "create";
    var status = form.querySelector(".passkey-status");
    var fallback = document.querySelector("[data-passkey-fallback]");
    if (!window.PublicKeyCredential || !navigator.credentials) {
      form.hidden = true;
      if (fallback) fallback.open = true;
      return;
    }
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      if (!form.reportValidity()) return;
      var button = form.querySelector("button");
      var options = passkeyOptions(form.getAttribute("data-options"), create);
      status.textContent = "Waiting for your device…";
      button.disabled = true;
      (create ? navigator.credentials.create({ publicKey: options }) : navigator.credentials.get({ publicKey: options }))
        .then(function (cred) {
          form.querySelector("input[name=credential]").value = JSON.stringify(passkeyJSON(cred));
          status.textContent = "Checking…";
          form.submit();
        })
        .catch(function (err) {
          button.disabled = false;
          status.textContent = err && err.name === "InvalidStateError" ? "This device already has a passkey for you."
            : "No passkey was used. Try again" + (fallback ? ", or use your authenticator code below." : ".");
          if (fallback && !create) fallback.open = true;
        });
    });
  });

  // Snap-receipt page: show a preview and upload as soon as a photo is taken.
  // A page left open (the phone app keeps the last screen) can outlive the sign-in. Reload it when it
  // comes back into view, so the sign-in page shows now instead of after a photo is taken and lost.
  var sessionEnds = document.querySelector("meta[name=session-ends]");
  function signedOut() {
    return sessionEnds && Date.now() / 1000 > Number(sessionEnds.content) - 60;
  }
  function reloadIfSignedOut() {
    if (signedOut()) { window.location.reload(); return true; }
    return false;
  }
  document.addEventListener("visibilitychange", function () { if (!document.hidden) reloadIfSignedOut(); });
  window.addEventListener("pageshow", reloadIfSignedOut);

  document.querySelectorAll("form[data-autosubmit]").forEach(function (form) {
    var input = form.querySelector("input[type=file]");
    input.addEventListener("click", function (event) { if (reloadIfSignedOut()) event.preventDefault(); });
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
