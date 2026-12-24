/* Adding a world from a .zip: the drop area around the Worlds tab, and the preview with its Import button. */
(function () {
  "use strict";
  var t = window.MaestroText.t;
  var ui = window.MaestroPanels;
  var m = window.Maestro;
  var h = ui.h;
  var place = null;      // the open Worlds tab, see worlds.js
  var found = null;      // {id, name, version, size, file} of the chosen zip; the zip itself stays in Python
  var fits = "";         // "same", "newer", "older" or "unknown" once checked for the chosen instance
  var goal = null;       // the {version, variant} it goes to
  var shown = null;      // the id of the zip that goal was chosen for
  var importing = false;

  function size(bytes) {
    return bytes >= 1073741824 ? t("{number} GB", {number: (bytes / 1073741824).toFixed(1)}) : t("{number} MB", {number: Math.max(bytes / 1048576, 0.1).toFixed(1)});
  }
  function button(id, label, action, extra) {
    return h("button", { type: "button", id: id, class: "x-button x-button--small " + (extra || ""), text: label, onclick: action });
  }
  function open() { return place && zone.isConnected && place.isOpen(); }
  function say(text, tone) { if (open()) place.message(text, tone); }
  function fail(error) { if (open()) place.fail(error); }

  var chooseButton = button("world-choose", t("Choose file…"), ui.once(pick));
  var strip = h("div", { class: "x-dropzone w-strip" }, [h("div", { text: t("Drop a world's .zip here") }), chooseButton]);
  var name = h("div", { class: "x-item__name i-wrap" });
  var about = h("div", { class: "x-hint" });
  var where = h("select", { class: "x-select", id: "world-target", onchange: function () {
    var parts = where.value.split("|");
    goal = { version: parts[0], variant: parts[1] };
    check();
  } });
  var warning = h("div", { class: "x-note", id: "world-warning", role: "status", hidden: true });
  var cancelButton = button("world-cancel", t("Cancel"), cancel);
  var importButton = button("world-import", t("Import"), start, "x-button--primary");
  var card = h("div", { class: "x-preview", id: "world-found", hidden: true }, [
    name, about, h("label", { class: "i-field" }, [h("span", { class: "x-label", text: t("Import into") }), where]), warning,
    h("div", { class: "i-buttons w-end" }, [cancelButton, importButton])
  ]);
  var list = h("div", { class: "w-list" });
  // One element for as long as the page lives: Python listens to its drops.
  var zone = h("div", { id: "worlds-drop" }, [strip, card, list]);
  var shelf = h("div", { hidden: true }, [zone]);
  document.body.appendChild(shelf);

  /* ------------------------------------------------------------- choosing -- */

  function pick() {
    return ui.api().world_pick().then(function (result) {
      if (result && !result.ok && !result.cancelled) fail(result.error);
    });
  }

  function choices() {
    var here = place.selection;
    var known = m.instanceChoices();
    var rows = [{ version: here.version, variant: here.variant, label: here.name + " · " + here.version }];
    known.private.forEach(function (item) {
      rows.push({ version: item.version, variant: item.variant, label: item.name + " · " + item.version });
    });
    known.installed.forEach(function (item) { // They all share one folder of worlds.
      if (here.shared && here.version === item.version) return;
      rows.push({ version: item.version, variant: item.variant, label: t("Built-in {version}", {version: item.version}) });
    });
    return rows.filter(function (row, index) { return !index || row.variant !== here.variant || row.version !== here.version; });
  }

  function show() {
    card.hidden = !found;
    strip.hidden = !!found;
    if (!found) return;
    name.textContent = found.name;
    about.textContent = [found.version || t("Unknown version"), size(found.size), found.file].join(" · ");
    var kept = shown === found.id && goal; // Drawing the tab again must not change where it goes.
    shown = found.id;
    goal = { version: place.selection.version, variant: place.selection.variant };
    where.replaceChildren.apply(where, choices().map(function (row) {
      return h("option", { value: row.version + "|" + row.variant, text: row.label });
    }));
    where.selectedIndex = 0;
    if (kept) Array.prototype.forEach.call(where.options, function (option) {
      if (option.value !== kept.version + "|" + kept.variant) return;
      where.value = option.value;
      goal = kept = { version: kept.version, variant: kept.variant };
    });
    check();
  }

  function check() {
    var asked = goal;
    var id = found.id;
    fits = "";
    warn("");
    lock();
    ui.api().world_import_check(id, goal.version, goal.variant).then(function (result) {
      if (asked !== goal || !found || found.id !== id) return;
      if (!result || !result.ok) return fail(result && result.error);
      fits = result.fits;
      warn(fits === "newer" ? t("This world was made in a newer Minecraft than {version}. Opening it there can damage it, or fail.", {version: goal.version})
        : fits === "older" ? t("This world was made in an older Minecraft. {version} upgrades it when you open it, and that can't be undone.", {version: goal.version})
        : fits === "unknown" ? t("The launcher can't check whether this world is too new for {version}. If it is, opening it can damage it.", {version: goal.version}) : "");
      lock();
    });
  }

  function warn(text) { ui.setMessage(warning, text, "warn"); }

  /* ------------------------------------------------------------ importing -- */

  function start() {
    if (importing || m.isBusy() || !fits) return;
    importing = true;
    lock();
    say(t("Importing the world…"));
    try {
      ui.api().world_import(found.id, goal.version, goal.variant).then(function (result) {
        if (result && result.ok) return;
        stopped();
        fail(result && result.error);
      }, function () {
        stopped();
        fail();
      });
    } catch (error) {
      stopped();
      throw error;
    }
  }

  function cancel() {
    var running = importing;
    cancelButton.disabled = true;
    ui.api().world_import_cancel().finally(function () { if (!running) cancelButton.disabled = false; });
    if (running) return say(t("Stopping…"));
    clear();
    chooseButton.focus();
  }

  function clear() {
    found = goal = null;
    fits = "";
    say("");
    show();
  }

  function stopped() {
    importing = false;
    cancelButton.disabled = false;
    lock();
  }

  function lock() {
    var locked = importing || m.isBusy();
    chooseButton.disabled = where.disabled = locked;
    importButton.disabled = locked || !fits;
  }

  /* ---------------------------------------------------------------- drop -- */

  // Nothing dropped here may reach the page behind it, where a picture becomes the background.
  ["dragenter", "dragover", "dragleave", "drop"].forEach(function (type) {
    zone.addEventListener(type, function (event) {
      event.preventDefault();
      event.stopPropagation();
      var over = type === "dragenter" || type === "dragover" || (type === "dragleave" && zone.contains(event.relatedTarget));
      zone.classList.toggle("is-active", over);
    });
  });

  function attach() {
    var bridge = ui.api();
    if (!bridge || !bridge.worlds_attach_dropzone) return;
    bridge.worlds_attach_dropzone().then(function (result) {
      if (result && !result.ok) console.log("[worlds] drop area not attached: " + result.error + " (Choose file still works)");
    });
  }
  if (ui.api()) attach();
  else window.addEventListener("pywebviewready", attach);

  window.addEventListener("maestro-busy", function () {
    if (importing && !m.isBusy()) stopped();
    else lock();
  });

  window.MaestroWorldImport = {
    size: size,
    list: list,
    // Put the drop area into the tab that has just opened.
    open: function (tab) {
      place = tab;
      zone.classList.remove("is-active");
      list.replaceChildren();
      place.body.appendChild(zone);
      if (!importing) show();
      lock();
    },
    onLooking: function (file) {
      if (importing) return;
      found = null;
      if (!open()) return;
      show();
      say(t("Looking into {name}…", {name: file.name}));
    },
    onFound: function (result) {
      if (importing) return;
      found = result.ok ? result : null;
      if (!open()) return;
      show();
      if (result.ok) say("");
      else fail(result.error);
    },
    // True when the list of worlds is not up to date any more.
    onImported: function (result) {
      stopped();
      if (result.ok) {
        found = null;
        if (open()) show();
        say(result.message, "ok");
      } else if (result.cancelled) say(t("Import cancelled. Nothing was added."));
      else fail(result.error);
      return result.ok;
    }
  };
})();
