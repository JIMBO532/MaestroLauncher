/* Settings > Game: the switches Python keeps (gui_web/api_options.py). */
(function () {
  "use strict";
  var ui = window.MaestroPanels;
  var h = ui.h;
  var view = document.getElementById("options-view");
  var ROWS = [
    ["tray", "Keep running when I close the window", "Friends can still see you and invite you. The launcher waits beside the clock; right-click its icon to quit."],
    ["snapshots", "Show snapshots", "Minecraft's test versions, in the version list beside Play. They can break worlds, so back up first."],
    ["discord", "Show my game in Discord", "Friends on Discord see the Minecraft version you play. Never the server or world."]
  ];

  function render(options) {
    view.replaceChildren();
    ROWS.forEach(function (row) {
      if (options[row[0]] === undefined) return;
      view.append(h("button", {
        class: "settings-panel__toggle-row", id: "option-" + row[0], type: "button", role: "switch",
        "aria-checked": options[row[0]] ? "true" : "false", onclick: function () { set(row[0], !options[row[0]]); }
      }, [h("span", { text: row[1] }), h("span", { class: "settings-panel__switch", "aria-hidden": "true" })]), h("div", { class: "x-hint options-hint", text: row[2] }));
    });
  }

  function set(name, on) {
    ui.api().options_set(name, on).then(function (result) {
      if (!result || !result.ok) return window.Maestro.showError((result && result.error) || "Could not change that. Try again.");
      render(result.options);
      document.getElementById("option-" + name).focus();
      window.dispatchEvent(new CustomEvent("maestro-option", { detail: { name: name, on: on } }));
    });
  }

  function load() {
    if (!ui.api()) return;
    ui.api().options_get().then(function (result) { if (result && result.ok) render(result.options); });
  }

  if (ui.api()) load();
  else window.addEventListener("pywebviewready", load);
})();
