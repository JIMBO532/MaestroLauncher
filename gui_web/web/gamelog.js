/* The Game log panel: follows the game's log while it is open. gui_web/api_gamelog.py reads it. */
(function () {
  "use strict";
  var t = window.MaestroText.t;
  var ui = window.MaestroPanels;
  var h = ui.h;
  var KEPT = 5000;
  var EVERY_MS = 700;
  var SHOWN = { all: t("All"), warn: t("Warnings"), error: t("Errors") };
  var toggle = document.getElementById("log-toggle");
  var turn = 0;
  var opening = 0; // which opening of the panel a late answer belongs to
  var timer;
  var show = "all";
  var following = true;
  var skipped = false;

  function button(id, text, onclick, extra) {
    return h("button", { id: id, type: "button", class: ["x-button", extra].join(" "), text: text, onclick: onclick });
  }

  var subtitle = h("div", { class: "x-panel__subtitle" });
  var search = h("input", { id: "log-search", type: "search", class: "x-input", placeholder: t("Search…"),
    "aria-label": t("Search the game log"), autocomplete: "off", spellcheck: "false" });
  var tabs = {};
  Object.keys(SHOWN).forEach(function (name) {
    tabs[name] = button("log-" + name, SHOWN[name], function () { choose(name); }, "x-button--small");
  });
  var list = h("div", { id: "log-lines", class: "log-lines", tabindex: "0", role: "region", "aria-label": t("Game log") });
  var empty = h("div", { class: "x-empty", hidden: true });
  var jump = button("log-jump", t("Jump to newest"), function () { follow(); list.focus(); }, "x-button--small log-jump");
  var copy = button("log-copy", t("Copy these lines"), copyLines, "x-button--small");
  var note = h("div", { class: "x-hint log-note", role: "status" });
  var panel = h("section", { id: "log-panel", class: "x-panel log-panel", hidden: true, "aria-label": t("Game log") }, [
    h("div", { class: "x-panel__header" }, [
      h("div", { class: "x-panel__heading" }, [h("div", { class: "x-panel__title", text: t("Game log") }), subtitle]),
      h("span", { class: "log-space" }),
      button("log-close", t("Close"), function () { ui.close("log"); if (!toggle.hidden) toggle.focus(); }, "x-button--small")
    ]),
    h("div", { class: "log-tools" }, [search, h("div", { class: "i-tabs", role: "group", "aria-label": t("Which lines to show") },
      [tabs.all, tabs.warn, tabs.error])]),
    h("div", { class: "log-frame" }, [list, empty, jump]),
    h("div", { class: "x-footer x-row" }, [copy, button("log-folder", t("Open folder"), function () {
      ui.api().game_log_folder().then(function (result) { say(result && result.ok ? "" : result && result.error); });
    }, "x-button--small"), note])
  ]);

  function say(text) { note.textContent = text || ""; }

  // Rows stay in the list and only hide, so filtering does not lose the place.
  function fits(row) {
    var level = row.getAttribute("data-level");
    if (show === "error" && level !== "error") return false;
    if (show === "warn" && level === "info") return false;
    var wanted = search.value.trim().toLowerCase();
    return !wanted || row.textContent.toLowerCase().indexOf(wanted) !== -1;
  }

  function row(line) {
    var node = h("div", { class: line[1] ? "log-line" : "log-line log-line--more", "data-level": line[0], text: line[2] || " " });
    node.hidden = !fits(node);
    return node;
  }

  function count(level) {
    return list.querySelectorAll('.log-line[data-level="' + level + '"]:not(.log-line--more)').length;
  }

  function summary() {
    ["warn", "error"].forEach(function (level) {
      var number = count(level);
      tabs[level].textContent = SHOWN[level] + (number ? " " + number : "");
    });
    var any = !!list.querySelector(".log-line:not([hidden])");
    empty.hidden = any;
    empty.textContent = !list.childElementCount ? t("No game log yet. Press Play and it appears here.") : t("No lines match.");
    copy.disabled = !any;
  }

  function filter() {
    Array.prototype.forEach.call(list.children, function (node) { node.hidden = !fits(node); });
    Object.keys(tabs).forEach(function (name) { tabs[name].setAttribute("aria-pressed", String(name === show)); });
    summary();
    if (following) follow();
  }

  function choose(name) {
    show = name;
    filter();
  }

  function atEnd() { return list.scrollHeight - list.scrollTop - list.clientHeight < 24; }

  function follow() {
    following = true;
    jump.hidden = true;
    list.scrollTop = list.scrollHeight;
  }

  function add(news) {
    if (news.fresh) {
      list.replaceChildren();
      skipped = false;
      following = true;
    }
    skipped = skipped || news.skipped;
    if (news.lines.length) {
      var more = document.createDocumentFragment();
      news.lines.forEach(function (line) { more.appendChild(row(line)); });
      list.appendChild(more);
      var over = list.childElementCount - KEPT;
      if (over > 0) {
        skipped = true;
        var before = list.scrollHeight;
        while (over-- > 0) list.firstChild.remove();
        if (!following) list.scrollTop -= before - list.scrollHeight;
      }
    }
    subtitle.textContent = !news.name ? "" : [news.name, news.running ? t("Running") : t("Closed"),
      skipped ? t("Newest lines only") : ""].filter(Boolean).join(" · ");
    if (news.fresh || news.lines.length) summary();
    if (following) follow();
  }

  function read(mine) {
    ui.api().game_log_read(turn).then(function (news) {
      if (mine !== opening || panel.hidden) return;
      if (!news || !news.ok) return say(news && news.error);
      turn = news.turn;
      add(news);
      timer = setTimeout(function () { if (!panel.hidden) read(mine); }, EVERY_MS);
    }).catch(function () { if (mine === opening) say(t("The game log could not be read. Close this and try again.")); });
  }

  function copyLines() {
    var lines = Array.prototype.filter.call(list.children, function (node) { return !node.hidden; });
    ui.api().game_log_copy(lines.map(function (node) { return node.textContent; }).join("\r\n")).then(function (result) {
      say(result && result.ok ? t("Copied.") : result && result.error);
    });
  }

  list.addEventListener("scroll", function () {
    following = atEnd();
    jump.hidden = following;
  });
  search.addEventListener("input", filter);

  ui.register("log", toggle, panel, function () {
    clearTimeout(timer);
    opening += 1;
    turn = 0;
    say("");
    list.replaceChildren();
    filter();
    empty.hidden = true;
    if (ui.api()) read(opening);
  });

  document.getElementById("settings-game-log").addEventListener("click", function () { toggle.click(); });

  // Beside Play while there is a game. Settings > Support has it always.
  window.addEventListener("maestro-play-state", function (event) {
    toggle.hidden = event.detail === "idle";
  });
})();
