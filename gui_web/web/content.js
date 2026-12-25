/* The Content panel: search Modrinth, install a result, import local files. */
(function () {
  "use strict";
  var t = window.MaestroText.t;
  var shell = window.MaestroShell; // app.js, and what the other panels put there
  var bridge = shell.bridge;
  var closeAccountPanel = shell.closeAccountPanel;
  var closeSettingsPanel = shell.closeSettingsPanel;
  var closeVersionMenu = shell.closeVersionMenu;
  var findPack = shell.findPack;
  var hasBridge = shell.hasBridge;
  var holdStatus = shell.holdStatus;
  var measureDockClearance = shell.measureDockClearance;

  // The Content panel: search Modrinth, pick a type,
  // install a result, or import local files -- all filtered to the version
  // chosen in the selector above. Search and install are both network calls,
  // so both go through Api.search_content()/install_content(), which run on
  // a background thread in app.py and push results back here, the same
  // fire-and-forget-then-push shape list_versions()/install_variant() use.

  // Whole sentences, because other languages change the words around the type too.
  function contentText() {
    var version = {version: shell.currentSelection ? shell.currentSelection.version : ""};
    return {
      mod: { search: t("Search Modrinth for mods."), looking: t("Looking up mods for {version}...", version) },
      resourcepack: { search: t("Search Modrinth for resource packs."), looking: t("Looking up resource packs for {version}...", version) },
      shader: { search: t("Search Modrinth for shaders."), looking: t("Looking up shaders for {version}...", version) }
    }[currentContentType];
  }

  var contentToggle = document.getElementById("content-toggle");
  var contentPanel = document.getElementById("content-panel");
  var typeButtons = contentPanel.querySelectorAll(".content-panel__type");
  var searchInput = document.getElementById("content-search-input");
  var searchButton = document.getElementById("content-search-button");
  var resultsList = document.getElementById("content-results");
  var resultsHint = document.getElementById("content-hint");
  var addFilesButton = document.getElementById("content-add-files");
  var contentFileInput = document.getElementById("content-file-input");
  var contentDropzone = document.getElementById("content-dropzone");
  var resultTemplate = document.getElementById("content-result-template");

  var currentContentType = "mod";
  var contentVanillaNote = document.getElementById("content-vanilla-note");

  // Content installs for the selection's mod loader, into the selected variant's folder:
  // Fabric · Optimized has its own, Fabric and Vanilla share one. With
  // Vanilla selected the files land in Fabric's folder, but mods
  // only load once Fabric is what is played.
  function updateContentNote() {
    if (!contentVanillaNote) return;
    var isolated = shell.currentSelection && findPack(shell.currentSelection.variant);
    contentVanillaNote.hidden = !(shell.currentSelection && (shell.currentSelection.variant === "vanilla" ||
      (isolated && isolated.loader === "vanilla")));
    contentVanillaNote.textContent = isolated
      ? t("This Vanilla instance can use resource packs. Choose an instance with a mod loader for mods and shaders.")
      : t("Vanilla is selected. Mods install into Fabric and only load when you play Fabric. Shaders need Fabric or Optimized.");
  }

  function openContentPanel() {
    loadCategories();
    measureDockClearance();
    contentPanel.hidden = false;
    contentToggle.setAttribute("aria-expanded", "true");
  }

  function closeContentPanel() {
    contentPanel.hidden = true;
    contentToggle.setAttribute("aria-expanded", "false");
  }

  contentToggle.addEventListener("click", function (event) {
    event.stopPropagation();
    closeAccountPanel();
    shell.closeSkinsPanel();
    closeSettingsPanel();
    closeVersionMenu();
    shell.closeAboutPanel();
    if (contentPanel.hidden) {
      openContentPanel();
    } else {
      closeContentPanel();
    }
  });

  function showHint(text) {
    resultsHint.textContent = text;
    resultsHint.hidden = false;
  }

  var sortSelect = document.getElementById("content-sort");
  var categorySelect = document.getElementById("content-category");
  var moreButton = document.getElementById("content-more");
  // The search on screen, so Load more goes on with it and not with what was typed since.
  var lastSearch = null;
  var categories = {};

  function fillCategories() {
    categorySelect.textContent = "";
    [""].concat(categories[currentContentType] || []).forEach(function (name) {
      var option = document.createElement("option");
      option.value = name;
      option.textContent = name ? name.charAt(0).toUpperCase() + name.slice(1).replace(/-/g, " ") : t("All categories");
      categorySelect.appendChild(option);
    });
  }

  function loadCategories() {
    if (!hasBridge() || categories.mod) return;
    bridge.content_categories().then(function (result) {
      if (!result || !result.ok) return;
      categories = result.categories;
      fillCategories();
    });
  }
  fillCategories();

  // The bundles make room for what was searched for.
  function showBundles() {
    document.getElementById("content-bundles").hidden = currentContentType !== "mod" || !!lastSearch;
  }

  function clearResults() {
    lastSearch = null;
    showBundles();
    moreButton.hidden = true;
    closeDetails();
    var rows = resultsList.querySelectorAll(".content-panel__result");
    Array.prototype.forEach.call(rows, function (row) {
      row.remove();
    });
  }

  Array.prototype.forEach.call(typeButtons, function (button) {
    button.addEventListener("click", function () {
      if (button.getAttribute("aria-selected") === "true" && !lastSearch) return;
      currentContentType = button.getAttribute("data-type");
      Array.prototype.forEach.call(typeButtons, function (other) {
        other.setAttribute("aria-selected", other === button ? "true" : "false");
      });
      clearResults();
      fillCategories();
      showHint(contentText().search);
    });
  });

  // What is on screen was looked up for another version, and would install for this one.
  window.addEventListener("maestro-selection", function () {
    if (!lastSearch || (lastSearch.version === shell.currentSelection.version && lastSearch.variant === shell.currentSelection.variant)) return;
    clearResults();
    showHint(contentText().search);
  });

  function findResultRow(project) {
    return resultsList.querySelector('.content-panel__result[data-project="' + project + '"]');
  }

  function doContentSearch() {
    var query = searchInput.value.trim();
    if (!shell.currentSelection) {
      showHint(t("Pick a version on the home screen first."));
      return;
    }
    if (!hasBridge()) {
      showHint(t("Search needs the app window, not a plain browser preview."));
      return;
    }
    clearResults();
    showHint(query
      ? t("Searching Modrinth for \"{query}\" (Minecraft {version})...", {query: query, version: shell.currentSelection.version})
      : contentText().looking);
    lastSearch = {
      query: query, type: currentContentType, version: shell.currentSelection.version,
      sort: sortSelect.value, category: categorySelect.value, offset: 0, variant: shell.currentSelection.variant
    };
    showBundles();
    runSearch(function (error) { showHint(error || t("Search could not start.")); });
  }

  function runSearch(refused) {
    var s = lastSearch;
    bridge.search_content(s.query, s.type, s.version, s.sort, s.category, s.offset, s.variant).then(function (result) {
      if (result && !result.ok) refused(result.error);
    });
  }

  function resetMore(text) {
    moreButton.disabled = false;
    moreButton.textContent = text || t("Load more");
  }

  moreButton.addEventListener("click", function () {
    if (!lastSearch || !hasBridge()) return;
    moreButton.disabled = true;
    moreButton.textContent = t("Loading...");
    runSearch(function (error) {
      resetMore(t("Try again"));
      if (error) holdStatus(error, "error");
    });
  });

  // Choosing an order or a category is a search in itself.
  [sortSelect, categorySelect].forEach(function (select) {
    select.addEventListener("change", doContentSearch);
  });

  searchButton.addEventListener("click", doContentSearch);
  searchInput.addEventListener("keydown", function (event) {
    if (event.key === "Enter") doContentSearch();
  });

  function closeDetails() {
    if (window.__maestro.details) window.__maestro.details.close();
  }

  resultsList.addEventListener("click", function (event) {
    var title = event.target.closest(".content-panel__result-title");
    if (title && shell.currentSelection) {
      var chosen = title.closest(".content-panel__result");
      window.__maestro.details.open(chosen.getAttribute("data-project"), title.textContent, shell.currentSelection.version, {
        install: function () { chosen.querySelector(".content-panel__result-install").click(); },
        button: function () { return chosen.querySelector(".content-panel__result-install"); },
        back: function () { title.focus(); }
      });
      return;
    }
    var button = event.target.closest(".content-panel__result-install");
    if (!button) return;
    if (button.getAttribute("data-state") !== "not-installed") return;
    if (!shell.currentSelection) {
      showHint(t("Pick a version on the home screen first."));
      return;
    }
    installContent(button.closest(".content-panel__result").getAttribute("data-project"), []);
  });

  // "accepted" is what someone has already been told comes along (see onInstallNeeds).
  function installContent(project, accepted) {
    var row = findResultRow(project);
    var button = row && row.querySelector(".content-panel__result-install");
    if (!button || !shell.currentSelection) return;
    clearNeeds(row);
    button.setAttribute("data-state", "installing");
    button.textContent = "0%";
    bridge.install_content(project, currentContentType, shell.currentSelection.version, shell.currentSelection.variant, accepted).then(function (result) {
      if (result && !result.ok) {
        window.__maestro.content.onInstallError({ project: project, error: result.error });
        if (result.error) holdStatus(result.error, "error");
      }
    });
  }

  function clearNeeds(row) {
    var needs = row.querySelector(".content-panel__needs");
    if (needs) needs.remove();
  }

  function resetInstall(row) {
    var button = row && row.querySelector(".content-panel__result-install");
    if (!button) return;
    button.setAttribute("data-state", "not-installed");
    button.textContent = t("Install");
    window.__maestro.details.refresh();
  }

  function chooseContentFiles() {
    if (!shell.currentSelection) {
      showHint(t("Pick a version on the home screen first."));
      return;
    }
    if (!hasBridge()) {
      console.log("[not wired] importing local files needs the app window, not a plain browser preview.");
      return;
    }
    bridge.pick_content_files().then(function (result) {
      if (result && result.ok && result.paths && result.paths.length) {
        bridge.import_content_files(result.paths, shell.currentSelection.version, shell.currentSelection.variant).then(reportRefusedImport);
      }
    });
  }

  function reportRefusedImport(result) {
    if (result && !result.ok && result.error) holdStatus(result.error, "error");
  }

  addFilesButton.addEventListener("click", chooseContentFiles);

  // No bridge means a plain browser preview, where a <input type=file> only
  // ever hands back a fake path -- there is no way to import for real here,
  // so this exists to fail honestly rather than pretend to work.
  contentFileInput.addEventListener("change", function () {
    console.log("[not wired] importing local files needs the app window, not a plain browser preview.");
    contentFileInput.value = "";
  });

  // Visual feedback only -- the real drop (and the real file paths) are
  // handled on the Python side via window.dom, registered on this same
  // element in app.py's _register_content_dropzone(). See that function's
  // docstring for why a drop needs a different mechanism from everything
  // else on this page.
  contentDropzone.addEventListener("dragenter", function () {
    contentDropzone.classList.add("is-active");
  });
  contentDropzone.addEventListener("dragleave", function () {
    contentDropzone.classList.remove("is-active");
  });
  contentDropzone.addEventListener("drop", function () {
    contentDropzone.classList.remove("is-active");
  });

  window.__maestro = window.__maestro || {};
  window.__maestro.content = {
    onStatus: function (text) {
      showHint(text);
    },
    onResults: function (payload) {
      var results = (payload && payload.results) || [];
      var offset = (payload && payload.offset) || 0;
      var search = lastSearch;
      if (!search) return; // Another version or tab was chosen since.
      if (!offset) clearResults();
      lastSearch = search;
      showBundles();
      if (!results.length && !offset) {
        showHint(t("Nothing matched that search."));
        return;
      }
      resultsHint.hidden = true;
      results.forEach(function (hit) {
        // The list moves while someone reads it: the next page can repeat a project.
        if (findResultRow(hit.slug || hit.projectId)) return;
        var fragment = resultTemplate.content.cloneNode(true);
        var row = fragment.querySelector(".content-panel__result");
        row.setAttribute("data-project", hit.slug || hit.projectId);
        row.querySelector(".content-panel__result-title").textContent = hit.title;
        row.querySelector(".content-panel__result-meta").textContent =
          t("{author} — {downloads} downloads", {author: hit.author, downloads: hit.downloads.toLocaleString(window.MaestroText.locale)});
        row.querySelector(".content-panel__result-about").textContent = hit.description || "";
        resultsList.insertBefore(fragment, moreButton);
      });
      resetMore();
      if (lastSearch) lastSearch.offset = offset + results.length;
      moreButton.hidden = !lastSearch || !results.length || offset + results.length >= (payload.total || 0);
    },
    onError: function (message) {
      if (lastSearch && lastSearch.offset) resetMore(t("Try again"));
      else showHint(t("Search failed: {message}", {message: message}));
    },
    onInstallProgress: function (payload) {
      var row = findResultRow(payload.project);
      var button = row && row.querySelector(".content-panel__result-install");
      if (button) button.textContent = payload.percent + "%";
      window.__maestro.details.refresh();
    },
    onInstallComplete: function (payload) {
      var row = findResultRow(payload.project);
      var button = row && row.querySelector(".content-panel__result-install");
      if (button) {
        button.setAttribute("data-state", "installed");
        button.textContent = t("Installed");
        window.__maestro.details.refresh();
      }
    },
    // Nothing is downloaded yet: say what comes along and let them decide.
    onInstallNeeds: function (payload) {
      var row = findResultRow(payload.project);
      if (!row) return;
      resetInstall(row);
      clearNeeds(row);
      var box = document.createElement("div");
      box.className = "content-panel__needs";
      var text = document.createElement("div");
      text.className = "content-panel__needs-text";
      text.setAttribute("role", "status");
      text.textContent = [
        payload.needs.length ? t("Also needs: {names}.", {names: payload.needs.join(", ")}) : "",
        payload.enable.length ? t("Turns on: {names}.", {names: payload.enable.join(", ")}) : ""
      ].filter(Boolean).join(" ");
      var all = document.createElement("button");
      all.type = "button";
      all.className = "content-panel__result-install";
      all.setAttribute("data-state", "needs");
      all.textContent = payload.needs.length ? t("Install all {count}", {count: payload.needs.length + 1}) : t("Install");
      all.addEventListener("click", function () { installContent(payload.project, payload.accept); });
      var cancel = document.createElement("button");
      cancel.type = "button";
      cancel.className = "content-panel__needs-cancel";
      cancel.textContent = t("Cancel");
      cancel.addEventListener("click", function () {
        clearNeeds(row);
        row.querySelector(".content-panel__result-install").focus();
      });
      box.appendChild(text);
      box.appendChild(all);
      box.appendChild(cancel);
      // Both buttons take this box away, and a click from something no longer on
      // the page counts as one outside the panel, which closes it.
      box.addEventListener("click", function (event) { event.stopPropagation(); });
      row.appendChild(box);
      all.focus();
    },
    onInstallError: function (payload) {
      resetInstall(findResultRow(payload.project));
      console.log("[content] install failed: " + payload.error);
    },
    onFilesDropped: function (payload) {
      var paths = (payload && payload.paths) || [];
      if (!paths.length) return;
      if (!shell.currentSelection) {
        console.log("[content] pick a version first.");
        return;
      }
      if (!hasBridge()) return;
      bridge.import_content_files(paths, shell.currentSelection.version, shell.currentSelection.variant).then(reportRefusedImport);
    },
    onImportProgress: function (payload) {
      contentDropzone.textContent = payload.status + " (" + payload.percent + "%)";
    },
    onImportComplete: function (payload) {
      contentDropzone.textContent = t("Drop jars and pack zips here");
      console.log("[content] " + payload.summary);
    }
  };

  // What app.js and the other panels use from here.
  shell.addFilesButton = addFilesButton;
  shell.categorySelect = categorySelect;
  shell.closeContentPanel = closeContentPanel;
  shell.contentDropzone = contentDropzone;
  shell.contentPanel = contentPanel;
  shell.contentToggle = contentToggle;
  shell.moreButton = moreButton;
  shell.searchButton = searchButton;
  shell.searchInput = searchInput;
  shell.sortSelect = sortSelect;
  shell.updateContentNote = updateContentNote;
})();
