/* The capes in the Skin panel: look at one on the back of the player, then wear it or take it off. */
(function () {
  "use strict";
  var t = window.MaestroText.t;
  var ui = window.MaestroPanels;
  var stage = window.MaestroSkins;
  var h = ui.h;

  var block = document.getElementById("skin-capes");
  var list = document.getElementById("skin-capes-list");
  var useButton = document.getElementById("skin-cape-use");

  var capes = [];        // [{id, alias, active, image}], only the ones the account owns
  var picked = null;     // the id being looked at, "" for no cape, null for the one that is worn
  var switching = false; // from the click until Python has taken the job, or refused it

  function find(id) {
    return capes.filter(function (cape) { return cape.id === id; })[0] || null;
  }

  function worn() {
    var cape = capes.filter(function (item) { return item.active; })[0];
    return cape ? cape.id : "";
  }

  function tile(id, name, image) {
    var shown = picked === null ? worn() : picked;
    var picture = h("span", { class: "cape__none", "aria-hidden": "true" });
    if (image) {
      picture = h("canvas", { width: 10, height: 16, "aria-hidden": "true" });
      stage.drawCape(picture, image);
    }
    return h("button", { class: "cape", type: "button", title: name, "data-cape": id, "data-worn": String(id === worn()),
      "aria-pressed": String(id === shown), "aria-label": id === worn() ? t("{name}, worn now", {name: name}) : name,
      onclick: function () { look(id); } }, [picture, h("span", { class: "cape__name", text: name })]);
  }

  function lock() {
    var locked = switching || window.Maestro.isBusy();
    block.querySelectorAll("button").forEach(function (button) { button.disabled = locked; });
    block.setAttribute("aria-busy", String(switching));
  }

  function render() {
    var focused = list.contains(document.activeElement) && document.activeElement.getAttribute("data-cape");
    block.hidden = !capes.length;
    list.replaceChildren.apply(list, [tile("", t("No cape"), null)].concat(capes.map(function (cape) {
      return tile(cape.id, cape.alias || t("Cape"), cape.image);
    })));
    useButton.hidden = picked === null;
    useButton.textContent = picked ? t("Wear") : t("Take off");
    if (typeof focused === "string") {
      var same = list.querySelector('[data-cape="' + CSS.escape(focused) + '"]');
      if (same) same.focus();
    }
    lock();
  }

  function look(id) {
    picked = id === worn() ? null : id;
    stage.note("");
    stage.previewCape(picked === null ? null : { image: picked ? find(picked).image : null });
    render();
  }

  function unlock() {
    switching = false;
    lock();
  }

  useButton.addEventListener("click", function () {
    if (picked === null || switching || window.Maestro.isBusy()) return;
    switching = true;
    lock();
    stage.note("");
    try {
      ui.api().set_cape(stage.account(), picked).then(function (result) {
        if (result && !result.ok && result.error) stage.note(result.error);
      }).finally(unlock);
    } catch (error) {
      unlock();
      throw error;
    }
  });

  window.__maestro.skins.onCapes = function (payload) {
    if (payload.uuid !== stage.account()) return;
    capes = payload.capes;
    if (picked && !find(picked)) {
      picked = null;
      stage.previewCape(null);
    }
    if (picked === worn()) picked = null;
    render();
  };

  window.__maestro.skins.onCape = function (result) {
    if (result.uuid !== stage.account()) return;
    if (!result.ok) return stage.note(result.error); // It stays on the stage, to try again.
    capes.forEach(function (cape) { cape.active = cape.id === result.cape; });
    picked = null;
    stage.wearCape(result.cape && find(result.cape) ? find(result.cape).image : null);
    render();
  };

  window.addEventListener("maestro-busy", lock);
  window.addEventListener("maestro-skins", function (event) {
    if (event.detail !== "opened") return;
    capes = [];
    picked = null;
    render();
  });
})();
