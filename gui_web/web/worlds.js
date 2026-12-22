/* The Worlds tab of Instances. instances.js shows it; api_worlds.py does the work. */
(function () {
  "use strict";
  var ui = window.MaestroPanels;
  var m = window.Maestro;
  var h = ui.h;
  var target = null; // {body, selection, message, fail} while the tab is open
  var data = null;
  var asking = null; // the one row that asks "are you sure", as a key

  function button(label, action, extra) {
    return h("button", { type: "button", class: "x-button x-button--small " + (extra || ""), text: label, onclick: action });
  }
  function hint(text) { return h("div", { class: "x-hint", text: text }); }
  function size(bytes) {
    return bytes >= 1073741824 ? (bytes / 1073741824).toFixed(1) + " GB" : Math.max(bytes / 1048576, 0.1).toFixed(1) + " MB";
  }
  function when(seconds) {
    return new Date(seconds * 1000).toLocaleString(undefined, {
      month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit"
    });
  }

  function open(place) {
    target = place;
    data = asking = null;
    target.body.appendChild(hint("Looking for worlds…"));
    load();
  }

  function load() {
    var place = target;
    ui.api().worlds_list(place.selection.version, place.selection.variant).then(function (result) {
      if (target === place && result && !result.ok) place.fail(result.error);
    });
  }

  function run(action, world, backup, copy) {
    var place = target;
    asking = null;
    if (m.isBusy()) return place.fail("Wait for the current job to finish first.");
    place.message("Working…");
    lock(true);
    ui.api().world_action(action, place.selection.version, place.selection.variant, world.root || "", world.folder,
                          backup || "", !!copy).then(function (result) {
      if (result && result.ok) return;
      lock(false);
      place.fail(result && result.error);
    });
  }

  function lock(locked) {
    Array.prototype.forEach.call(target.body.querySelectorAll("button"), function (node) { node.disabled = locked; });
  }

  // A row that turns into a question. Never a second click in the same place.
  function ask(key, question, yes, action, extra) {
    return h("div", { class: "x-item i-ask" }, [
      h("div", { class: "x-item__main" }, [h("div", { class: "x-item__name i-wrap", text: question })]),
      h("div", { class: "i-buttons" }, [button("Cancel", function () { asking = null; render(key); })].concat(
        extra || [], [button(yes, action, "x-button--danger")]))
    ]);
  }

  function worldRow(world) {
    var key = "world/" + world.root + "/" + world.folder;
    if (asking === key) {
      return ask(key, "Delete " + world.name + "? You can restore it from the Recycle Bin.", "Delete", function () { run("delete", world); });
    }
    var about = [world.version, size(world.size), world.lastPlayed ? when(world.lastPlayed) : "",
                 world.folder !== world.name ? world.folder : ""].filter(Boolean).join(" · ");
    var play = button("Play", function () {
      m.play({ version: data.version, variant: data.variant, join: { world: world.folder } });
    }, "x-button--primary");
    play.title = world.opens ? "Starts Minecraft in this world" : "Minecraft 1.20 and newer can open a world directly. Here, press Play and pick it.";
    play.disabled = !world.opens || data.running;
    return h("div", { class: "x-item i-world", "data-key": key }, [
      h("div", { class: "x-item__main" }, [
        h("div", { class: "x-item__name", text: world.name, title: world.name }),
        hint(world.readable ? about : "Can't be read. Restore a backup of it. " + about)
      ]),
      h("div", { class: "i-buttons" }, [
        play,
        button("Back up", function () { run("backup", world); }),
        button("Duplicate", function () { run("duplicate", world); }),
        button("Delete…", function () { asking = key; render(key); })
      ])
    ]);
  }

  function backupRow(backup, world) {
    var key = "backup/" + backup.name + "/" + world.folder;
    var exists = data.worlds.some(function (item) { return item.folder.toLowerCase() === world.folder.toLowerCase(); });
    if (asking === key) {
      return ask(key, "Replace the current " + world.name + " with this backup? The current one is backed up first.", "Replace",
        function () { run("restore", world, backup.name); },
        [button("Restore as a copy", function () { run("restore", world, backup.name, true); })]);
    }
    return h("div", { class: "x-item i-world", "data-key": key }, [
      h("div", { class: "x-item__main" }, [
        h("div", { class: "x-item__name", text: world.name, title: world.name }),
        hint([when(backup.created), world.version, size(backup.size) + (backup.worlds.length > 1 ? " with " + (backup.worlds.length - 1) + " more" : "")]
          .filter(Boolean).join(" · "))
      ]),
      h("div", { class: "i-buttons" }, [button("Restore…", function () {
        if (!exists) return run("restore", world, backup.name);
        asking = key;
        render(key);
      })])
    ]);
  }

  function render(focus) {
    var body = target.body;
    var scrolled = body.scrollTop;
    body.replaceChildren();
    if (!data.worlds.length) {
      body.append(h("div", { class: "x-empty", text: "No worlds yet. Make one in the game, or restore a backup below." }));
    }
    data.worlds.forEach(function (world) { body.append(worldRow(world)); });
    if (data.backups.length) {
      body.append(h("div", { class: "x-label i-block", text: "Backups" }));
      data.backups.slice(0, 60).forEach(function (backup) {
        backup.worlds.forEach(function (world) { body.append(backupRow(backup, world)); });
      });
      if (data.backups.length > 60) body.append(hint("Older backups are in the maestro-backups folder."));
    }
    body.scrollTop = scrolled;
    if (data.running) {
      Array.prototype.forEach.call(body.querySelectorAll("button"), function (node) { node.disabled = true; });
      target.message("Close Minecraft to change these worlds.", "warn");
    }
    var next = focus && (body.querySelector(".i-ask button") || body.querySelector('[data-key="' + CSS.escape(focus) + '"] button:last-child'));
    if (next) next.focus();
  }

  function current(payload) {
    return target && target.body.isConnected && target.isOpen() && payload.version === target.selection.version &&
      payload.variant === target.selection.variant;
  }

  window.__maestro = window.__maestro || {};
  window.__maestro.worlds = {
    onList: function (payload) {
      if (!current(payload)) return;
      if (payload.error) {
        target.body.replaceChildren();
        return target.fail(payload.error);
      }
      data = payload;
      render();
    },
    onComplete: function (result) {
      if (!current(result)) return;
      if (result.ok) target.message(result.message, "ok");
      else {
        lock(false);
        target.fail(result.error);
      }
      load();
    }
  };
  window.MaestroWorlds = { open: open };
})();
