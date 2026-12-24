/* One project's page inside Content. What it shows was written by strangers, so
   Python sends it as pieces of text (core/markdown.py) and this file only ever
   sets textContent. Links are buttons: Python checks the address and opens it
   in the browser, and the launcher's own page never goes anywhere. */
(function () {
  "use strict";
  var t = window.MaestroText.t;

  var panel = document.getElementById("content-panel");
  var view = document.getElementById("content-details");
  var results = document.getElementById("content-results");
  var open = null; // {project, actions}

  function make(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  }

  function link(text, url) {
    var button = make("button", "content-details__link", text);
    button.type = "button";
    button.title = url;
    button.addEventListener("click", function () {
      window.Maestro.bridge.open_link(url).then(function (result) {
        if (result && !result.ok) window.Maestro.showError(result.error);
      });
    });
    return button;
  }

  function fill(node, spans) {
    spans.forEach(function (span) {
      var piece;
      if (span.href) piece = link(span.text, span.href);
      else if (span.code) piece = make("code", "", span.text);
      else piece = document.createTextNode(span.text);
      if (span.italic) { var em = make("em"); em.appendChild(piece); piece = em; }
      if (span.bold) { var strong = make("strong"); strong.appendChild(piece); piece = strong; }
      node.appendChild(piece);
    });
    return node;
  }

  function body(blocks) {
    var part = document.createDocumentFragment();
    var list = null;
    blocks.forEach(function (block) {
      if (block.kind !== "item") list = null;
      if (block.kind === "item") {
        if (!list) { list = make("ul"); part.appendChild(list); }
        var item = fill(make("li"), block.spans);
        item.setAttribute("data-level", String(block.level));
        list.appendChild(item);
      } else if (block.kind === "heading") part.appendChild(fill(make("h3"), block.spans));
      else if (block.kind === "rule") part.appendChild(make("hr"));
      else if (block.kind === "code") part.appendChild(make("pre", "", block.spans[0].text));
      else part.appendChild(fill(make(block.kind === "quote" ? "blockquote" : "p"), block.spans));
    });
    return part;
  }

  function start(title) {
    view.textContent = "";
    var bar = make("div", "content-details__bar");
    var back = make("button", "content-details__back", t("← Back to results"));
    back.type = "button";
    back.addEventListener("click", function (event) {
      event.stopPropagation();
      var actions = open && open.actions;
      close();
      if (actions) actions.back();
    });
    bar.appendChild(back);
    view.appendChild(bar);
    view.appendChild(make("h2", "", title));
    return bar;
  }

  // The same button as in the list, which knows whether it is installed.
  function refresh() {
    var button = open && open.install;
    if (!button) return;
    var state = open.actions.button().getAttribute("data-state");
    button.setAttribute("data-state", state);
    button.disabled = state !== "not-installed";
    button.textContent = open.actions.button().textContent;
  }

  function close() {
    open = null;
    view.hidden = true;
    results.hidden = false;
    panel.removeAttribute("data-details");
  }

  function facts(pairs) {
    var line = make("p", "content-details__facts");
    pairs.filter(function (pair) { return pair[1]; }).forEach(function (pair, index) {
      if (index) line.appendChild(document.createTextNode(" · "));
      if (pair[0]) line.appendChild(document.createTextNode(pair[0] + " "));
      line.appendChild(make("strong", "", pair[1]));
    });
    return line;
  }

  window.__maestro = window.__maestro || {};
  window.__maestro.details = {
    close: close,
    refresh: refresh,
    open: function (project, title, version, actions) {
      open = { project: project, actions: actions, version: version };
      start(title);
      view.appendChild(make("p", "content-details__facts", t("Loading…")));
      results.hidden = true;
      view.hidden = false;
      view.scrollTop = 0;
      panel.setAttribute("data-details", "");
      view.querySelector("button").focus();
      window.Maestro.bridge.content_details(project, version, window.Maestro.selection().variant).then(function (result) {
        if (result && !result.ok) window.__maestro.details.onError({ project: project, error: result.error });
      });
    },
    onError: function (payload) {
      if (!open || open.project !== payload.project) return;
      view.lastChild.textContent = payload.error || t("This page could not be loaded.");
    },
    onLoaded: function (payload) {
      if (!open || open.project !== payload.project) return;
      var actions = open.actions;
      var bar = start(payload.title);
      if (payload.version) {
        var install = make("button", "content-panel__result-install", t("Install"));
        install.type = "button";
        install.addEventListener("click", function (event) {
          event.stopPropagation();
          close();
          actions.install();
        });
        bar.appendChild(install);
        open.install = install;
        refresh();
      }
      view.appendChild(make("p", "", payload.description));
      view.appendChild(payload.version
        ? facts([[t("Version"), payload.version.number], [t("from"), payload.version.date], ["", {beta: t("beta"), alpha: t("alpha")}[payload.version.type]]])
        : make("p", "content-details__facts", 
            (payload.onlyBetas ? t("Only beta versions for Minecraft {version} yet.", {version: open.version}) : t("No version for Minecraft {version} yet.", {version: open.version}))));
      view.appendChild(facts([
        [t("Downloads"), payload.downloads.toLocaleString(window.MaestroText.locale)], [t("Followers"), payload.followers.toLocaleString(window.MaestroText.locale)],
        [t("Updated"), payload.updated], [t("License"), payload.license], ["", payload.side]
      ]));
      if (payload.needs.length) view.appendChild(facts([[t("Also needs"), payload.needs.join(", ")]]));
      if (payload.optional.length) view.appendChild(facts([[t("Works well with"), payload.optional.join(", ")]]));
      var links = make("div", "content-details__links");
      payload.links.forEach(function (entry) { links.appendChild(link(entry.label, entry.url)); });
      view.appendChild(links);
      view.appendChild(body(payload.body));
      view.scrollTop = 0;
      view.querySelector("button").focus();
    }
  };
})();
