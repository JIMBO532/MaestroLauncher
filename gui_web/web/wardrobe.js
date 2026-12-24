/* The saved skins in the Skin panel: look at one, put it on with one click, add, rename, delete. */
(function () {
  "use strict";
  var t = window.MaestroText.t;
  var ui = window.MaestroPanels;
  var stage = window.MaestroSkins;
  var h = ui.h;
  var MAX_BYTES = 256 * 1024; // The same as MAX_SKIN_BYTES in core/skins.py.

  var panel = document.getElementById("skins-panel");
  var grid = document.getElementById("saved-skins");
  var empty = document.getElementById("saved-skins-empty");
  var count = document.getElementById("saved-skins-count");
  var addButton = document.getElementById("skin-add");
  var keepButton = document.getElementById("skin-save-current");
  var details = document.getElementById("saved-skin");
  var nameLabel = document.getElementById("saved-skin-name");
  var nameInput = document.getElementById("saved-skin-input");
  var renameButton = document.getElementById("saved-skin-rename");
  var deleteButton = document.getElementById("saved-skin-delete");
  var models = Array.prototype.slice.call(details.querySelectorAll(".skins-panel__model"));

  var saved = [];
  var chosen = null;     // the id of the skin being looked at
  var renaming = false;
  var switching = false; // from the click until Python has taken the job, or refused it
  var asked = 0;         // only the last answer counts

  function find(id) {
    return saved.filter(function (skin) { return skin.id === id; })[0] || null;
  }

  function modelName(variant) {
    return variant === "slim" ? t("Slim") : t("Classic");
  }

  /* ------------------------------------------------------------ drawing -- */

  function tile(skin) {
    var canvas = h("canvas", { width: 16, height: 32, "aria-hidden": "true" });
    stage.drawFront(canvas, skin.image, skin.variant);
    return h("div", { class: "wardrobe__tile", role: "listitem", "data-id": skin.id, "data-active": String(skin.active),
      "data-chosen": String(skin.id === chosen) }, [
      h("button", { class: "wardrobe__pick", type: "button", title: skin.name, "data-does": "pick",
        "aria-pressed": String(skin.id === chosen), "aria-label": t("Look at {name}", {name: skin.name}),
        onclick: function () { choose(skin.id === chosen ? null : skin.id); } }, [
        canvas,
        h("span", { class: "wardrobe__name", text: skin.name }),
        h("span", { class: "wardrobe__model", text: modelName(skin.variant) })
      ]),
      skin.active
        ? h("span", { class: "wardrobe__active", text: t("Active") })
        : h("button", { class: "wardrobe__use", type: "button", text: t("Use"), "data-does": "use",
            "aria-label": t("Use {name}", {name: skin.name}), onclick: function () { use(skin.id); } })
    ]);
  }

  function lock() {
    var locked = switching || window.Maestro.isBusy();
    grid.querySelectorAll(".wardrobe__use").forEach(function (button) { button.disabled = locked; });
    grid.setAttribute("aria-busy", String(switching));
  }

  function render() {
    var focused = grid.contains(document.activeElement) ? document.activeElement : null;
    var from = focused && [focused.closest(".wardrobe__tile").getAttribute("data-id"), focused.getAttribute("data-does")];
    grid.replaceChildren.apply(grid, saved.map(tile));
    grid.hidden = !saved.length;
    empty.hidden = !!saved.length;
    count.textContent = saved.length ? String(saved.length) : "";
    if (from) {
      var same = grid.querySelector('[data-id="' + from[0] + '"]');
      if (same) (same.querySelector('[data-does="' + from[1] + '"]') || same.querySelector("button")).focus();
    }
    lock();
    renderDetails();
  }

  function renderDetails() {
    var skin = find(chosen);
    details.hidden = !skin;
    if (!skin) {
      renaming = false;
      return;
    }
    nameLabel.textContent = skin.name;
    nameLabel.title = skin.name;
    nameLabel.hidden = renaming;
    nameInput.hidden = !renaming;
    renameButton.textContent = renaming ? t("Save") : t("Rename");
    models.forEach(function (button) {
      button.setAttribute("aria-checked", String(button.getAttribute("data-model") === skin.variant));
    });
  }

  /* ------------------------------------------------------------- answers -- */

  // Every call answers with the whole list. True when it worked.
  function take(result, turn) {
    if (!result || result.cancelled) return false;
    if (!result.ok) {
      stage.note(result.error);
      return false;
    }
    if (turn !== asked) return true; // A newer answer is on its way.
    saved = result.skins;
    keepButton.hidden = !result.canSave;
    if (chosen && !find(chosen)) choose(null);
    else render();
    return true;
  }

  function load() {
    var turn = ++asked;
    ui.api().saved_skins().then(function (result) { take(result, turn); });
  }

  // For the calls that change something: done(id) once the new list is shown.
  function change(call, done) {
    var turn = ++asked;
    stage.note("");
    return call.then(function (result) {
      if (take(result, turn) && done) done(result.id);
    });
  }

  function choose(id) {
    if (id !== chosen) {
      renaming = false;
      stage.note(""); // It was about something else, and it takes room.
    }
    chosen = id;
    stage.preview(find(id));
    render();
  }

  /* ------------------------------------------------------------- actions -- */

  function use(id) {
    if (switching || window.Maestro.isBusy()) return;
    switching = true;
    lock();
    stage.note("");
    try {
      ui.api().use_saved_skin(id).then(function (result) {
        if (result && !result.ok && result.error) stage.note(result.error);
      }).finally(unlock);
    } catch (error) {
      unlock();
      throw error;
    }
  }

  function unlock() {
    switching = false;
    lock();
  }

  function rename() {
    if (!renaming) {
      renaming = true;
      nameInput.value = find(chosen).name;
      renderDetails();
      nameInput.focus();
      nameInput.select();
      return;
    }
    var id = chosen;
    change(ui.api().rename_saved_skin(id, nameInput.value), function () {
      if (chosen === id) stopRenaming();
    });
  }

  function stopRenaming() {
    renaming = false;
    renderDetails();
    renameButton.focus();
  }

  function addFiles(files) {
    var next = files.shift();
    if (!next) return;
    if (next.size > MAX_BYTES) {
      stage.note(t("That file is too big for a skin. Choose a 64x64 PNG."));
      return;
    }
    var reader = new FileReader();
    reader.onload = function () {
      change(ui.api().add_saved_skin_data(next.name, reader.result), function (id) {
        choose(id);
        addFiles(files);
      });
    };
    reader.onerror = function () { stage.note(t("That file could not be read. Choose another PNG.")); };
    reader.readAsDataURL(next);
  }

  addButton.addEventListener("click", ui.once(function () { return change(ui.api().add_saved_skin(), choose); }));
  keepButton.addEventListener("click", function () { change(ui.api().save_current_skin()); });
  renameButton.addEventListener("click", rename);
  nameInput.addEventListener("keydown", function (event) {
    if (event.key === "Enter" && !event.isComposing) rename();
  });
  deleteButton.addEventListener("click", function () {
    change(ui.api().delete_saved_skin(chosen), function () { addButton.focus(); });
  });
  models.forEach(function (button) {
    button.addEventListener("click", function () {
      var id = chosen;
      change(ui.api().set_saved_skin_variant(id, button.getAttribute("data-model")), function () {
        if (chosen === id) choose(id); // Drawn again with the other arms.
      });
    });
  });

  // Before app.js, whose Escape closes the whole panel.
  window.addEventListener("keydown", function (event) {
    if (event.key !== "Escape" || !renaming || document.activeElement !== nameInput) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    stopRenaming();
  }, true);

  /* ---------------------------------------------------------------- drop -- */

  // Nothing dropped here may reach the page behind it, where a picture becomes the background.
  ["dragenter", "dragover", "dragleave", "drop"].forEach(function (type) {
    panel.addEventListener(type, function (event) {
      if (!stage.carriesFiles(event)) return;
      event.preventDefault();
      event.stopPropagation();
      var over = type === "dragenter" || type === "dragover" || (type === "dragleave" && panel.contains(event.relatedTarget));
      panel.classList.toggle("is-dropping", over);
      if (type === "drop") addFiles(Array.prototype.slice.call(event.dataTransfer.files));
    });
  });

  /* -------------------------------------------------------------- app.js -- */

  window.addEventListener("maestro-busy", lock);
  window.addEventListener("maestro-skins", function (event) {
    if (event.detail === "opened") {
      saved = [];
      keepButton.hidden = true;
      panel.classList.remove("is-dropping");
    }
    if (event.detail !== "profile") {
      chosen = null;
      render();
    }
    if (event.detail === "opened") empty.hidden = true; // Not known yet.
    if (event.detail !== "picked") load();
  });
})();
