/* Session-only activity and release notes. The page never opens network links from release text. */
(function () {
  "use strict";
  var t = window.MaestroText.t;
  var ui = window.MaestroPanels;
  var KINDS = {done: t("Done"), error: t("Error"), notice: t("Notice")};
  var m = window.Maestro;
  var h = ui.h;
  var entries = [];
  var current = null;
  var tab = "activity";
  var checking = false;
  var build = "";
  var toggle = document.getElementById("activity-toggle");
  var dot = document.getElementById("activity-dot");

  function button(id, text, onclick) {
    return h("button", {id: id, type: "button", class: "x-button", text: text, onclick: onclick});
  }
  var historyTab = button("activity-history", t("Activity"), function () { select("activity"); });
  var newsTab = button("activity-news", t("Release notes"), function () { select("news"); });
  var clear = button("activity-clear", t("Clear"), function () {
    entries = [];
    renderHistory();
  });
  var refresh = button("activity-refresh", t("Check now"), function () { m.checkReleases(); });
  var body = h("div", {class: "x-scroll activity-body"});
  var live = h("div", {class: "activity-live", hidden: true});
  var title = h("div", {class: "x-panel__title"});
  var subtitle = h("div", {class: "x-panel__subtitle"});
  var panel = h("section", {id: "activity-panel", class: "x-panel i-panel activity-panel",
                             hidden: true, "aria-label": t("Activity and release notes")}, [
    h("div", {class: "x-panel__header"}, [h("div", {class: "x-panel__heading"}, [title, subtitle]),
                                         clear, refresh]),
    h("div", {class: "i-tabs", role: "group", "aria-label": t("Activity and news")}, [historyTab, newsTab]),
    live, body
  ]);

  function renderLive() {
    live.hidden = !current || tab !== "activity";
    if (live.hidden) return;
    live.replaceChildren(
      h("div", {class: "activity-kind", text: t("In progress")}),
      h("div", {class: "activity-text", text: current.text}),
      h("progress", {max: 100, value: current.percent, "aria-label": t("Current job")})
    );
  }

  function renderHistory() {
    title.textContent = t("Activity");
    subtitle.textContent = t("This launcher session");
    clear.disabled = !entries.length;
    body.replaceChildren();
    renderLive();
    if (!entries.length) {
      body.append(h("div", {class: "x-empty", text: current ? t("No finished tasks yet.") :
        t("Downloads, backups and launcher messages will appear here.")}));
    }
    entries.forEach(function (item) {
      body.append(h("div", {class: "activity-entry", "data-kind": item.kind}, [
        h("div", {class: "activity-meta"}, [
          h("span", {class: "activity-kind", text: KINDS[item.kind]}),
          h("time", {text: item.time})
        ]), h("div", {class: "activity-text", text: item.text})
      ]));
    });
    read();
  }

  function newsSection(label, lines) {
    var list = h("ul", {class: "news-list"});
    lines.forEach(function (line) { list.append(h("li", {text: line})); });
    body.append(h("section", {class: "news-section"}, [
      h("div", {class: "news-heading", text: label}), list
    ]));
  }

  function renderNews() {
    title.textContent = t("Release notes");
    subtitle.textContent = "MaestroLauncher" + (build ? " · " + build : "");
    refresh.disabled = checking;
    refresh.textContent = checking ? t("Checking…") : t("Check now");
    live.hidden = true;
    body.replaceChildren();
    newsSection(t("In this build"), [
      t("Log beside Play shows what the game writes while it runs, with search, warnings and errors."),
      t("Worlds can back themselves up after you play. Turn it on in Settings > Game."),
      t("The title bar and the edge of the window are dark, also when Windows is in light mode."),
      t("Many bugs are fixed. Worlds, mods, settings and logins are safer when something goes wrong halfway."),
      t("Instances > Newer Minecraft… shows which of your mods are ready, and makes a copy with them."),
      t("Instances > Copy settings… brings keybinds, servers and mod settings from another instance."),
      t("New instance > Import from another launcher… copies from Prism Launcher, MultiMC and CurseForge.")
    ]);
    var result = m.lastCheck();
    if (checking) return;
    if (!result || !result.ok) {
      body.append(h("p", {class: "x-hint", text:
        t("Published notes are unavailable. Check your connection and choose Check now to try again.")}));
      return;
    }
    var heading = t("Latest published · {version}", {version: result.version});
    if (result.published) heading += " · " + result.published;
    newsSection(heading, result.notes && result.notes.length ? result.notes : [t("No release notes were published.")]);
    if (result.available) {
      body.append(button("activity-about", t("View update in About"), function () {
        document.getElementById("about-toggle").click();
      }));
    }
  }

  function select(name) {
    tab = name;
    clear.hidden = tab !== "activity";
    refresh.hidden = tab === "activity";
    historyTab.setAttribute("aria-pressed", String(tab === "activity"));
    newsTab.setAttribute("aria-pressed", String(tab !== "activity"));
    if (tab === "activity") renderHistory();
    else renderNews();
    body.scrollTop = 0;
  }

  function read() {
    dot.hidden = true;
    toggle.setAttribute("aria-label", t("Activity and release notes"));
  }

  ui.register("activity", toggle, panel, function () {
    select(tab);
    var bridge = ui.api();
    if (build || !bridge) return;
    bridge.get_about_info().then(function (info) {
      if (info && info.ok) build = info.version;
      if (!panel.hidden && tab === "news") renderNews();
    }).catch(function () {});
  });

  document.getElementById("about-notes").addEventListener("click", function () {
    tab = "news";
    toggle.click();
    select("news");
  });

  window.addEventListener("maestro-checking", function () {
    checking = true;
    if (!panel.hidden && tab === "news") renderNews();
  });
  window.addEventListener("maestro-release", function () {
    checking = false;
    if (!panel.hidden && tab === "news") renderNews();
  });
  window.addEventListener("maestro-progress", function (event) {
    current = event.detail;
    if (!panel.hidden && tab === "activity") renderLive();
  });
  window.addEventListener("maestro-activity", function (event) {
    var kind = event.detail.kind;
    // Keep only short, local summaries. No raw log lines, user paths or authentication details.
    var text = String(event.detail.text || "").split(/\r?\n/)[0];
    if (/(@|https?:|[a-z]:[\\/]|\\\\|bearer |token|[a-z0-9_=-]{52,})/i.test(text)) {
      text = kind === "done" ? t("Task finished.") : t("Check the message below Play for details.");
    }
    text = text.slice(0, 240);
    if (!text || (entries.length && entries[0].kind === kind && entries[0].text === text)) return;
    entries.unshift({kind: kind, text: text, time: new Date().toLocaleTimeString(window.MaestroText.locale,
      {hour: "numeric", minute: "2-digit"})});
    entries.length = Math.min(20, entries.length);
    if (!panel.hidden && tab === "activity") renderHistory();
    else {
      dot.hidden = false;
      toggle.setAttribute("aria-label", t("Activity and release notes, unread activity"));
    }
  });
  toggle.addEventListener("click", function () {
    if (!panel.hidden && !dot.hidden) select("activity");
  });
})();
