/* Settings > Storage: what fills the game folder, and what can go. */
(function () {
  "use strict";
  var t = window.MaestroText.t;
  var ui = window.MaestroPanels;
  var m = window.Maestro;
  var h = ui.h;
  var view = document.getElementById("storage-view");
  var keep = 3;
  var picked = {};
  var words = "";
  var tone = "";

  function size(bytes) {
    return bytes >= 1073741824 ? t("{number} GB", {number: (bytes / 1073741824).toFixed(1)}) : t("{number} MB", {number: (bytes / 1048576).toFixed(1)});
  }
  function selected() { return (m.selection() || {}).version || ""; }

  function note() {
    var node = h("div", { class: "x-note", role: "status" });
    ui.setMessage(node, words, tone);
    return node;
  }

  function scan() {
    view.replaceChildren(note(), h("div", { class: "x-hint", text: t("Measuring the game folder…") }));
    ui.api().storage_scan(keep, selected()).then(function (result) {
      if (result && !result.ok) fail(result.error);
    });
  }

  function fail(text) {
    words = text || t("That did not work. Try again.");
    tone = "error";
    view.replaceChildren(note(), h("button", { class: "x-button x-button--small", type: "button", text: t("Look again"), onclick: open }));
  }

  function clean(ids, button) {
    if (m.isBusy()) return fail(t("Wait for the current job to finish first."));
    button.disabled = true;
    ui.api().storage_clean(ids, keep, selected()).then(function (result) {
      if (result && !result.ok) fail(result.error);
    });
  }

  function show(report) {
    if (report.error) return fail(report.error);
    if (report.keep !== keep) return; // Another number was chosen while this was measured.
    var most = Math.max.apply(null, report.totals.map(function (row) { return row.size; }).concat(1));
    var button = h("button", { class: "x-button x-button--danger", id: "storage-clean", type: "button" });
    var can = report.items.filter(function (item) { return !item.usedBy; });
    var stays = report.items.filter(function (item) { return item.usedBy; });

    function chosen() { return can.filter(function (item) { return picked[item.id]; }); }
    function update() {
      var sum = chosen().reduce(function (total, item) { return total + item.size; }, 0);
      button.disabled = !chosen().length;
      button.textContent = chosen().length ? t("Clean up {size}", {size: size(sum)}) : t("Clean up");
    }
    var armed = false;
    button.addEventListener("click", function () {
      if (armed) return clean(chosen().map(function (item) { return item.id; }), button);
      armed = true;
      button.textContent = t("Press again to delete");
    });

    var choose = h("select", { class: "x-select", id: "storage-keep", "aria-label": t("Backups to keep of each world") },
      [1, 3, 5, 10].map(function (count) {
        return h("option", { value: count, text: t(count === 1 ? "Keep the newest backup of each world" : "Keep the newest {count} backups of each world", {count: count}), selected: count === keep });
      }));
    choose.addEventListener("change", function () { keep = +choose.value; words = ""; scan(); });

    view.replaceChildren(note(), h("div", { class: "s-totals" }, report.totals.map(function (row) {
      return h("div", { class: "s-total" }, [
        h("span", { text: row.label }), h("span", { class: "s-size", text: size(row.size) }),
        h("span", { class: "s-bar", "aria-hidden": "true" }, [h("span", { style: "width:" + Math.round(row.size / most * 100) + "%" })])
      ]);
    })), choose);
    if (!can.length) view.append(h("div", { class: "x-empty", text: t("Nothing to clean up. Everything here is in use.") }));
    can.forEach(function (item) {
      var box = h("input", { type: "checkbox", checked: !!picked[item.id] });
      box.addEventListener("change", function () { picked[item.id] = box.checked; armed = false; update(); });
      view.append(h("label", { class: "x-item x-item--check" }, [
        box, h("span", { class: "x-item__main x-item__name", text: item.label + (item.count > 1 && item.id.indexOf("version:") ? " (" + item.count + ")" : "") }),
        h("span", { class: "s-size", text: size(item.size) })
      ]));
    });
    view.append(h("div", { class: "x-hint", text: t("Worlds, mods, instances and accounts are never deleted here. Versions and backups go to the Recycle Bin. Play downloads a version again when you need it.") }), button);
    if (stays.length) {
      view.append(h("div", { class: "x-label", text: t("In use") }));
      stays.forEach(function (item) {
        view.append(h("div", { class: "x-item" }, [
          h("span", { class: "x-item__main" }, [h("div", { class: "x-item__name", text: item.label }), h("div", { class: "x-hint", text: item.usedBy })]),
          h("span", { class: "s-size", text: size(item.size) })
        ]));
      });
    }
    update();
  }

  function open() {
    words = tone = "";
    picked = {};
    scan();
  }

  document.querySelector('.settings-nav [data-section="storage"]').addEventListener("click", open);
  window.__maestro.storage = {
    onReport: show,
    onCleaned: function (result) {
      if (!result.ok) return fail(result.error);
      words = result.message;
      tone = "ok";
      picked = {};
      scan();
    }
  };
})();
