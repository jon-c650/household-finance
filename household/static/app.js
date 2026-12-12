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

  // A button that opens its result in a new tab leaves this page as it is, so its buttons have to keep working.
  function opensNewTab(event) {
    return !!event.submitter && (event.submitter.getAttribute("formtarget") || event.target.target) === "_blank";
  }

  // Buttons that trigger slow server work show progress and can't be double-submitted.
  document.querySelectorAll("button[data-busy]").forEach(function (button) {
    button.form && button.form.addEventListener("submit", function (event) {
      if (opensNewTab(event)) return;
      setTimeout(function () { button.disabled = true; button.textContent = button.dataset.busy; }, 0);
    });
  });
  document.querySelectorAll("form[enctype='multipart/form-data']:not([data-autosubmit])").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (opensNewTab(event)) return;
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
  // AI services: load the models installed on an Ollama server into a menu, and show how large a
  // context window the chosen one supports. The model box still accepts any name typed in.
  document.querySelectorAll("[data-model-picker]").forEach(function (picker) {
    var form = picker.closest("form");
    var input = form.querySelector("input[name=model]");
    var list = picker.querySelector("[data-model-list]");
    var status = picker.querySelector("[data-model-status]");
    var button = picker.querySelector("[data-load-models]");
    function ask(model) {
      var data = new FormData();
      data.append("csrf", form.querySelector("input[name=csrf]").value);
      data.append("url", (form.querySelector("input[name=url]") || {}).value || "");
      data.append("key", (form.querySelector("input[name=key]") || {}).value || "");
      data.append("service", picker.getAttribute("data-service") || "");
      if (model) data.append("model", model);
      return fetch(picker.getAttribute("data-endpoint"), { method: "POST", body: data, credentials: "same-origin" })
        .then(function (response) {
          return response.json().catch(function () { throw new Error("The server's answer couldn't be read."); })
            .then(function (body) { if (!response.ok) throw new Error(body.error || "Couldn't load the models."); return body; });
        });
    }
    function showLimit(model) {
      if (!model) return;
      status.textContent = "Checking " + model + "…";
      ask(model).then(function (body) {
        status.textContent = body.limit ? model + " supports up to " + body.limit.toLocaleString() + " tokens of context."
                                        : model + " doesn't report its largest context window.";
      }).catch(function (error) { status.textContent = error.message; });
    }
    button.addEventListener("click", function () {
      button.disabled = true;
      status.textContent = "Asking the server…";
      ask("").then(function (body) {
        list.replaceChildren();
        var first = document.createElement("option");
        first.value = ""; first.textContent = body.models.length ? "Choose a model…" : "No models installed";
        list.append(first);
        body.models.forEach(function (m) {
          var option = document.createElement("option");
          option.value = m.name; option.textContent = m.name + (m.size ? " (" + m.size + ")" : "");
          if (m.name === input.value) option.selected = true;
          list.append(option);
        });
        list.hidden = false;
        status.textContent = body.models.length + " model" + (body.models.length === 1 ? "" : "s") + " on the server.";
        if (list.value) showLimit(list.value);
      }).catch(function (error) { status.textContent = error.message; })
        .finally(function () { button.disabled = false; });
    });
    list.addEventListener("change", function () {
      if (!list.value) return;
      input.value = list.value;
      showLimit(list.value);
    });
  });
  // On a narrow screen the current tab can be off to the side: bring it into view.
  document.querySelectorAll(".section-tabs [aria-current]").forEach(function (tab) {
    tab.parentNode.scrollLeft = tab.offsetLeft - (tab.parentNode.clientWidth - tab.offsetWidth) / 2;
  });

  // Invoices: ask about payments once in the background, and reload only if something changed and nothing is being filled in.
  document.querySelectorAll("form[data-auto-check]").forEach(function (form) {
    var status = form.querySelector("[role=status]"), data = new FormData(form), busy = false;
    data.append("auto", "1");
    document.addEventListener("input", function () { busy = true; });
    document.addEventListener("submit", function () { busy = true; });
    status.textContent = "Checking for payments…";
    fetch(form.action, { method: "POST", body: data, credentials: "same-origin" })
      .then(function (response) { if (!response.ok) throw new Error(response.status); return response.json(); })
      .then(function (body) {
        status.textContent = body.changed ? "Payments updated. Refresh to see them." : "";
        if (body.changed && !busy) window.location.reload();
      })
      .catch(function () { status.textContent = ""; });  // the button still works, and shows what went wrong
  });

  // Invoices: add and remove lines, fill one in from the saved services and products, and keep a running total.
  document.querySelectorAll("[data-lines]").forEach(function (box) {
    var template = box.querySelector("template");
    var field = function (line, name) { return line.querySelector("[name=" + name + "]"); };
    var lines = function () { return Array.from(box.querySelectorAll("[data-line]")); };
    function total() {
      var cents = lines().reduce(function (sum, line) {
        var amount = Number(field(line, "quantity").value || 1) * Number(field(line, "rate").value.replace(/[$,]/g, ""));
        return sum + (isFinite(amount) ? Math.round(amount * 100 + 1e-6) : 0);
      }, 0);
      box.querySelector("[data-lines-total]").textContent = (cents / 100).toLocaleString("en-US", { style: "currency", currency: "USD" });
    }
    function add() {
      template.before(template.content.cloneNode(true));
      return lines().pop();
    }
    box.querySelector("[data-add-line]").addEventListener("click", function () { field(add(), "description").focus(); });
    // Each line's menu shows the saved item with that name, or "Choose from your list" for anything typed in.
    function sync(line) {
      var picker = line.querySelector("[data-pick-item]");
      if (!picker) return;
      var name = field(line, "description").value.trim();
      var match = name && Array.from(picker.options).find(function (o) { return o.dataset.name === name; });
      picker.value = match ? match.value : "";
    }
    box.addEventListener("change", function (event) {
      var picker = event.target.closest("[data-pick-item]");
      if (!picker || !picker.value) return;
      var item = picker.selectedOptions[0].dataset, line = picker.closest("[data-line]");
      field(line, "description").value = item.name;
      field(line, "kind").value = item.kind;
      field(line, "unit").value = item.unit;
      field(line, "detail").value = item.detail;
      field(line, "rate").value = item.price;
      field(line, "extra").value = "";  // no longer the billable extra it was, which goes back to waiting
      total();
    });
    box.addEventListener("click", function (event) {
      var button = event.target.closest("[data-remove-line]");
      if (button) { button.closest("[data-line]").remove(); total(); }
    });
    box.addEventListener("input", function (event) {
      if (event.target.name === "description") sync(event.target.closest("[data-line]"));
      total();
    });
    lines().forEach(sync);
    total();
  });

  // Split a transaction: say how much is still left to give a category while the parts are typed.
  document.querySelectorAll("form[data-split]").forEach(function (form) {
    var whole = parseInt(form.getAttribute("data-split"), 10);
    var note = form.querySelector(".split-left");
    var fmt = function (c) { return "$" + (c / 100).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); };
    function update() {
      var given = 0, blank = 0, used = 0;
      form.querySelectorAll(".split-line").forEach(function (line) {
        var category = line.querySelector("select").value, raw = line.querySelector("input[name^=amount]").value.replace(/[$,\s]/g, "");
        if (!category && !raw) return;
        used++;
        if (!raw) { blank++; return; }
        var value = Math.round(Math.abs(parseFloat(raw)) * 100);
        if (!isNaN(value)) given += value;
      });
      var left = whole - given;
      note.hidden = used === 0;
      note.classList.toggle("off", left < 0 || (left > 0 && blank !== 1) || blank > 1 || (blank === 1 && left <= 0));
      if (blank > 1) note.textContent = "Only one part can leave its amount blank.";
      else if (left < 0) note.textContent = "The parts are " + fmt(-left) + " more than the " + fmt(whole) + " transaction.";
      else if (blank === 1) note.textContent = left ? "The blank part gets the " + fmt(left) + " left." : "Nothing is left for the blank part.";
      else note.textContent = left ? fmt(left) + " left to give a category." : "✓ The parts add up to " + fmt(whole) + ".";
    }
    // Lines past the first two stay tucked away until asked for (every line shows without JavaScript).
    var add = form.querySelector(".split-add");
    function hidden() { return form.querySelectorAll(".split-extra:not(.shown)"); }
    if (add && hidden().length) {
      add.hidden = false;
      add.addEventListener("click", function () {
        var next = hidden()[0];
        if (next) { next.classList.add("shown"); next.querySelector("select").focus(); }
        if (!hidden().length) add.hidden = true;
      });
    }
    form.addEventListener("input", update);
    form.addEventListener("change", update);
    update();
  });
})();
