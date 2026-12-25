/* The Screenshots tab of Instances and the full-size viewer. */
(function () {
  "use strict";
  var t = window.MaestroText.t;
  var ui = window.MaestroPanels;
  var h = ui.h;
  var target = null;
  var shots = [];
  var total = 0;
  var tiles = {};
  var at = -1; // in the viewer
  var armed = false;

  var viewer = document.getElementById("viewer");
  var image = document.getElementById("viewer-image");
  var title = document.getElementById("viewer-title");
  var note = document.getElementById("viewer-note");
  var remove = document.getElementById("viewer-delete");
  var previous = document.getElementById("viewer-previous");
  var next = document.getElementById("viewer-next");

  function key(shot) { return shot.place + "/" + shot.name; }
  function when(seconds) {
    return new Date(seconds * 1000).toLocaleString(window.MaestroText.locale, {
      month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit"
    });
  }

  function open(place) {
    target = place;
    shots = [];
    total = 0;
    tiles = {};
    target.body.replaceChildren(h("div", { class: "x-hint", text: t("Looking for screenshots…") }));
    load(0);
  }

  function load(offset) {
    ui.api().screenshots_list(offset).then(function (result) {
      if (result && !result.ok) failed(result.error);
    });
  }

  function failed(error) {
    var more = document.getElementById("screenshots-more");
    if (more) more.disabled = false;
    if (target) target.fail(error);
  }

  function tile(shot, index) {
    var button = h("button", { class: "g-tile", type: "button", title: [shot.name, when(shot.taken), shot.where].filter(Boolean).join(" · "),
      "aria-label": t("Screenshot from {when}", {when: when(shot.taken)}), onclick: function () { show(index); } });
    tiles[key(shot)] = button;
    if (shot.image !== undefined) picture(shot);
    return button;
  }

  function picture(shot) {
    var button = tiles[key(shot)];
    if (!button) return;
    button.replaceChildren(shot.image ? h("img", { src: shot.image, alt: "", draggable: "false" }) : h("span", { text: t("Damaged") }));
  }

  function render() {
    var scrolled = target.body.scrollTop;
    tiles = {};
    target.body.replaceChildren();
    if (!shots.length) {
      target.body.append(h("div", { class: "x-empty", text: t("No screenshots yet. Press F2 in the game to take one.") }));
      return;
    }
    target.body.append(h("div", { class: "g-grid" }, shots.map(tile)));
    if (shots.length < total) {
      target.body.append(h("button", { class: "x-button x-button--wide", id: "screenshots-more", type: "button",
        text: t("Show more ({total})", {total: total - shots.length}), onclick: function (event) {
          event.target.disabled = true;
          load(shots.length);
        } }));
    }
    target.body.scrollTop = scrolled;
  }

  function show(index) {
    var shot = shots[index];
    if (!shot) return close();
    at = index;
    armed = false;
    remove.disabled = false;
    remove.textContent = t("Delete");
    note.textContent = "";
    title.textContent = [when(shot.taken), shot.where].filter(Boolean).join(" · ");
    previous.disabled = index === 0;
    next.disabled = index === shots.length - 1;
    image.src = shot.image || "";
    image.hidden = !shot.image; // The small one until the large one is here.
    if (viewer.hidden) {
      viewer.hidden = false;
      document.getElementById("viewer-close").focus();
    }
    act("view", function (result) {
      image.src = result.image;
      image.hidden = false;
    });
  }

  function act(action, done) {
    var index = at;
    var shot = shots[index];
    ui.api().screenshot_do(action, shot.place, shot.name).then(function (result) {
      if (at !== index || shots[index] !== shot) return;
      if (!result || !result.ok) {
        note.textContent = (result && result.error) || t("That did not work. Try again.");
        return;
      }
      done(result);
    });
  }

  function close() {
    viewer.hidden = true;
    image.removeAttribute("src");
    var shot = shots[at];
    at = -1;
    if (shot && tiles[key(shot)] && tiles[key(shot)].isConnected) tiles[key(shot)].focus();
  }

  function step(by) {
    if (shots[at + by]) show(at + by);
  }

  viewer.addEventListener("click", function (event) {
    event.stopPropagation();
    if (event.target === viewer) close();
  });
  viewer.addEventListener("keydown", function (event) {
    if (event.key === "ArrowLeft") step(-1);
    else if (event.key === "ArrowRight") step(1);
  });
  previous.addEventListener("click", function () { step(-1); });
  next.addEventListener("click", function () { step(1); });
  document.getElementById("viewer-close").addEventListener("click", close);
  document.getElementById("viewer-folder").addEventListener("click", function () { act("folder", function () {}); });
  document.getElementById("viewer-copy").addEventListener("click", function () {
    act("copy", function () { note.textContent = t("Copied. Paste it with Ctrl+V."); });
  });
  remove.addEventListener("click", function () {
    if (!armed) {
      armed = true;
      remove.textContent = t("Press again to delete");
      return;
    }
    // Not through act: this has to count also when another picture is shown by the time it is done.
    var shot = shots[at];
    remove.disabled = true;
    ui.api().screenshot_do("delete", shot.place, shot.name).then(function (result) {
      var index = shots.indexOf(shot);
      var shown = index >= 0 && at === index;
      if (shown) remove.disabled = false;
      if (!result || !result.ok) {
        if (shown) note.textContent = (result && result.error) || t("That did not work. Try again.");
        return;
      }
      if (index < 0) return;
      shots.splice(index, 1);
      total -= 1;
      if (target.isOpen()) render();
      if (shown) {
        if (shots.length) show(Math.min(index, shots.length - 1));
        else close();
        note.textContent = t("Moved to the Recycle Bin.");
      } else if (at >= 0) {
        if (at > index) at -= 1;
        previous.disabled = at === 0;
        next.disabled = at === shots.length - 1;
      }
    });
  });

  window.__maestro.screenshots = {
    close: close,
    onList: function (payload) {
      if (!target || !target.isOpen()) return;
      if (payload.error) return failed(payload.error);
      total = payload.total;
      var known = {};
      shots = payload.offset ? shots : [];
      shots.forEach(function (shot) { known[key(shot)] = true; });
      shots = shots.concat(payload.shots.filter(function (shot) { return !known[key(shot)]; }));
      if (payload.offset && !payload.shots.length) total = shots.length;
      render();
    },
    onThumb: function (payload) {
      var shot = shots.filter(function (item) { return key(item) === key(payload); })[0];
      if (!shot) return;
      shot.image = payload.image;
      picture(shot);
    }
  };
  window.MaestroScreenshots = { open: open };
})();
