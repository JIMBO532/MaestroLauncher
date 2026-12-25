/* The About panel with the update check, and the report a finished job can leave. */
(function () {
  "use strict";
  var t = window.MaestroText.t;
  var shell = window.MaestroShell; // app.js, and what the other panels put there
  var bridge = shell.bridge;
  var closeAccountPanel = shell.closeAccountPanel;
  var closeSettingsPanel = shell.closeSettingsPanel;
  var closeVersionMenu = shell.closeVersionMenu;
  var hasBridge = shell.hasBridge;
  var holdStatus = shell.holdStatus;
  var measureDockClearance = shell.measureDockClearance;

  /* ------------------------------------------------------------- about -- */

  var aboutToggle = document.getElementById("about-toggle");
  var aboutBadge = document.getElementById("about-badge");
  var aboutPanel = document.getElementById("about-panel");
  var aboutVersion = document.getElementById("about-version");
  var aboutUpdate = document.getElementById("about-update");
  var aboutUpdateText = document.getElementById("about-update-text");
  var aboutUpdateLink = document.getElementById("about-update-link");
  var aboutCheckButton = document.getElementById("about-check-update");
  var aboutLoaded = false;
  var latestUpdateUrl = null;
  var latestUpdateVersion = null;
  var updateInstallable = false;

  function showUpdateAvailable(payload) {
    latestUpdateUrl = payload.url;
    latestUpdateVersion = payload.version;
    updateInstallable = !!payload.installable;
    aboutBadge.hidden = false;
    aboutUpdate.hidden = false;
    aboutUpdate.removeAttribute("data-tone");
    aboutUpdateText.textContent = t("Version {version} is available.", {version: payload.version});
    // A release without a published checksum is never installed from here.
    aboutUpdateLink.textContent = updateInstallable ? t("Update now") : t("View release");
  }

  // Once an install has failed, the only offer left is the release page.
  function showUpdateFailed(message, url) {
    if (url) latestUpdateUrl = url;
    updateInstallable = false;
    aboutBadge.hidden = false;
    aboutUpdate.hidden = false;
    aboutUpdate.setAttribute("data-tone", "error");
    aboutUpdateText.textContent = message;
    aboutUpdateLink.textContent = t("Download it from the release page");
    holdStatus(message, "error");
    openAboutPanel();
  }

  function openAboutPanel() {
    measureDockClearance();
    aboutPanel.hidden = false;
    aboutToggle.setAttribute("aria-expanded", "true");
    if (aboutLoaded) return;
    aboutLoaded = true;
    if (!hasBridge()) {
      aboutVersion.textContent = t("Version unavailable in this preview");
      return;
    }
    bridge.get_about_info().then(function (result) {
      if (result && result.ok) {
        aboutVersion.textContent = t("Version {version}", {version: result.version});
      }
    });
  }

  function closeAboutPanel() {
    aboutPanel.hidden = true;
    aboutToggle.setAttribute("aria-expanded", "false");
  }

  aboutToggle.addEventListener("click", function (event) {
    event.stopPropagation();
    closeAccountPanel();
    shell.closeSkinsPanel();
    closeSettingsPanel();
    closeVersionMenu();
    shell.closeContentPanel();
    if (aboutPanel.hidden) {
      openAboutPanel();
    } else {
      closeAboutPanel();
    }
  });

  aboutUpdateLink.addEventListener("click", function (event) {
    event.stopPropagation();
    if (!hasBridge()) return;
    if (updateInstallable && latestUpdateVersion) {
      // install_update asks for confirmation natively, then reports
      // progress through the job channel and failure through onFailed. On
      // success the window closes and the installer reopens it.
      bridge.install_update(latestUpdateVersion).then(function (result) {
        if (result && !result.ok && result.error) showUpdateFailed(result.error, latestUpdateUrl);
      });
    } else if (latestUpdateUrl) {
      bridge.open_release_page(latestUpdateUrl);
    }
  });

  // -- links to the web. Python knows the addresses. --

  function sayUnopened(result) {
    if (result && !result.ok) holdStatus(result.error, "error");
  }
  document.getElementById("status-discord").addEventListener("click", function () {
    bridge.open_discord().then(sayUnopened);
  });
  document.getElementById("status-news").addEventListener("click", function () {
    bridge.open_minecraft_news().then(sayUnopened);
  });
  document.getElementById("report-bug").addEventListener("click", function () {
    bridge.open_bug_report().then(sayUnopened);
  });

  var manualCheck = false;
  var lastCheck = null;
  var checkLabel = aboutCheckButton.textContent.trim();
  var checkTimer;

  function checkReleases() {
    if (manualCheck) return;
    manualCheck = true;
    clearTimeout(checkTimer);
    aboutCheckButton.disabled = true;
    aboutCheckButton.textContent = t("Checking…");
    window.dispatchEvent(new Event("maestro-checking"));
    function failed() { window.__maestro.update.onChecked({ok: false}); }
    if (!hasBridge()) return failed();
    bridge.check_for_update().then(function (result) {
      if (!result || !result.ok) failed();
    }).catch(failed);
  }

  aboutCheckButton.addEventListener("click", function (event) {
    event.stopPropagation();
    checkReleases();
  });

  window.__maestro = window.__maestro || {};
  window.__maestro.update = {
    onChecked: function (payload) {
      lastCheck = payload;
      if (manualCheck) {
        manualCheck = false;
        aboutCheckButton.disabled = false;
        aboutCheckButton.textContent = !payload.ok ? t("Check failed · try again") :
          payload.available ? t("Update available") : t("You’re up to date");
        checkTimer = setTimeout(function () { aboutCheckButton.textContent = checkLabel; }, 4000);
      }
      window.dispatchEvent(new Event("maestro-release"));
    },
    onAvailable: function (payload) {
      // A failure notice outranks a later re-check's "available" -- the
      // one-click path just failed, so don't offer it again this session.
      if (aboutUpdate.getAttribute("data-tone") === "error") return;
      showUpdateAvailable(payload);
    },
    onFailed: function (payload) {
      showUpdateFailed(payload.message, payload.url);
    }
  };

  /* ------------------------------------------------------------ report -- */

  // A finished job with more to say than one status line holds -- the
  // optimization pack's skipped mods, prerelease builds and possible
  // conflicts, which in the status line would be overwritten by the
  // launch that follows. Stays until dismissed.

  var reportDialog = document.getElementById("report");
  var reportTitle = document.getElementById("report-title");
  var reportSummary = document.getElementById("report-summary");
  var reportBody = document.getElementById("report-body");
  var reportClose = document.getElementById("report-close");

  function showReport(payload) {
    reportTitle.textContent = payload.title || "";
    reportSummary.textContent = payload.summary || "";
    reportBody.replaceChildren();
    (payload.sections || []).forEach(function (section) {
      var heading = document.createElement("div");
      heading.className = "report__heading";
      heading.textContent = section.heading;
      reportBody.appendChild(heading);
      var list = document.createElement("ul");
      list.className = "report__list";
      (section.items || []).forEach(function (item) {
        var li = document.createElement("li");
        li.textContent = item;
        list.appendChild(li);
      });
      reportBody.appendChild(list);
    });
    reportDialog.hidden = false;
    reportClose.focus();
  }

  function closeReport() {
    reportDialog.hidden = true;
  }

  reportClose.addEventListener("click", function (event) {
    event.stopPropagation();
    closeReport();
  });
  reportDialog.addEventListener("click", function (event) {
    // Clicks inside stay inside, so the document-level handler that closes
    // the floating panels never sees them. Only Close or Escape dismisses
    // this, so a stray click cannot throw away unread text.
    event.stopPropagation();
  });

  window.__maestro = window.__maestro || {};
  window.__maestro.report = {
    onShow: showReport
  };

  // What app.js and the other panels use from here.
  shell.aboutPanel = aboutPanel;
  shell.aboutToggle = aboutToggle;
  shell.aboutUpdateLink = aboutUpdateLink;
  shell.checkReleases = checkReleases;
  shell.closeAboutPanel = closeAboutPanel;
  shell.closeReport = closeReport;
  shell.reportDialog = reportDialog;
  shell.showUpdateFailed = showUpdateFailed;
  Object.defineProperty(shell, "lastCheck", { get: function () { return lastCheck; } });
})();
