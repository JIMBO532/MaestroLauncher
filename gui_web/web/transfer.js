/* Three pages of Instances: settings from another instance, a copy for a newer Minecraft, and other launchers. */
(function () {
  "use strict";
  var t = window.MaestroText.t;
  var ui = window.MaestroPanels;
  var m = window.Maestro;
  var h = ui.h;
  var LOADERS = {vanilla: "Vanilla", fabric: "Fabric", quilt: "Quilt", forge: "Forge", neoforge: "NeoForge"};
  var KINDS = [["options", t("Game settings and keybinds")], ["servers", t("Server list in the game")], ["config", t("Mod settings")]];

  function button(id, label, action, primary) {
    return h("button", { type: "button", id: id, class: "x-button" + (primary ? " x-button--primary" : ""), text: label, onclick: action });
  }
  function hint(text) { return h("div", { class: "x-hint", text: text }); }
  function row(children) { return h("div", { class: "x-row i-row" }, children); }
  function field(text, control) {
    return h("label", { class: "i-field" }, [h("span", { class: "x-label", text: text }), control]);
  }
  function check(id, text, on, note) {
    var input = h("input", { type: "checkbox", class: "x-check", id: id, checked: on });
    return { input: input, node: h("label", { class: "x-item x-item--check" }, [input, h("div", { class: "x-item__main" }, [
      h("div", { class: "t-text", text: text }), note ? hint(note) : null
    ])]) };
  }
  function report(lines, skipped, heading) {
    var nodes = lines.filter(Boolean).map(function (text) { return h("div", { text: text }); });
    if (skipped.length) {
      nodes.push(h("div", { text: heading }));
      nodes.push(h("ul", {}, skipped.map(function (item) { return h("li", { text: item.name + ": " + item.why }); })));
    }
    return h("div", { class: "bundle__report", id: "transfer-report", role: "status" }, nodes);
  }
  function size(bytes) { return window.MaestroWorldImport.size(bytes); }

  /* ------------------------------------------------------------- settings -- */

  function sources(target) {
    var known = m.instanceChoices();
    var rows = known.private.map(function (item) { return { version: item.version, variant: item.variant, label: item.name + " · " + item.version }; });
    known.folders.forEach(function (item) {
      rows.push({ version: item.version, variant: item.variant, label: t("Built-in {version}", {version: item.version}) + " · " + item.name });
    });
    function folder(variant) { return variant === "vanilla" ? "fabric" : variant; }
    return rows.filter(function (item) { return !target.variant || folder(item.variant) !== folder(target.variant) || item.version !== target.version; });
  }

  // Which instance to copy from and what. ``target`` says where it goes; a new instance has no variant yet.
  function settingsPicker(target, changed) {
    var rows = sources(target());
    var asked = 0;
    var waiting = false;
    var from = h("select", { class: "x-select", id: "settings-from" }, [h("option", { value: "", text: t("Don't copy settings") })].concat(
      rows.map(function (item, at) { return h("option", { value: String(at), text: item.label }); })));
    var boxes = KINDS.map(function (kind) { return check("settings-" + kind[0], kind[1], false); });
    var warning = h("div", { class: "x-note", id: "settings-warning", role: "status", hidden: true });
    var what = h("div", { class: "t-list", hidden: true }, boxes.map(function (box) { return box.node; }));
    boxes.forEach(function (box) { box.input.addEventListener("change", changed); });

    function look(keep) {
      var number = ++asked;
      var source = rows[from.value];
      waiting = !!source;
      what.hidden = true;
      if (!keep) boxes.forEach(function (box) { box.input.checked = false; });
      ui.setMessage(warning, "");
      changed();
      if (!source) return;
      var to = target();
      function failed(error) {
        ui.setMessage(warning, error || t("Could not look at these settings. Try again."), "error");
        changed();
      }
      ui.api().settings_look(source.version, source.variant, to.version, to.variant || "").then(function (result) {
        if (number !== asked) return;
        // Still waiting after an error: going on would leave out the settings that were asked for.
        if (!result || !result.ok) return failed(result && result.error);
        waiting = false;
        boxes.forEach(function (box, at) {
          var there = result.items.indexOf(KINDS[at][0]) >= 0;
          box.input.disabled = !there;
          // Mod settings can be wrong for another version of a mod, so those are left for the player to tick.
          box.input.checked = there && (keep ? box.input.checked : KINDS[at][0] !== "config");
        });
        what.hidden = !result.items.length;
        ui.setMessage(warning, !result.items.length ? t("There is nothing to copy from there yet.")
          : result.fits === "newer" ? t("These settings are from a newer Minecraft. {version} may reset some of them.", {version: to.version})
          : result.fits === "unknown" ? t("The launcher can't tell which Minecraft is newer. Some settings may be reset.") : "", "warn");
        changed();
      }, function () { if (number === asked) failed(); });
    }
    from.addEventListener("change", function () { look(false); });
    return {
      node: h("div", { class: "i-form" }, [field(t("Copy settings from"), from), what, warning]),
      waiting: function () { return waiting; },
      refresh: function () { if (from.value) look(true); },
      value: function () {
        var source = rows[from.value];
        var items = KINDS.filter(function (kind, at) { return boxes[at].input.checked && !boxes[at].input.disabled; }).map(function (kind) { return kind[0]; });
        return source && items.length && !what.hidden ? { version: source.version, variant: source.variant, items: items } : null;
      }
    };
  }

  function openSettings(tab) {
    var here = tab.selection;
    var save = button("settings-copy", t("Copy settings"), function () {
      run(function () { return ui.api().settings_copy(here.version, here.variant, picker.value()); });
    }, true);
    var undo = button("settings-undo", t("Undo last copy"), function () {
      run(function () { return ui.api().settings_undo(here.version, here.variant); });
    });
    var picker = settingsPicker(function () { return here; }, function () { save.disabled = !picker || !picker.value(); });
    save.disabled = true;
    undo.hidden = !here.settingsUndo;

    function run(action) {
      if (m.isBusy()) return tab.fail(t("Wait for the current job to finish first."));
      save.disabled = undo.disabled = true;
      tab.message(t("Working…"));
      action().then(function (result) {
        if (!tab.isOpen()) return;
        if (result && result.ok) return tab.finish(result.message);
        save.disabled = !picker.value();
        undo.disabled = false;
        tab.fail(result && result.error);
      }, function () { save.disabled = undo.disabled = false; tab.fail(); });
    }

    tab.body.append(h("div", { class: "i-form" }, [
      h("div", { class: "i-heading", text: t("Copy settings") }),
      picker.node,
      hint(here.shared ? t("Built-in versions share their game settings, so this changes them for all of these versions. What is replaced is kept, so you can undo it.")
                       : t("What is replaced is kept, so you can undo it.")),
      row([button("transfer-back", t("Cancel"), tab.leave), undo, save])
    ]));
  }

  /* ------------------------------------------------------ newer Minecraft -- */

  var up = null; // the open page: {tab, checked, working}
  var STATES = {ready: t("Ready"), beta: t("Beta only"), missing: t("Not yet"), unknown: t("Unknown")};

  function openUpgrade(tab) {
    var here = tab.selection;
    var known = m.instanceChoices().releases;
    var at = known.indexOf(here.version);
    // Without snapshots: no telling which is newer, and few mods are made for them.
    var newer = (at < 0 ? known : known.slice(0, at)).filter(function (version) { return /^\d+(\.\d+)+$/.test(version); });
    up = { tab: tab, checked: null, checking: false, working: !!(up && up.working) };
    var results = h("div", { class: "i-form", id: "upgrade-results" });
    up.results = results;
    up.target = h("select", { class: "x-select", id: "upgrade-target" }, newer.map(function (version) { return h("option", { value: version, text: version }); }));
    up.look = button("upgrade-check", t("Check my mods"), lookUp, true);
    up.target.addEventListener("change", function () { up.checked = null; results.replaceChildren(); tab.message(""); });
    tab.body.append(h("div", { class: "i-form" }, [
      h("div", { class: "i-heading", text: t("Will my mods work on a newer Minecraft?") }),
      newer.length ? row([field("Minecraft", up.target), up.look]) : hint(t("This instance already has the newest Minecraft in the list.")),
      newer.length ? hint(t("Only looks. Nothing in {name} is changed.", {name: here.name})) : null
    ]), results);
    if (!up.working) return;
    // The copy that was started before this page was left.
    up.stop = stopButton(up);
    up.look.disabled = up.target.disabled = true;
    results.append(row([up.stop]));
    tab.message(t("Working…"));
  }

  function stopButton(page) {
    return button("upgrade-cancel", t("Cancel"), function () { page.stop.disabled = true; ui.api().transfer_cancel(); });
  }

  function lookUp() {
    var page = up;
    page.checking = true;
    page.checked = null;
    page.results.replaceChildren();
    page.look.disabled = page.target.disabled = true;
    page.tab.message(t("Asking Modrinth about your mods…"));
    ui.api().upgrade_check(page.tab.selection.version, page.tab.selection.variant, page.target.value).then(function (result) {
      if (page === up && result && !result.ok) checked(result);
    }, function () { if (page === up) checked({ ok: false }); });
  }

  function checked(result) {
    if (!up || !up.checking || !up.tab.isOpen()) return;
    var here = up.tab.selection;
    // It may have been asked before another instance was opened.
    if (result.target && (result.target !== up.target.value || result.version !== here.version || result.variant !== here.variant)) return;
    up.checking = false;
    up.look.disabled = up.target.disabled = false;
    if (!result.ok) return up.tab.fail(result.error);
    up.tab.message("");
    up.checked = result;
    drawChecked();
  }

  function drawChecked() {
    var page = up;
    var result = page.checked;
    var here = page.tab.selection;
    function count(status) { return result.mods.filter(function (mod) { return mod.status === status; }).length; }
    var ready = count("ready"), beta = count("beta");
    var name = h("input", { id: "upgrade-name", class: "x-input", type: "text", maxlength: "48", autocomplete: "off" });
    name.value = (here.name.slice(0, 46 - result.target.length) + " " + result.target).trim();
    var betas = check("upgrade-betas", beta === 1 ? t("Also take the 1 beta") : t("Also take the {count} betas", {count: beta}), false, t("Betas can crash or break worlds."));
    var settings = check("upgrade-settings", t("Copy game settings, server list and mod settings"), true);
    var worlds = check("upgrade-worlds", t("Copy my worlds"), false, t("Copies only. Once a copy is opened in {version} it can't go back to an older Minecraft.", {version: result.target}));
    page.make = button("upgrade-make", t("Make upgraded copy"), function () {
      if (page.working || m.isBusy()) return page.tab.fail(t("Wait for the current job to finish first."));
      page.working = true;
      lock();
      page.tab.message(t("Working…"));
      ui.api().upgrade_make(result.id, name.value, betas.input.checked, settings.input.checked, worlds.input.checked).then(function (reply) {
        if (reply && !reply.ok) made(reply);
      }, function () { made({ ok: false }); });
    }, true);
    page.stop = stopButton(page);
    page.controls = [name, betas.input, settings.input, worlds.input];
    page.can = function () { return !!name.value.trim() && (ready || beta && betas.input.checked); };
    page.controls.forEach(function (control) { control.addEventListener("input", lock); });
    page.results.replaceChildren(
      h("div", { class: "t-text", id: "upgrade-summary", role: "status",
                 text: t("{ready} of {total} mods are ready for {version}.", {ready: ready, total: result.mods.length, version: result.target}) }),
      hint(t("Ready means the author says it supports this version. We have not tested it.")),
      h("div", { class: "t-list t-mods", tabindex: "0", role: "group", "aria-label": t("Your mods") }, result.mods.map(function (mod) {
        var versions = mod.then && mod.now ? mod.now + " → " + mod.then : mod.then || mod.now;
        return h("div", { class: "x-item" + (mod.enabled ? "" : " is-off") }, [
          h("div", { class: "x-item__main" }, [
            h("div", { class: "x-item__name", text: mod.name, title: mod.name }),
            h("div", { class: "x-item__meta", text: [mod.enabled ? "" : t("Switched off"), mod.status === "unknown" ? t("Not from Modrinth, so ask its author") : versions].filter(Boolean).join(" · ") })
          ]),
          h("span", { class: "t-state", "data-state": mod.status, text: mod.alpha ? t("Alpha only") : STATES[mod.status] })
        ]);
      })),
      ready || beta ? h("div", { class: "i-form i-block" }, [
        field(t("Name of the copy"), name), beta ? betas.node : null, settings.node, worlds.node,
        hint(t("Makes a new instance with these mods and the mods they need. {name} stays as it is.", {name: here.name})),
        row([page.stop, page.make])
      ]) : hint(t("None of them is ready yet. Try again in a few weeks."))
    );
    lock();
  }

  function lock() {
    if (!up || !up.checked || !up.make) return;
    var busy = up.working || m.isBusy();
    up.make.disabled = busy || !up.can();
    up.stop.hidden = !up.working;
    if (!up.working) up.stop.disabled = false;
    up.controls.forEach(function (control) { control.disabled = up.working; });
    up.look.disabled = up.target.disabled = busy;
  }

  function made(result) {
    if (result.entry) m.refreshVersions();
    if (!up) return;
    up.working = false;
    if (!up.checked) {
      up.results.replaceChildren();
      up.look.disabled = up.target.disabled = false;
    }
    lock();
    if (!up.tab.isOpen()) return;
    if (result.cancelled) return up.tab.message(t("Cancelled. Nothing was added."));
    if (!result.ok) return up.tab.fail(result.error);
    up.tab.message(t("{name} is ready.", {name: result.name}), "ok");
    up.checked = null;
    var select = button("upgrade-select", t("Switch to {name}", {name: result.name}), function () { m.selectInstance(result.entry, true); }, true);
    up.results.replaceChildren(report([
      result.installed === 1 ? t("1 mod came along.") : t("{count} mods came along.", {count: result.installed}),
      result.needed.length ? t("They need these, so they were added too: {names}.", {names: result.needed.join(", ")}) : "",
      result.worlds ? (result.worlds === 1 ? t("1 world was copied.") : t("{count} worlds were copied.", {count: result.worlds})) : "",
      result.links && result.links.length ? t("These packs are links to another folder, so they were not copied: {names}.", {names: result.links.join(", ")}) : ""
    ], result.skipped, t("Left out, because the game would not start with them:")), row([select]));
    select.focus();
  }

  /* ------------------------------------------------------ other launchers -- */

  var list = null; // the open page: {tab, found, working}

  function openLaunchers(tab) {
    var before = list;
    list = { tab: tab, found: before && before.working ? before.found : null, working: !!(before && before.working), picked: before && before.picked };
    list.results = h("div", { class: "i-form", id: "launchers-results" });
    list.pick = button("launchers-pick", t("Choose folder…"), ui.once(function () {
      return ui.api().launchers_pick().then(function (result) { if (result && !result.ok && !result.cancelled) found(result); });
    }));
    tab.body.append(h("div", { class: "i-form" }, [
      h("div", { class: "i-heading", text: t("Import from another launcher") }),
      hint(t("Prism Launcher, MultiMC and CurseForge. Mods, worlds, packs and settings are copied. The other launcher keeps everything, and its logins are never touched.")),
      row([list.pick])
    ]), list.results);
    if (list.found) {
      drawFound();
      return tab.message(t("Copying. This can take a while with big worlds."));
    }
    ui.api().launchers_find().then(function (result) { if (result && !result.ok) found(result); });
  }

  function looking() {
    if (!list || list.working || !list.tab.isOpen()) return;
    list.found = null;
    list.results.replaceChildren();
    list.tab.message(t("Looking for instances…"));
  }

  function found(result) {
    if (!list || list.working || !list.tab.isOpen()) return;
    if (!result.ok) return list.tab.fail(result.error);
    list.tab.message("");
    if (!result.instances.length) {
      list.results.replaceChildren(h("div", { class: "x-empty", text: result.chosen
        ? t("No instances in that folder. Choose the launcher's own folder, or the one its instances are in.")
        : t("None of these launchers was found. If you have one, choose its folder.") }));
      return;
    }
    list.found = result;
    drawFound();
  }

  function drawFound() {
    var page = list;
    var rows = page.found.instances;
    page.boxes = rows.map(function (item, at) {
      return h("input", { type: "checkbox", class: "x-check", value: String(at), checked: page.working && page.picked.indexOf(at) >= 0, disabled: !!item.problem, "aria-label": item.name });
    });
    page.go = button("launchers-import", "", function () {
      if (page.working || m.isBusy()) return page.tab.fail(t("Wait for the current job to finish first."));
      page.picked = chosen();
      page.working = true;
      lockFound();
      page.tab.message(t("Copying. This can take a while with big worlds."));
      ui.api().launchers_import(page.found.id, page.picked).then(function (reply) {
        if (reply && !reply.ok) imported(reply);
      }, function () { imported({ ok: false }); });
    }, true);
    page.stop = button("launchers-cancel", t("Cancel"), function () { page.stop.disabled = true; ui.api().transfer_cancel(); });
    page.results.replaceChildren(
      h("div", { class: "t-list" }, rows.map(function (item, at) {
        page.boxes[at].addEventListener("change", lockFound);
        var facts = [LOADERS[item.loader] + (item.loaderVersion ? " " + item.loaderVersion : "") + " · " + item.version];
        if (item.memoryMb) facts.push(t("{number} GB RAM", {number: (item.memoryMb / 1024).toFixed(1)}));
        var inside = [item.mods === 1 ? t("1 mod") : t("{count} mods", {count: item.mods}),
                      item.worlds === 1 ? t("1 world") : t("{count} worlds", {count: item.worlds}), size(item.size)];
        return h("label", { class: "x-item x-item--check" + (item.problem ? " is-off" : "") }, [
          page.boxes[at],
          item.icon ? h("img", { class: "instance-icon t-icon", src: item.icon, alt: "" }) : null,
          h("div", { class: "x-item__main" }, [
            h("div", { class: "x-item__name", text: item.name, title: item.name }),
            hint(item.problem ? item.launcher + " · " + item.problem : [item.launcher].concat(facts, inside).join(" · ")),
            item.altered ? h("div", { class: "x-hint i-warning", text: t("It also changes Minecraft itself. Those changes don't come along.") }) : null,
            item.leftOut.length ? h("div", { class: "x-hint i-warning", text: t("These are links to other folders and don't come along: {names}", {names: item.leftOut.slice(0, 5).join(", ")}) }) : null
          ])
        ]);
      })),
      row([page.stop, page.go])
    );
    lockFound();
  }

  function chosen() {
    return list.boxes.filter(function (box) { return box.checked && !box.disabled; }).map(function (box) { return Number(box.value); });
  }

  function lockFound() {
    if (!list) return;
    var busy = list.working || m.isBusy();
    list.pick.disabled = busy;
    if (!list.found || !list.boxes) return;
    list.boxes.forEach(function (box, at) { box.disabled = list.working || !!list.found.instances[at].problem; });
    var picked = chosen().length;
    if (!list.working) list.go.textContent = picked === 1 ? t("Import 1 instance") : t("Import {count} instances", {count: picked});
    list.go.disabled = busy || !picked;
    list.go.hidden = list.working;
    list.stop.hidden = !list.working;
    if (!list.working) list.stop.disabled = false;
    list.results.classList.toggle("is-locked", list.working);
  }

  function imported(result) {
    var done = result.imported || [];
    if (done.length) m.refreshVersions();
    if (!list) return;
    list.working = false;
    lockFound();
    if (!list.tab.isOpen()) return;
    if (!result.ok) list.tab.fail(result.error);
    else if (result.cancelled) list.tab.message(done.length ? t("Cancelled. What was finished before stays.") : t("Cancelled. Nothing was added."));
    else list.tab.message(t("Import finished."), "ok");
    if (!done.length && !(result.failed || []).length) return;
    list.found = null;
    list.results.replaceChildren.apply(list.results, [report(
      [done.length ? t("Added: {names}.", {names: done.map(function (entry) { return entry.name; }).join(", ")}) : ""],
      result.failed || [], t("Not imported:"))].concat(done.length === 1 ? row([button("launchers-select", t("Switch to {name}", {name: done[0].name}), function () {
        m.selectInstance(done[0], true);
      }, true)]) : []));
  }

  window.__maestro.upgrade = { onChecked: checked, onComplete: made };
  window.__maestro.launchers = { onLooking: looking, onFound: found, onComplete: imported };
  window.addEventListener("maestro-busy", function () { lock(); lockFound(); });

  window.MaestroTransfer = {
    settingsPicker: settingsPicker,
    pages: { settings: { open: openSettings }, upgrade: { open: openUpgrade }, launchers: { open: openLaunchers } }
  };
})();
