// Mods manager, modpack import and servers tab.
//
// Loaded after app.js and built entirely from here, so index.html and
// app.js stay untouched: two rail items (Mods, Servers) go in before
// Settings, and their panels are appended to <body>. Python's side is
// gui_web/api_extra.py; it pushes into window.__maestro.modManager,
// .packImport and .serverList.
//
// Panels behave like Content/Settings/About: one open at a time, a click
// outside or Escape closes, and opening one of ours closes theirs (their
// document click handler sees the click on our rail item and closes itself).
(function () {
  "use strict";
  var t = window.MaestroText.t;

  var SVG_NS = "http://www.w3.org/2000/svg";

  /* ------------------------------------------------------------- helpers */

  function api() {
    var bridge = window.Maestro.bridge;
    return bridge.mods_list ? bridge : null;
  }

  function h(tag, attrs, children) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (key) {
      var value = attrs[key];
      if (value === null || value === undefined || value === false) return;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = value;
      else if (key.indexOf("on") === 0) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? "" : value);
    });
    (children || []).forEach(function (child) {
      if (child === null || child === undefined) return;
      node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
    });
    return node;
  }

  function icon(shapes, size) {
    var svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.5");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    if (size) {
      svg.setAttribute("width", size);
      svg.setAttribute("height", size);
    }
    shapes.forEach(function (shape) {
      var el = document.createElementNS(SVG_NS, shape[0]);
      Object.keys(shape[1]).forEach(function (k) {
        el.setAttribute(k, shape[1][k]);
      });
      svg.appendChild(el);
    });
    return svg;
  }

  var ICONS = {
    instances: [
      ["rect", { x: "3", y: "3", width: "7", height: "7", rx: "1.5" }],
      ["rect", { x: "14", y: "3", width: "7", height: "7", rx: "1.5" }],
      ["rect", { x: "3", y: "14", width: "7", height: "7", rx: "1.5" }],
      ["path", { d: "M14 17.5h7m-3.5-3.5v7" }]
    ],
    mods: [
      ["path", { d: "M21 16V8l-9-5-9 5v8l9 5 9-5z" }],
      ["polyline", { points: "3.3 7 12 12 20.7 7" }],
      ["line", { x1: "12", y1: "22", x2: "12", y2: "12" }]
    ],
    servers: [
      ["rect", { x: "3", y: "4", width: "18", height: "7", rx: "2" }],
      ["rect", { x: "3", y: "13", width: "18", height: "7", rx: "2" }],
      ["line", { x1: "7", y1: "7.5", x2: "7.01", y2: "7.5" }],
      ["line", { x1: "7", y1: "16.5", x2: "7.01", y2: "16.5" }]
    ],
    friends: [
      ["circle", { cx: "9", cy: "8", r: "3.5" }],
      ["path", { d: "M2.5 20c0-3.6 2.9-6 6.5-6s6.5 2.4 6.5 6" }],
      ["path", { d: "M15.5 4.8a3.5 3.5 0 0 1 0 6.4M17.5 14.4c2.4.7 4 2.8 4 5.6" }]
    ],
    block: [
      ["circle", { cx: "12", cy: "12", r: "8.5" }],
      ["line", { x1: "6", y1: "6", x2: "18", y2: "18" }]
    ],
    trash: [
      ["polyline", { points: "4 7 20 7" }],
      ["path", { d: "M9 7V4.5h6V7" }],
      ["path", { d: "M6.5 7l1 13h9l1-13" }]
    ],
    up: [["polyline", { points: "6 15 12 9 18 15" }]],
    down: [["polyline", { points: "6 9 12 15 18 9" }]],
    edit: [["path", { d: "M4 20h4L19 9l-4-4L4 16v4z" }]],
    back: [["polyline", { points: "15 6 9 12 15 18" }]]
  };

  function iconButton(name, label, onclick) {
    return h("button", { class: "x-icon-button", type: "button", title: label, "aria-label": label, onclick: onclick }, [
      icon(ICONS[name])
    ]);
  }

  function maestro() {
    return window.Maestro || null;
  }

  function isBusy() {
    var m = maestro();
    return !!(m && typeof m.isBusy === "function" && m.isBusy());
  }

  // Selected version + variant: the page's own, through the contract; the
  // last one Python heard about otherwise.
  function currentSelection() {
    var m = maestro();
    if (m && typeof m.selection === "function") {
      var s = m.selection() || {};
      return Promise.resolve({ version: s.version || "", variant: s.variant || "" });
    }
    var bridge = api();
    if (!bridge) return Promise.resolve({ version: "", variant: "" });
    return bridge.extra_selection().then(function (r) {
      return { version: (r && r.version) || "", variant: (r && r.variant) || "" };
    });
  }

  function memoryMb() {
    var m = maestro();
    return m && typeof m.memoryMb === "function" ? m.memoryMb() : 2048;
  }

  // The shared status line under Play.
  function shared(kind, text) {
    var m = maestro();
    var name = { error: "showError", notice: "showNotice", result: "showResult" }[kind];
    if (m && typeof m[name] === "function") {
      m[name](text);
      return;
    }
    var job = window.__maestro && window.__maestro.job;
    var fallback = { error: "onError", notice: "onNotice", result: "onResult" }[kind];
    if (job && typeof job[fallback] === "function") job[fallback](text);
  }

  function refreshVersions() {
    var m = maestro();
    if (m && typeof m.refreshVersions === "function") {
      m.refreshVersions();
      return;
    }
    var bridge = api();
    if (bridge && bridge.list_versions) bridge.list_versions();
  }

  function noBridge(target) {
    setMessage(target, t("This needs the launcher window, not a plain browser preview."), "error");
  }

  function setMessage(node, text, tone) {
    node.textContent = text || "";
    node.hidden = !text;
    if (tone) node.setAttribute("data-tone", tone);
    else node.removeAttribute("data-tone");
  }

  // For a button that opens a Windows dialog: a double click opened two of them.
  function once(action) {
    var waiting = false;
    return function () {
      if (waiting) return;
      var answer = action.apply(this, arguments);
      if (!answer) return;
      waiting = true;
      function done() { waiting = false; }
      answer.then(done, done);
    };
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function initial(text) {
    var t = (text || "?").replace(/[^A-Za-z0-9]/g, "");
    return (t[0] || "?").toUpperCase();
  }

  function thumb(url, label, safePrefix) {
    var box = h("div", { class: "x-thumb", "aria-hidden": "true" }, [initial(label)]);
    var ok = url && (safePrefix ? url.indexOf(safePrefix) === 0 : /^(https:|data:image\/)/.test(url));
    if (ok) {
      var img = h("img", { alt: "", loading: "lazy", decoding: "async", src: url });
      img.addEventListener("error", function () {
        img.remove();
      });
      box.appendChild(img);
    }
    return box;
  }

  function progressBlock(onCancel) {
    var fill = h("span", { class: "x-progress__fill" });
    var status = h("span", { class: "x-progress__status" });
    var cancel = h("button", { class: "x-button x-button--small", type: "button", text: t("Cancel"), onclick: onCancel });
    var block = h("div", { class: "x-progress", hidden: true }, [
      h("div", { class: "x-progress__bar" }, [fill]),
      h("div", { class: "x-progress__row" }, [status, cancel])
    ]);
    return {
      node: block,
      cancel: cancel,
      show: function (text, percent) {
        block.hidden = false;
        cancel.disabled = false;
        status.textContent = text || "";
        fill.style.transform = "scaleX(" + Math.max(0, Math.min(100, percent || 0)) / 100 + ")";
      },
      hide: function () {
        block.hidden = true;
        fill.style.transform = "scaleX(0)";
      }
    };
  }

  function stopJob(progress, call, message) {
    progress.cancel.disabled = true;
    call.then(function (r) {
      if (r && r.ok) return;
      progress.cancel.disabled = false;
      setMessage(message, (r && r.error) || t("Couldn't cancel. Try again."), "error");
    });
  }

  /* --------------------------------------------------------- rail + panels */

  var rail = document.querySelector("nav.rail");
  var settingsToggle = document.getElementById("settings-toggle");
  var panels = {};

  function railItem(id, label, iconName, panelId) {
    var button = h(
      "button",
      {
        class: "rail__item",
        id: id,
        type: "button",
        "aria-haspopup": "dialog",
        "aria-expanded": "false",
        "aria-controls": panelId
      },
      [icon(ICONS[iconName]), h("span", { class: "rail__item-label", text: label })]
    );
    if (rail) rail.insertBefore(button, settingsToggle && settingsToggle.parentNode === rail ? settingsToggle : null);
    return button;
  }

  function registerPanel(name, toggle, panel, onOpen) {
    panel.setAttribute("role", "dialog");
    panels[name] = { toggle: toggle, panel: panel, onOpen: onOpen };
    document.body.appendChild(panel);
    toggle.addEventListener("click", function () {
      // Not stopped: app.js's own document click handler sees this and
      // closes whichever of its panels is open.
      if (panel.hidden) openPanel(name);
      else closePanel(name);
    });
  }

  function openPanel(name) {
    Object.keys(panels).forEach(function (other) {
      if (other !== name) closePanel(other);
    });
    var entry = panels[name];
    entry.panel.hidden = false;
    entry.toggle.setAttribute("aria-expanded", "true");
    if (entry.onOpen) entry.onOpen();
  }

  function closePanel(name) {
    var entry = panels[name];
    if (!entry || entry.panel.hidden) return;
    entry.panel.hidden = true;
    entry.toggle.setAttribute("aria-expanded", "false");
  }

  function anyOpen() {
    return Object.keys(panels).some(function (n) {
      return !panels[n].panel.hidden;
    });
  }

  // Keyboard activation should enter the opened panel rather than continuing
  // through the rail. Pointer users keep their current scroll position.
  document.addEventListener("click", function (event) {
    if (event.detail !== 0) return;
    var trigger = event.target.closest("button[aria-controls]");
    if (!trigger || trigger.id === "version-toggle") return;
    var target = document.getElementById(trigger.getAttribute("aria-controls"));
    if (!target) return;
    setTimeout(function () {
      if (target.hidden || target.contains(document.activeElement) ||
          document.querySelector(".report:not([hidden])")) return;
      var first = Array.from(target.querySelectorAll("button:enabled,input:enabled,select:enabled"))
        .find(function (node) { return node.getClientRects().length; });
      if (first) first.focus({preventScroll: true});
    }, 0);
  }, true);

  // Capture phase: runs before app.js's toggles stop their click from
  // bubbling, and before a re-render can detach the clicked element.
  document.addEventListener(
    "click",
    function (event) {
      Object.keys(panels).forEach(function (name) {
        var entry = panels[name];
        if (entry.panel.hidden) return;
        if (entry.panel.contains(event.target) || entry.toggle.contains(event.target)) return;
        if (event.target.closest(".report, .invite")) return;
        closePanel(name);
      });
    },
    true
  );

  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape" || !anyOpen()) return;
    if (event.defaultPrevented) return;
    Object.keys(panels).forEach(function (name) {
      if (!panels[name].panel.hidden) {
        closePanel(name);
        panels[name].toggle.focus();
      }
    });
  });

  // While one of our panels is open, a file dropped anywhere but our own
  // drop areas must not become the background image (app.js only knows
  // about its own panels). Our drop areas are left alone: pywebview's handler
  // there takes the drop and stops it.
  ["dragenter", "dragover", "drop"].forEach(function (type) {
    window.addEventListener(
      type,
      function (event) {
        if (!anyOpen()) return;
        var zone = document.getElementById("xpack-dropzone");
        if (zone && zone.contains(event.target) && !panels.mods.panel.hidden) return;
        if (event.target.closest && event.target.closest("#worlds-drop")) return; // worlds.js keeps it there.
        event.preventDefault();
        event.stopPropagation();
      },
      true
    );
  });

  /* ============================================================ MODS PANEL */

  var mods = {
    key: null,
    selection: null,
    running: false,
    view: "list"
  };

  var modsTitle = h("div", { class: "x-panel__subtitle", text: "" });
  var modsMessage = h("div", { class: "x-note", hidden: true });
  var modsList = h("div", { class: "x-list" });
  var modsSummary = h("div", { class: "x-summary", hidden: true });
  var modsProgress = progressBlock(function () {
    var bridge = api();
    if (!bridge) return;
    stopJob(modsProgress, bridge.mods_cancel(), modsMessage);
  });
  var refreshModsButton = h("button", { class: "x-button", type: "button", text: t("Refresh"), onclick: function () { loadMods(); } });
  var checkButton = h("button", { class: "x-button", type: "button", text: t("Check for updates"), onclick: checkUpdates });
  var updateButton = h("button", { class: "x-button x-button--primary", type: "button", text: t("Update all"), onclick: updateAll });
  var badmodButton = h("button", {
    class: "x-button", id: "mods-badmod", type: "button", text: t("Find the bad mod"), hidden: true,
    title: t("Switches half of your mods off at a time until the one that crashes is found"),
    onclick: function () {
      setModsControls(false);
      window.__maestro.badmod.open(mods.selection).then(function (r) {
        setModsControls(true);
        if (r && r.ok) loadMods();
        else setMessage(modsMessage, (r && r.error) || t("Could not start looking."), "error");
      });
    }
  });
  window.addEventListener("maestro-mods-changed", function () { if (!modsPanel.hidden) loadMods(); });
  var undoButton = h("button", {
    class: "x-button", id: "mods-undo", type: "button", text: t("Undo last update"), hidden: true,
    title: t("Puts back the versions the last Update all replaced"), onclick: undoUpdate
  });
  var importButton = h("button", { class: "x-button x-button--wide", type: "button", text: t("Import modpack…"), onclick: function () { showModsView("import"); } });

  // Off unless asked for: Update all otherwise keeps stable mods on stable builds.
  var BETA_KEY = "maestro.modBetas";
  function wantsBetas() {
    try { return window.localStorage.getItem(BETA_KEY) === "1"; } catch (e) { return false; }
  }
  var betaToggle = h("button", {
    class: "x-switch-row", id: "mods-betas", type: "button", role: "switch", "aria-checked": String(wantsBetas()),
    title: t("Mods that already are a beta get newer betas either way")
  }, [
    h("span", { text: t("Include beta versions when updating") }),
    h("span", { class: "x-switch", "aria-hidden": "true" })
  ]);
  betaToggle.addEventListener("click", function () {
    var on = betaToggle.getAttribute("aria-checked") !== "true";
    betaToggle.setAttribute("aria-checked", String(on));
    try { window.localStorage.setItem(BETA_KEY, on ? "1" : "0"); } catch (e) { /* this session only */ }
  });
  function includeBetas() {
    return betaToggle.getAttribute("aria-checked") === "true";
  }

  var modsListView = h("div", { class: "x-view" }, [
    h("div", { class: "x-toolbar" }, [refreshModsButton, checkButton, updateButton, undoButton, badmodButton]),
    modsMessage,
    modsProgress.node,
    modsSummary,
    modsList,
    h("div", { class: "x-footer" }, [betaToggle, importButton])
  ]);

  /* --- modpack import view --- */

  var pack = { preview: null, installing: false };
  var packMessage = h("div", { class: "x-note", hidden: true });
  var packInput = h("input", {
    class: "x-input",
    type: "text",
    placeholder: t("Modrinth link or name, or a friend's mod list"),
    autocomplete: "off",
    spellcheck: "false"
  });
  var packLookupButton = h("button", { class: "x-button", type: "button", text: t("Look up"), onclick: function () { lookupPack(packInput.value); } });
  packInput.addEventListener("keydown", function (event) {
    if (event.key === "Enter") lookupPack(packInput.value);
  });
  var packDropzone = h("div", { class: "x-dropzone", id: "xpack-dropzone" }, [
    h("div", { text: t("Drop a .mrpack file here") }),
    h("button", { class: "x-button x-button--small", type: "button", text: t("Choose file…"), onclick: once(choosePackFile) })
  ]);
  ["dragenter", "dragover"].forEach(function (t) {
    packDropzone.addEventListener(t, function () { packDropzone.classList.add("is-active"); });
  });
  ["dragleave", "drop"].forEach(function (t) {
    packDropzone.addEventListener(t, function () { packDropzone.classList.remove("is-active"); });
  });

  var previewIcon = h("div", { class: "x-preview__icon" });
  var previewTitle = h("div", { class: "x-preview__title" });
  var previewMeta = h("div", { class: "x-preview__meta" });
  var previewDescription = h("div", { class: "x-preview__description" });
  var packVersionSelect = h("select", { class: "x-select", "aria-label": t("Modpack version") });
  var optionalToggle = h("button", { class: "x-switch-row", type: "button", role: "switch", "aria-checked": "true" }, [
    h("span", { text: t("Include optional mods") }),
    h("span", { class: "x-switch", "aria-hidden": "true" })
  ]);
  optionalToggle.addEventListener("click", function () {
    optionalToggle.setAttribute("aria-checked", optionalToggle.getAttribute("aria-checked") === "true" ? "false" : "true");
  });
  var packInstallButton = h("button", { class: "x-button x-button--primary x-button--wide", type: "button", text: t("Install"), onclick: installPack });
  var packProgress = progressBlock(function () {
    var bridge = api();
    if (!bridge) return;
    stopJob(packProgress, bridge.packs_cancel(), packMessage);
  });
  var packPreview = h("div", { class: "x-preview", hidden: true }, [
    h("div", { class: "x-preview__head" }, [previewIcon, h("div", { class: "x-preview__text" }, [previewTitle, previewMeta])]),
    previewDescription,
    h("label", { class: "x-label", text: t("Version") }),
    packVersionSelect,
    optionalToggle,
    packInstallButton
  ]);

  var modsImportView = h("div", { class: "x-view", hidden: true }, [
    h("div", { class: "x-scroll" }, [
      packDropzone,
      h("div", { class: "x-label", text: t("Or paste a Modrinth modpack") }),
      h("div", { class: "x-row" }, [packInput, packLookupButton]),
      packMessage,
      packPreview,
      packProgress.node
    ])
  ]);

  var modsBack = iconButton("back", t("Back to mods"), function () { showModsView("list"); });
  modsBack.hidden = true;
  var modsHeading = h("div", { class: "x-panel__title", text: t("Mods") });

  var modsToggle = railItem("mods-toggle", t("Mods"), "mods", "mods-panel");
  var modsPanel = h("div", { class: "x-panel", id: "mods-panel", role: "dialog", "aria-label": t("Mods"), hidden: true }, [
    h("div", { class: "x-panel__header" }, [modsBack, h("div", { class: "x-panel__heading" }, [modsHeading, modsTitle])]),
    modsListView,
    modsImportView
  ]);
  registerPanel("mods", modsToggle, modsPanel, function () {
    // Back to the list each time (the selection may have changed), unless
    // a modpack install is still running in the import view.
    if (!pack.installing) showModsView("list");
  });

  function showModsView(view) {
    mods.view = view;
    modsListView.hidden = view !== "list";
    modsImportView.hidden = view !== "import";
    modsBack.hidden = view === "list";
    modsHeading.textContent = view === "list" ? t("Mods") : t("Import modpack");
    if (view === "list") {
      loadMods();
    } else {
      modsTitle.textContent = t("Adds a new version you can pick beside Play");
      packInput.focus();
    }
  }

  function setModsControls(enabled) {
    [refreshModsButton, checkButton, updateButton, undoButton, badmodButton].forEach(function (b) {
      b.disabled = !enabled;
    });
  }

  function loadMods(keepSummary) {
    var bridge = api();
    if (!bridge) {
      noBridge(modsMessage);
      return;
    }
    if (!keepSummary) modsSummary.hidden = true;
    currentSelection().then(function (selection) {
      var key = selection.version + "|" + selection.variant;
      if (key !== mods.key) {
        clear(modsList);
        modsSummary.hidden = true;
        setModsControls(false);
        modsProgress.hide();
      }
      mods.selection = selection;
      mods.key = key;
      if (!selection.variant) {
        modsTitle.textContent = "";
        clear(modsList);
        setModsControls(false);
        refreshModsButton.disabled = false;
        setMessage(modsMessage, t("Pick a version beside Play first, then open Mods again."), "info");
        return;
      }
      setMessage(modsMessage, t("Loading mods…"), "info");
      bridge.mods_list(selection.version, selection.variant).then(function (r) {
        if (!r || !r.ok) window.__maestro.modManager.onError({
          key: key, message: (r && r.error) || t("Couldn't load mods. Click Refresh to try again.")
        });
      });
    });
  }

  function modRow(mod) {
    var toggle = h("button", {
      class: "x-switch-button",
      type: "button",
      role: "switch",
      "aria-checked": mod.enabled ? "true" : "false",
      "aria-label": t(mod.enabled ? "Disable {name}" : "Enable {name}", {name: mod.name}),
      title: mod.enabled ? t("On -- click to turn off") : t("Off -- click to turn on")
    }, [h("span", { class: "x-switch", "aria-hidden": "true" })]);
    toggle.addEventListener("click", function () {
      setModEnabled(mod, !mod.enabled, toggle);
    });
    var tag = h("span", { class: "x-tag" + (mod.modrinth ? "" : " x-tag--local"), text: mod.modrinth ? "Modrinth" : t("Local file") });
    var meta = [mod.version, mod.fileName].filter(Boolean).join(" · ");
    return h("div", { class: "x-item" + (mod.enabled ? "" : " is-off") }, [
      thumb(mod.iconUrl, mod.name),
      h("div", { class: "x-item__main" }, [
        h("div", { class: "x-item__title" }, [h("span", { class: "x-item__name", text: mod.name, title: mod.name }), tag]),
        h("div", { class: "x-item__meta", text: meta, title: meta })
      ]),
      toggle,
      iconButton("trash", t("Delete {name}", {name: mod.name}), function () { deleteMod(mod); })
    ]);
  }

  function guardModChange() {
    if (mods.running) {
      setMessage(modsMessage, t("Close Minecraft first -- mods can't be changed while the game using them is running. Then try again."), "error");
      return false;
    }
    return true;
  }

  function setModEnabled(mod, enabled, toggle) {
    var bridge = api();
    if (!bridge || !guardModChange()) return;
    toggle.disabled = true;
    bridge.mods_set_enabled(mods.selection.version, mods.selection.variant, mod.fileName, enabled).then(function (r) {
      toggle.disabled = false;
      if (!r || !r.ok) {
        setMessage(modsMessage, (r && r.error) || t("Couldn't change that mod."), "error");
        return;
      }
      loadMods();
    });
  }

  var deletingMod = false;

  function deleteMod(mod) {
    var bridge = api();
    // One at a time: a double click used to open two confirmation boxes.
    if (!bridge || deletingMod || !guardModChange()) return;
    deletingMod = true;
    bridge.mods_delete(mods.selection.version, mods.selection.variant, mod.fileName, mod.name).then(function (r) {
      deletingMod = false;
      if (r && r.cancelled) return;
      if (!r || !r.ok) {
        setMessage(modsMessage, (r && r.error) || t("Couldn't delete that mod."), "error");
        return;
      }
      shared("result", t(r.recycled ? "{name} moved to the Recycle Bin." : "{name} deleted.", {name: mod.name}));
      loadMods();
    });
  }

  function checkUpdates() {
    var bridge = api();
    if (!bridge || !mods.selection) return;
    modsSummary.hidden = true;
    checkButton.disabled = true;
    setMessage(modsMessage, t("Checking Modrinth for updates…"), "info");
    bridge.mods_check_updates(mods.selection.version, mods.selection.variant, includeBetas()).then(function (r) {
      if (!r || !r.ok) {
        checkButton.disabled = false;
        setMessage(modsMessage, (r && r.error) || t("Couldn't check for updates."), "error");
      }
    });
  }

  function updateAll() {
    var bridge = api();
    if (!bridge || !mods.selection || !guardModChange()) return;
    if (isBusy()) {
      setMessage(modsMessage, t("Something else is still running. Wait for it to finish, then try again."), "error");
      return;
    }
    modsSummary.hidden = true;
    setMessage(modsMessage, "", null);
    // A worker can finish before pywebview resolves the start request.
    setModsControls(false);
    modsProgress.show(t("Starting…"), 0);
    bridge.mods_update_all(mods.selection.version, mods.selection.variant, includeBetas()).then(function (r) {
      if (!r || !r.ok) {
        modsProgress.hide();
        setModsControls(true);
        setMessage(modsMessage, (r && r.error) || t("Couldn't start the update."), "error");
      }
    });
  }

  function undoUpdate() {
    var bridge = api();
    if (!bridge || !mods.selection || !guardModChange()) return;
    setModsControls(false);
    modsSummary.hidden = true;
    setMessage(modsMessage, t("Putting the previous versions back…"), "info");
    var key = mods.key;
    bridge.mods_undo_update(mods.selection.version, mods.selection.variant).then(function (r) {
      if (mods.key !== key) return;
      setModsControls(true);
      if (!r || !r.ok) {
        setMessage(modsMessage, (r && r.error) || t("Couldn't undo the update."), "error");
        return;
      }
      showSummary({ text: r.text });
      loadMods(true);
    });
  }

  function showSummary(payload) {
    clear(modsSummary);
    modsSummary.appendChild(h("div", { class: "x-summary__text", text: payload.text }));
    [
      [t("Updated"), payload.updated],
      [t("Failed"), payload.failed],
      [t("Skipped (not from Modrinth)"), payload.skipped]
    ].forEach(function (pair) {
      if (!pair[1] || !pair[1].length) return;
      modsSummary.appendChild(h("div", { class: "x-summary__heading", text: pair[0] }));
      modsSummary.appendChild(
        h("ul", { class: "x-summary__list" }, pair[1].map(function (line) { return h("li", { text: line }); }))
      );
    });
    modsSummary.hidden = false;
  }

  window.__maestro = window.__maestro || {};
  window.__maestro.modManager = {
    onList: function (payload) {
      if (payload.key !== mods.key) return;
      mods.running = !!payload.running;
      modsTitle.textContent = payload.title;
      var scrolled = modsList.scrollTop;
      clear(modsList);
      setModsControls(true);
      undoButton.hidden = !payload.undo;
      badmodButton.hidden = !payload.mods.some(function (mod) { return mod.enabled; }) && !payload.badmod;
      badmodButton.textContent = payload.badmod ? t("Go on finding the bad mod") : t("Find the bad mod");
      var notes = [];
      if (payload.running) notes.push(t("Minecraft is running with these mods. Close it to change them."));
      if (payload.offline) notes.push(payload.offlineMessage);
      if (!payload.mods.length) {
        modsList.appendChild(
          h("div", { class: "x-empty", text: t("No mods yet. Add some from Content, or import a modpack below.") })
        );
        checkButton.disabled = true;
        updateButton.disabled = true;
      } else {
        payload.mods.forEach(function (mod) {
          modsList.appendChild(modRow(mod));
        });
      }
      if (payload.offline) {
        checkButton.disabled = true;
        updateButton.disabled = true;
      }
      setMessage(modsMessage, notes.join(" "), payload.offline || payload.running ? "warn" : null);
      modsList.scrollTop = scrolled; // Switching one mod off must not lose the place in a long list.
    },
    onError: function (payload) {
      if (payload.key !== mods.key) return;
      clear(modsList);
      undoButton.hidden = badmodButton.hidden = true;
      setModsControls(false);
      refreshModsButton.disabled = false;
      modsTitle.textContent = payload.vanilla ? "Vanilla" : "";
      setMessage(modsMessage, payload.message, payload.vanilla ? "info" : "error");
    },
    onUpdates: function (payload) {
      if (payload.key !== mods.key) return;
      checkButton.disabled = false;
      var n = payload.available.length;
      var text = n
        ? (n === 1 ? t("{n} update available: {available}. Press Update all to install.", {n: n, available: payload.available.map(function (u) { return u.fileName + " → " + (u.newVersion || u.newFileName); }).join(", ")}) : t("{n} updates available: {available}. Press Update all to install.", {n: n, available: payload.available.map(function (u) { return u.fileName + " → " + (u.newVersion || u.newFileName); }).join(", ")}))
        : t("Everything from Modrinth is up to date.");
      if (payload.untracked) text += " " + t("{count} mod(s) aren't from Modrinth and can't be checked.", {count: payload.untracked});
      setMessage(modsMessage, text, n ? "warn" : "info");
    },
    onUpdatesError: function (payload) {
      if (payload.key !== mods.key) return;
      checkButton.disabled = false;
      setMessage(modsMessage, payload.message, "error");
    },
    onProgress: function (payload) {
      if (payload.key !== mods.key) return;
      modsProgress.show(maestro().progressText(payload), payload.percent);
    },
    onUpdateDone: function (payload) {
      modsProgress.hide();
      if (payload.key !== mods.key) return;
      setModsControls(true);
      showSummary(payload);
      loadMods(true);
    },
    onUpdateFailed: function (payload) {
      modsProgress.hide();
      if (payload.key !== mods.key) return;
      setModsControls(true);
      setMessage(modsMessage, payload.message, "error");
    }
  };

  /* --- modpack import logic --- */

  function choosePackFile() {
    var bridge = api();
    if (!bridge) {
      noBridge(packMessage);
      return;
    }
    return bridge.packs_pick_file().then(function (r) {
      if (r && r.cancelled) return;
      if (!r || !r.ok) {
        setMessage(packMessage, (r && r.error) || t("Couldn't open the file picker."), "error");
        return;
      }
      lookupPack(r.path);
    });
  }

  function lookupPack(text, sender) {
    var bridge = api();
    if (!bridge) {
      noBridge(packMessage);
      return;
    }
    if (pack.installing) return;
    packPreview.hidden = true;
    pack.preview = null;
    setMessage(packMessage, t("Looking up the modpack…"), "info");
    bridge.packs_lookup(text || "", sender || "").then(function (r) {
      if (!r || !r.ok) setMessage(packMessage, (r && r.error) || t("Couldn't look that up."), "error");
    });
  }

  function installPack() {
    var bridge = api();
    var preview = pack.preview;
    if (!bridge || !preview || pack.installing) return;
    var request = preview.kind === "file"
      ? { kind: "file", path: preview.path }
      : { kind: "modrinth", versionId: packVersionSelect.value };
    var includeOptional = optionalToggle.getAttribute("aria-checked") === "true";
    // Off before the call, not after it answers: a double click used to send
    // a second install whose "still running" error then sat under the first.
    setPackInstalling(true);
    setMessage(packMessage, "", null);
    packProgress.show(t("Starting…"), 0);
    bridge.packs_install(request, includeOptional).then(function (r) {
      if (!r || !r.ok) {
        setPackInstalling(false);
        packProgress.hide();
        setMessage(packMessage, (r && r.error) || t("Couldn't start the install."), "error");
      }
    });
  }

  function setPackInstalling(on) {
    pack.installing = on;
    packInstallButton.disabled = on;
    packLookupButton.disabled = on;
    packInput.disabled = on;
    packVersionSelect.disabled = on || packVersionSelect.options.length < 2;
    packDropzone.querySelector("button").disabled = on;
    modsBack.disabled = on;
  }

  window.__maestro.packImport = {
    onFileDropped: function (payload) {
      if (payload.extra) setMessage(packMessage, t("Only one modpack at a time -- using the first file."), "warn");
      lookupPack(payload.path);
    },
    onPreview: function (payload) {
      pack.preview = payload;
      setMessage(packMessage, "", null);
      clear(previewIcon);
      previewIcon.appendChild(thumb(payload.iconUrl, payload.title));
      previewTitle.textContent = payload.title;
      previewMeta.textContent = payload.kind === "file"
        ? "Minecraft " + payload.minecraftVersion + " · " + payload.loader +
          (payload.optionalCount ? " · " + t("{count} optional file(s)", {count: payload.optionalCount}) : "")
        : t("From Modrinth");
      previewDescription.textContent = payload.description || "";
      previewDescription.hidden = !payload.description;
      clear(packVersionSelect);
      payload.versions.forEach(function (v, i) {
        var option = h("option", { value: v.id, text: v.label });
        if (i === payload.selected) option.selected = true;
        packVersionSelect.appendChild(option);
      });
      packVersionSelect.disabled = payload.versions.length < 2;
      packPreview.hidden = false;
    },
    onProgress: function (payload) {
      packProgress.show(maestro().progressText(payload), payload.percent);
    },
    onInstalled: function (payload) {
      setPackInstalling(false);
      packProgress.hide();
      packPreview.hidden = true;
      pack.preview = null;
      packInput.value = "";
      setMessage(packMessage, t("Pack installed -- pick {name} in the version menu and press Play.", {name: payload.name}), "ok");
      refreshVersions();
    },
    onCancelled: function (payload) {
      setPackInstalling(false);
      packProgress.hide();
      setMessage(packMessage, payload.message, "info");
    },
    onError: function (payload) {
      if (payload.drop && pack.installing) return; // Not about the pack that is being installed.
      setPackInstalling(false);
      packProgress.hide();
      setMessage(packMessage, payload.message, "error");
    }
  };

  /* ========================================================= SERVERS PANEL */

  var srv = { list: [], status: {}, view: "list", editing: null, candidates: [] };

  var serversMessage = h("div", { class: "x-note", hidden: true });
  var serversList = h("div", { class: "x-list" });
  var refreshServersButton = h("button", { class: "x-button", type: "button", text: t("Refresh"), onclick: function () { pingServers(); } });
  var serversListView = h("div", { class: "x-view" }, [
    h("div", { class: "x-toolbar" }, [
      h("button", { class: "x-button", type: "button", text: t("Add server"), onclick: function () { editServer(null); } }),
      h("button", { class: "x-button", type: "button", text: t("Import from Minecraft"), onclick: scanImport }),
      refreshServersButton
    ]),
    serversMessage,
    serversList
  ]);

  // Add / Edit
  var formName = h("input", { class: "x-input", type: "text", maxlength: "64", autocomplete: "off", spellcheck: "false", placeholder: t("My friends' server") });
  var formAddress = h("input", { class: "x-input", type: "text", autocomplete: "off", spellcheck: "false", placeholder: t("play.example.com or 1.2.3.4:25565") });
  var formVersion = h("select", { class: "x-select", "aria-label": t("Version to join with") });
  var formMessage = h("div", { class: "x-note", hidden: true });
  var formSave = h("button", { class: "x-button x-button--strong", type: "button", text: t("Save"), onclick: saveServer });
  var serversEditView = h("div", { class: "x-view", hidden: true }, [
    h("div", { class: "x-scroll" }, [
      h("label", { class: "x-label", text: t("Name") }), formName,
      h("label", { class: "x-label", text: t("Address") }), formAddress,
      h("label", { class: "x-label", text: t("Play it with") }), formVersion,
      h("div", { class: "x-hint", text: t("Join starts this version and connects straight to the server. Missing versions are installed first.") }),
      formMessage,
      h("div", { class: "x-row x-row--end" }, [
        h("button", { class: "x-button", type: "button", text: t("Cancel"), onclick: function () { showServersView("list"); } }),
        formSave
      ])
    ])
  ]);
  [formName, formAddress].forEach(function (input) {
    input.addEventListener("keydown", function (event) {
      if (event.key === "Enter") saveServer();
    });
  });

  // Import from Minecraft
  var importMessage = h("div", { class: "x-note", hidden: true });
  var importList = h("div", { class: "x-list" });
  var importAdd = h("button", { class: "x-button x-button--strong", type: "button", text: t("Add selected"), onclick: addImported });
  var serversImportView = h("div", { class: "x-view", hidden: true }, [
    importMessage,
    importList,
    h("div", { class: "x-footer x-row x-row--end" }, [
      h("button", { class: "x-button", type: "button", text: t("Cancel"), onclick: function () { showServersView("list"); } }),
      importAdd
    ])
  ]);

  var serversBack = iconButton("back", t("Back to servers"), function () { showServersView("list"); });
  serversBack.hidden = true;
  var serversHeading = h("div", { class: "x-panel__title", text: t("Servers") });
  var serversToggle = railItem("servers-toggle", t("Servers"), "servers", "servers-panel");
  var serversPanel = h("div", { class: "x-panel", id: "servers-panel", role: "dialog", "aria-label": t("Servers"), hidden: true }, [
    h("div", { class: "x-panel__header" }, [serversBack, h("div", { class: "x-panel__heading" }, [serversHeading])]),
    serversListView,
    serversEditView,
    serversImportView
  ]);
  registerPanel("servers", serversToggle, serversPanel, function () {
    showServersView("list");
    loadServers(true);
  });

  function showServersView(view) {
    srv.view = view;
    serversListView.hidden = view !== "list";
    serversEditView.hidden = view !== "edit";
    serversImportView.hidden = view !== "import";
    serversBack.hidden = view === "list";
    serversHeading.textContent = {
      list: t("Servers"),
      edit: srv.editing ? t("Edit server") : t("Add server"),
      import: t("Import from Minecraft")
    }[view];
  }

  function loadServers(ping) {
    var bridge = api();
    if (!bridge) {
      noBridge(serversMessage);
      return;
    }
    bridge.servers_list().then(function (r) {
      if (!r || !r.ok) {
        setMessage(serversMessage, (r && r.error) || t("Couldn't read your saved servers."), "error");
        return;
      }
      setMessage(serversMessage, "", null);
      renderServers(r.servers);
      if (ping) pingServers();
    });
  }

  function pingServers() {
    var bridge = api();
    if (!bridge || !srv.list.length) return;
    refreshServersButton.disabled = true;
    srv.list.forEach(function (s) {
      srv.status[s.id] = srv.status[s.id] ? Object.assign({}, srv.status[s.id], { pinging: true }) : { pinging: true };
    });
    renderServers(srv.list);
    bridge.servers_ping().then(function (r) {
      if (!r || !r.ok) window.__maestro.serverList.onPingError({
        message: (r && r.error) || t("Couldn't check servers. Click Refresh to try again.")
      });
    });
  }

  function renderServers(list) {
    srv.list = list || [];
    clear(serversList);
    if (!srv.list.length) {
      serversList.appendChild(
        h("div", { class: "x-empty", text: t("No saved servers yet. Press Add server, or Import from Minecraft to bring in the ones you already have.") })
      );
      return;
    }
    srv.rows = {};
    srv.list.forEach(function (server) {
      serversList.appendChild(srv.rows[server.id] = serverRow(server));
    });
  }

  // Only the rows that heard back, and never the button someone is on.
  function refreshServerRows(results) {
    srv.list.forEach(function (server) {
      var old = srv.rows && srv.rows[server.id];
      if (!old || !results[server.id]) return;
      var at = Array.prototype.indexOf.call(old.querySelectorAll("button"), document.activeElement);
      var row = srv.rows[server.id] = serverRow(server);
      old.replaceWith(row);
      if (at >= 0) row.querySelectorAll("button")[at].focus();
    });
  }

  function serverRow(server) {
    var status = srv.status[server.id] || {};
    var dotState = status.pinging ? "pinging" : status.online ? "online" : "offline";
    var stateText = status.pinging
      ? t("Checking…")
      : status.online
        ? [
            status.players_online !== null && status.players_online !== undefined
              ? t("{online}/{max} players", {online: status.players_online, max: status.players_max})
              : "",
            status.latency_ms !== null && status.latency_ms !== undefined ? t("{number} ms", {number: status.latency_ms}) : ""
          ].filter(Boolean).join(" · ")
        : status.error || (status.online === false ? t("Offline") : "");
    var motd = status.online ? status.motd || "" : "";
    var join = h("button", { class: "x-button x-button--primary x-button--small", type: "button", text: t("Join"), onclick: function () { joinServer(server); } });
    return h("div", { class: "x-item x-item--server" }, [
      thumb(status.favicon, server.name, "data:image/png;base64,"),
      h("div", { class: "x-item__main" }, [
        h("div", { class: "x-item__title" }, [
          h("span", { class: "x-dot", "data-state": dotState, "aria-hidden": "true" }),
          h("span", { class: "x-item__name", text: server.name, title: server.name })
        ]),
        h("div", { class: "x-item__meta", text: server.address + " · " + server.versionLabel, title: server.address + " · " + server.versionLabel }),
        motd ? h("div", { class: "x-item__motd", text: motd, title: motd }) : null,
        stateText ? h("div", { class: "x-item__state", text: stateText }) : null
      ]),
      h("div", { class: "x-item__actions" }, [
        join,
        h("div", { class: "x-item__tools" }, [
          iconButton("edit", t("Edit {name}", {name: server.name}), function () { editServer(server); }),
          iconButton("up", t("Move up"), function () { moveServer(server, -1); }),
          iconButton("down", t("Move down"), function () { moveServer(server, 1); }),
          iconButton("trash", t("Delete {name}", {name: server.name}), once(function () { return deleteServer(server); }))
        ])
      ])
    ]);
  }

  function editServer(server) {
    var bridge = api();
    if (!bridge) {
      noBridge(serversMessage);
      return;
    }
    var asked = srv.asked = {};
    formSave.disabled = true; // Until the versions are here, there is none to save.
    srv.editing = server;
    formName.value = server ? server.name : "";
    formAddress.value = server ? server.address : "";
    setMessage(formMessage, "", null);
    clear(formVersion);
    formVersion.appendChild(h("option", { value: "|", text: t("Loading versions…") }));
    showServersView("edit");
    formName.focus();
    Promise.all([bridge.extra_version_choices(), currentSelection()]).then(function (answers) {
      if (asked !== srv.asked) return; // Another server's form is open by now.
      formSave.disabled = false;
      var r = answers[0];
      var selection = answers[1];
      clear(formVersion);
      var choices = (r && r.ok && r.choices) || [];
      if (!r || !r.ok) setMessage(formMessage, (r && r.error) || t("Couldn't list your installed versions."), "error");
      // The server's own version first, then what is selected beside Play,
      // kept on offer even when not installed (Join installs it).
      var extras = [];
      if (server) extras.push({ version: server.version, variant: server.variant, label: server.versionLabel });
      if (selection.version && selection.variant) {
        extras.push({
          version: selection.version,
          variant: selection.variant,
          label: t("{name} {version} (selected beside Play)", {name: variantName(selection.variant), version: selection.version})
        });
      }
      var wanted = extras.length ? extras[0].version + "|" + extras[0].variant : "";
      var values = {};
      choices.concat(extras).forEach(function (c) {
        var value = c.version + "|" + c.variant;
        if (values[value]) return;
        values[value] = true;
        formVersion.appendChild(h("option", { value: value, text: c.label, selected: value === wanted }));
      });
      if (!formVersion.options.length) {
        formVersion.appendChild(h("option", { value: "|", text: t("No versions installed -- pick one beside Play first") }));
      }
    });
  }

  function variantName(variant) {
    if (variant.indexOf("pack:") === 0) return t("Modpack");
    if (variant.indexOf("instance:") === 0) return t("Instance");
    return { fabric: "Fabric", optimized: "Fabric · Optimized", vanilla: "Vanilla" }[variant] || variant;
  }

  function saveServer() {
    var bridge = api();
    if (!bridge || formSave.disabled) return;
    var parts = (formVersion.value || "|").split("|");
    var payload = {
      id: srv.editing ? srv.editing.id : null,
      name: formName.value,
      address: formAddress.value,
      version: parts[0],
      variant: parts.slice(1).join("|")
    };
    formSave.disabled = true;
    bridge.servers_save(payload).then(function (r) {
      formSave.disabled = false;
      if (!r || !r.ok) {
        setMessage(formMessage, (r && r.error) || t("Couldn't save the server."), "error");
        return;
      }
      showServersView("list");
      renderServers(r.servers);
      pingServers();
    });
  }

  function deleteServer(server) {
    var bridge = api();
    if (!bridge) return;
    return bridge.servers_delete(server.id).then(function (r) {
      if (r && r.cancelled) return;
      if (!r || !r.ok) {
        setMessage(serversMessage, (r && r.error) || t("Couldn't delete the server."), "error");
        return;
      }
      delete srv.status[server.id];
      renderServers(r.servers);
    });
  }

  function moveServer(server, delta) {
    var bridge = api();
    if (!bridge) return;
    bridge.servers_move(server.id, delta).then(function (r) {
      if (!r || !r.ok) {
        setMessage(serversMessage, (r && r.error) || t("Couldn't move the server."), "error");
        return;
      }
      renderServers(r.servers);
    });
  }

  function joinServer(server) {
    var bridge = api();
    if (!bridge) {
      noBridge(serversMessage);
      return;
    }
    var join = { host: server.host, port: server.port };
    closePanel("servers");
    var m = maestro();
    if (m && typeof m.play === "function") {
      // The shared Play path already reports refusals to the status line.
      m.play({ version: server.version, variant: server.variant, join: join });
      return;
    }
    bridge.servers_join(server.id, memoryMb()).then(function (r) {
      if (r && !r.ok && r.error) shared("error", r.error);
    });
  }

  function scanImport() {
    var bridge = api();
    if (!bridge) {
      noBridge(serversMessage);
      return;
    }
    clear(importList);
    setMessage(importMessage, t("Looking for Minecraft's saved servers…"), "info");
    importAdd.disabled = true;
    showServersView("import");
    bridge.servers_import_scan().then(function (r) {
      if (!r || !r.ok) {
        setMessage(importMessage, (r && r.error) || t("Couldn't read Minecraft's server lists."), "error");
        return;
      }
      clear(importList); // It may have been opened twice.
      srv.candidates = r.candidates;
      var fresh = r.candidates.filter(function (c) { return !c.saved; }).length;
      var notes = [];
      if (!r.candidates.length) notes.push(t("No servers found in Minecraft's server lists in {folder}.", {folder: r.folder}));
      else if (!fresh) notes.push(t("Every server Minecraft knows about is already saved here."));
      else notes.push(t("Tick the servers to add."));
      if (r.warnings.length) notes.push(t("Some lists couldn't be read: {warnings}", {warnings: r.warnings.join(" ")}));
      setMessage(importMessage, notes.join(" "), r.warnings.length ? "warn" : "info");
      r.candidates.forEach(function (c, i) {
        var box = h("input", { type: "checkbox", class: "x-check", "data-index": String(i) });
        if (c.saved) box.disabled = true;
        else box.checked = true;
        box.addEventListener("change", updateImportButton);
        importList.appendChild(
          h("label", { class: "x-item x-item--check" + (c.saved ? " is-off" : "") }, [
            box,
            h("div", { class: "x-item__main" }, [
              h("div", { class: "x-item__title" }, [h("span", { class: "x-item__name", text: c.name })]),
              h("div", {
                class: "x-item__meta",
                text: [c.address, t("from {source}", {source: c.source}), c.saved ? t("already saved") : c.variant ? "" : t("uses the version selected beside Play")]
                  .filter(Boolean).join(" · ")
              })
            ])
          ])
        );
      });
      updateImportButton();
    });
  }

  function updateImportButton() {
    importAdd.disabled = !importList.querySelector("input.x-check:checked");
  }

  function addImported() {
    var bridge = api();
    if (!bridge) return;
    var picked = Array.prototype.map.call(importList.querySelectorAll("input.x-check:checked"), function (box) {
      return srv.candidates[Number(box.getAttribute("data-index"))];
    });
    if (!picked.length) return;
    importAdd.disabled = true;
    currentSelection().then(function (selection) {
      return bridge.servers_import_add(picked, selection.version, selection.variant);
    }).then(function (r) {
      if (!r || !r.ok) {
        importAdd.disabled = false;
        setMessage(importMessage, (r && r.error) || t("Couldn't add those servers."), "error");
        return;
      }
      showServersView("list");
      renderServers(r.servers);
      var text = (r.added === 1 ? t("{added} server added.", {added: r.added}) : t("{added} servers added.", {added: r.added}));
      if (r.errors.length) text += " " + t("Not added: {errors}", {errors: r.errors.join(" ")});
      setMessage(serversMessage, text, r.errors.length ? "warn" : "ok");
      pingServers();
    });
  }

  window.__maestro.serverList = {
    onPing: function (payload) {
      var results = payload.results || {};
      if (!payload.more) refreshServersButton.disabled = false;
      srv.status = payload.more ? Object.assign({}, srv.status, results) : results;
      if (srv.view === "list") refreshServerRows(results);
    },
    onPingError: function (payload) {
      refreshServersButton.disabled = false;
      Object.keys(srv.status).forEach(function (id) { srv.status[id].pinging = false; });
      renderServers(srv.list);
      setMessage(serversMessage, payload.message, "error");
    }
  };

  /* -------------------------------------------------------------- startup */

  window.MaestroPanels = {
    h: h, api: api, railItem: railItem, register: registerPanel, close: closePanel,
    setMessage: setMessage, iconButton: iconButton, once: once,
    // A list of mods a friend sent: shown like any modpack, installed only by the button there.
    showModList: function (code, sender) {
      if (modsPanel.hidden) modsToggle.click();
      showModsView("import");
      packInput.value = code;
      lookupPack(code, sender);
    }
  };

  function attachDrop() {
    var bridge = api();
    if (!bridge || !bridge.packs_attach_dropzone) return;
    bridge.packs_attach_dropzone().then(function (r) {
      if (r && !r.ok) console.log("[extra] modpack drop area not attached: " + r.error + " (Choose file still works)");
    });
  }

  if (api()) attachDrop();
  else window.addEventListener("pywebviewready", attachDrop);
})();
