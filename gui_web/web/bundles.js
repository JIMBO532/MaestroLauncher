/* The starter bundles at the top of Content: open one, untick what you don't want, install the rest. */
(function () {
  "use strict";
  var t = window.MaestroText.t;
  var ui = window.MaestroPanels;
  var m = window.Maestro;
  var h = ui.h;
  var box = document.getElementById("content-bundles");
  var running = null; // the card that is installing

  var cards = [
    ["fps", t("Best FPS"), t("The performance mods of Optimized, for an instance with a mod loader.")],
    ["pretty", t("Looks pretty"), t("Shader support, moving lights, falling leaves and richer sound.")],
    ["qol", t("Quality of life"), t("Food values, block names, zoom and other small helpers.")]
  ].map(function (entry) { return card(entry[0], entry[1], entry[2]); });

  function card(id, title, about) {
    var self = { id: id, mods: null, asking: false };
    self.head = h("button", { type: "button", class: "bundle__head", "aria-expanded": "false", "aria-controls": "bundle-" + id,
      onclick: function () { toggle(self); } }, [
      h("span", { class: "bundle__title", text: title }), h("span", { class: "bundle__about", text: about })
    ]);
    self.list = h("div", { class: "bundle__mods" });
    self.note = h("div", { class: "x-note", role: "status", hidden: true });
    self.report = h("div", { class: "bundle__report", role: "status", hidden: true });
    self.cancel = h("button", { type: "button", class: "x-button x-button--small", text: t("Cancel"), hidden: true,
      onclick: function () { self.cancel.disabled = true; ui.api().bundle_cancel(); } });
    self.install = h("button", { type: "button", class: "x-button x-button--small x-button--primary", hidden: true,
      onclick: function () { install(self); } });
    self.body = h("div", { class: "bundle__body", id: "bundle-" + id, hidden: true }, [
      self.note, self.report, self.list, h("div", { class: "bundle__actions" }, [self.cancel, self.install])
    ]);
    self.node = h("section", { class: "bundle", "data-bundle": id, "aria-label": title }, [self.head, self.body]);
    self.list.addEventListener("change", function () { draw(self); });
    return self;
  }

  function find(id) { return cards.filter(function (item) { return item.id === id; })[0]; }

  function ticked(self) {
    return Array.prototype.map.call(self.list.querySelectorAll("input:checked"), function (input) { return input.value; });
  }

  function draw(self) {
    var count = ticked(self).length;
    var busy = running || m.isBusy();
    self.install.hidden = !self.mods;
    self.install.disabled = !!busy || !count;
    if (running !== self) self.install.textContent = count === 1 ? t("Install 1 mod") : t("Install {count} mods", {count: count});
    self.cancel.hidden = running !== self;
    self.list.querySelectorAll("input").forEach(function (input) { input.disabled = running === self; });
  }

  function toggle(self) {
    var open = self.body.hidden;
    cards.forEach(function (other) {
      other.body.hidden = other !== self || !open;
      other.head.setAttribute("aria-expanded", String(!other.body.hidden));
    });
    if (open && !self.mods) load(self);
  }

  function load(self) {
    if (self.asking) return;
    self.asking = true;
    ui.setMessage(self.note, t("Asking Modrinth what is in it…"));
    ui.api().bundle_contents(self.id).then(function (result) {
      if (result && !result.ok) contents({ bundle: self.id, error: result.error });
    }, function () { contents({ bundle: self.id, error: t("Could not load this bundle. Close it and open it again.") }); });
  }

  function contents(payload) {
    var self = find(payload.bundle);
    self.asking = false;
    if (payload.error) return ui.setMessage(self.note, payload.error, "error");
    ui.setMessage(self.note, "");
    self.mods = payload.mods;
    self.list.replaceChildren.apply(self.list, payload.mods.map(function (mod) {
      return h("label", { class: "x-item x-item--check" }, [
        h("input", { type: "checkbox", class: "x-check", value: mod.id, checked: true }),
        h("div", { class: "x-item__main" }, [
          h("div", { class: "bundle__mod", text: mod.name }), h("div", { class: "bundle__mod-about", text: mod.about })
        ])
      ]);
    }));
    draw(self);
  }

  function install(self) {
    var selection = m.selection();
    var chosen = ticked(self);
    self.report.hidden = true;
    ui.setMessage(self.note, "");
    if (!selection) return ui.setMessage(self.note, t("Pick a version on the home screen first."), "error");
    if (running || m.isBusy() || !chosen.length) return;
    running = self;
    self.cancel.disabled = false;
    self.install.textContent = "0%";
    drawAll();
    try {
      ui.api().bundle_install(self.id, chosen, selection.version, selection.variant).then(function (result) {
        if (result && !result.ok) complete({ bundle: self.id, ok: false, error: result.error });
      }, function () { complete({ bundle: self.id, ok: false, error: t("Could not start. Try again in a moment.") }); });
    } catch (error) {
      stopped();
      throw error;
    }
  }

  function stopped() {
    var focused = running && running.cancel === document.activeElement && running;
    running = null;
    drawAll();
    if (focused) focused.install.focus();
  }

  function drawAll() { cards.forEach(draw); }

  function complete(result) {
    var self = find(result.bundle);
    stopped();
    if (result.cancelled) return ui.setMessage(self.note, t("Cancelled. Your mods are as they were."));
    if (!result.ok) return ui.setMessage(self.note, result.error, "error");
    var changed = result.installed.length + result.needed.length + result.enabled.length;
    var lines = [
      changed ? "" : t("Nothing new was added."),
      result.installed.length ? t("Added: {names}.", {names: result.installed.join(", ")}) : "",
      result.needed.length ? t("They need these, so they were added too: {names}.", {names: result.needed.join(", ")}) : "",
      result.enabled.length ? t("Switched back on: {names}.", {names: result.enabled.join(", ")}) : "",
      result.already.length ? t("Already there: {names}.", {names: result.already.join(", ")}) : ""
    ].filter(Boolean).map(function (text) { return h("div", { text: text }); });
    if (result.skipped.length) {
      lines.push(h("div", { class: "bundle__skipped", text: t("Skipped:") }));
      lines.push(h("ul", {}, result.skipped.map(function (mod) { return h("li", { text: mod.name + ": " + mod.why }); })));
    }
    self.report.replaceChildren.apply(self.report, lines);
    self.report.hidden = false;
    self.report.scrollIntoView({ block: "nearest" });
  }

  box.append.apply(box, [h("div", { class: "x-label", text: t("Starter bundles") })].concat(cards.map(function (self) { return self.node; })));

  window.__maestro.bundles = {
    onContents: contents,
    onProgress: function (payload) {
      if (running && running.id === payload.bundle) running.install.textContent = Math.round(payload.percent) + "%";
    },
    onComplete: complete
  };
  window.addEventListener("maestro-busy", function () {
    if (running && !m.isBusy()) stopped();
    else drawAll();
  });
  // What was installed says nothing about another instance.
  window.addEventListener("maestro-selection", function () {
    if (running) return;
    cards.forEach(function (self) {
      self.report.hidden = true;
      if (self.mods) ui.setMessage(self.note, "");
    });
  });
})();
