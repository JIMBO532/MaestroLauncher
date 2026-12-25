/* Settings > Game: the switches Python keeps (gui_web/api_options.py). */
(function () {
  "use strict";
  var t = window.MaestroText.t;
  var ui = window.MaestroPanels;
  var h = ui.h;
  var view = document.getElementById("options-view");
  var ROWS = [
    ["tray", t("Keep running when I close the window"), t("Friends can still see you and invite you. The launcher waits beside the clock; right-click its icon to quit.")],
    ["backups", t("Back up worlds after I play"), t("When Minecraft closes, each world you played is saved in the Worlds tab of Instances. The newest 3 automatic backups of a world stay. Backups you make yourself are left alone.")],
    ["snapshots", t("Show snapshots"), t("Minecraft's test versions, in the version list beside Play. They can break worlds, so back up first.")],
    ["discord", t("Show my game in Discord"), t("Friends on Discord see the Minecraft version you play. Never the server or world.")]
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

  // The list comes from the files in web/i18n, so a new language needs no new code.
  var language = {
    load: function () {
      ui.api().language_get().then(function (result) {
        if (!result || !result.ok) return;
        var picker = h("select", { class: "x-select", id: "option-language" }, result.languages.map(function (entry) {
          return h("option", { value: entry.code, text: entry.name, lang: entry.code, selected: entry.code === result.language });
        }));
        picker.addEventListener("change", function () {
          var code = picker.value;
          picker.disabled = true;
          ui.api().language_set(code).then(function (answer) {
            picker.disabled = false;
            if (answer && answer.ok) return answer.now ? window.MaestroText.use(code) : window.Maestro.showResult(answer.message);
            picker.value = result.language;
            window.Maestro.showError((answer && answer.error) || t("Could not change that. Try again."));
          });
        });
        // "Language" stays beside the translation, for whoever cannot read this one.
        var label = t("Language");
        document.getElementById("language-view").replaceChildren(h("label", { class: "settings-panel__row options-language" },
          [h("span", { text: label === "Language" ? label : label + " / Language" }), picker]));
      });
    }
  };

  function set(name, on) {
    ui.api().options_set(name, on).then(function (result) {
      if (!result || !result.ok) return window.Maestro.showError((result && result.error) || t("Could not change that. Try again."));
      render(result.options);
      document.getElementById("option-" + name).focus();
      window.dispatchEvent(new CustomEvent("maestro-option", { detail: { name: name, on: on } }));
    });
  }

  function load() {
    if (!ui.api()) return;
    language.load();
    ui.api().options_get().then(function (result) { if (result && result.ok) render(result.options); });
  }

  if (ui.api()) load();
  else window.addEventListener("pywebviewready", load);
})();
