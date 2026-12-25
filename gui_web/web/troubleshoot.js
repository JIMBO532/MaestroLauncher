/* Before and after a game that won't start: the pre-flight checklist, Repair, the crash card and Copy logs. */
(function () {
  "use strict";
  var t = window.MaestroText.t;
  var shell = window.MaestroShell; // app.js, and what the other panels put there
  var bridge = shell.bridge;
  var currentMemoryMb = shell.currentMemoryMb;
  var flashStatus = shell.flashStatus;
  var formatGb = shell.formatGb;
  var hasBridge = shell.hasBridge;
  var holdStatus = shell.holdStatus;
  var setRamValue = shell.setRamValue;
  var startPlay = shell.startPlay;
  var writeLocal = shell.writeLocal;

  /* --------------------------------------------------------- pre-flight -- */

  // Only ever shown when Play found something: every check with its verdict,
  // and a button for each fix that has one. "Auto-fix RAM" and "Launch
  // anyway" go straight back through startPlay, so the checks run again.

  var preflightDialog = document.getElementById("preflight");
  var preflightSummary = document.getElementById("preflight-summary");
  var preflightList = document.getElementById("preflight-list");
  var preflightRamButton = document.getElementById("preflight-ram");
  var preflightRepairButton = document.getElementById("preflight-repair");
  var preflightMissingButton = document.getElementById("preflight-missing");
  var preflightModsButton = document.getElementById("preflight-mods");
  var preflightCancelButton = document.getElementById("preflight-cancel");
  var preflightLaunchButton = document.getElementById("preflight-launch");
  var preflightResult = null;

  var CHECK_ICONS = { ok: "✓", warn: "!", block: "✕" };
  var CHECK_WORDS = { ok: t("OK"), warn: t("Worth fixing"), block: t("Must fix") };

  function updatePreflightLaunch() {
    if (!preflightResult) return;
    preflightLaunchButton.disabled = shell.jobBusy || !!preflightResult.blocked;
  }

  function showPreflight(result) {
    preflightResult = result;
    var problems = (result.checks || []).filter(function (check) { return check.status !== "ok"; });
    preflightSummary.textContent = result.blocked
      ? t("Minecraft can't start until the problem marked Must fix is fixed.")
      : (problems.length === 1 ? t("Minecraft will probably start, but this is worth fixing first.") : t("Minecraft will probably start, but these are worth fixing first."));
    preflightList.replaceChildren();
    var fixes = {};
    (result.checks || []).forEach(function (check) {
      var item = document.createElement("li");
      item.className = "checklist__item";
      item.setAttribute("data-status", check.status);
      var icon = document.createElement("span");
      icon.className = "checklist__icon";
      icon.setAttribute("aria-hidden", "true");
      icon.textContent = CHECK_ICONS[check.status] || "?";
      var text = document.createElement("div");
      text.className = "checklist__text";
      var title = document.createElement("div");
      title.className = "checklist__title";
      title.textContent = check.title;
      var verdict = document.createElement("span");
      verdict.className = "checklist__verdict";
      verdict.textContent = CHECK_WORDS[check.status] || check.status;
      title.appendChild(verdict);
      var detail = document.createElement("div");
      detail.className = "checklist__detail";
      detail.textContent = check.detail;
      text.appendChild(title);
      text.appendChild(detail);
      item.appendChild(icon);
      item.appendChild(text);
      preflightList.appendChild(item);
      if (check.status !== "ok" && check.fix) fixes[check.fix] = true;
    });
    preflightRamButton.hidden = !fixes.auto_fix_ram;
    preflightRamButton.textContent = t("Auto-fix RAM ({memory})", {memory: formatGb(result.recommendedMemoryMb)});
    preflightRepairButton.hidden = !fixes.repair;
    preflightMissingButton.hidden = !fixes.install_missing;
    preflightModsButton.hidden = !fixes.open_mods;
    preflightLaunchButton.textContent = result.blocked ? t("Launch") : t("Launch anyway");
    preflightLaunchButton.title = result.blocked ? t("Fix the problem marked Must fix first.") : "";
    updatePreflightLaunch();
    preflightDialog.hidden = false;
    var first = !preflightRamButton.hidden ? preflightRamButton
      : !preflightRepairButton.hidden ? preflightRepairButton
      : !preflightMissingButton.hidden ? preflightMissingButton
      : !preflightModsButton.hidden ? preflightModsButton : preflightCancelButton;
    first.focus();
  }

  function closePreflight() {
    preflightDialog.hidden = true;
    preflightResult = null;
  }

  preflightDialog.addEventListener("click", function (event) {
    event.stopPropagation();
  });
  preflightCancelButton.addEventListener("click", closePreflight);
  preflightMissingButton.addEventListener("click", function () {
    var request = preflightResult && preflightResult.request;
    if (!request) return;
    closePreflight();
    bridge.install_missing_mods(request.version, request.variant, request.join || null).then(function (result) {
      if (result && !result.ok && result.error) holdStatus(result.error, "error");
    });
  });
  preflightModsButton.addEventListener("click", function () {
    var request = preflightResult && preflightResult.request;
    closePreflight();
    // Join and Friends can start another version than the one beside Play.
    if (request) window.Maestro.selectInstance(request);
    if (document.getElementById("mods-panel").hidden) document.getElementById("mods-toggle").click();
  });
  preflightRamButton.addEventListener("click", function () {
    var result = preflightResult;
    if (!result || !result.request) return;
    if (result.request.instanceMemory) {
      var request = result.request;
      preflightRamButton.disabled = true;
      bridge.set_instance_memory(request.version, request.variant, result.recommendedMemoryMb)
        .then(function (saved) {
          if (preflightResult !== result) return;
          if (!saved || !saved.ok) {
            holdStatus((saved && saved.error) || t("Could not save this instance’s memory."), "error");
            return;
          }
          closePreflight();
          startPlay(request.version, request.variant, request.join, false);
        }).catch(function () {
          holdStatus(t("Could not save this instance’s memory. Please try again."), "error");
        }).finally(function () { preflightRamButton.disabled = shell.jobBusy; });
      return;
    }
    setRamValue(result.recommendedMemoryMb);
    writeLocal("maestro.memoryMb", String(result.recommendedMemoryMb));
    closePreflight();
    flashStatus(t("Memory set to {memory}. Checking again...", {memory: formatGb(result.recommendedMemoryMb)}));
    startPlay(result.request.version, result.request.variant, result.request.join, false);
  });
  preflightRepairButton.addEventListener("click", function () {
    var request = preflightResult && preflightResult.request;
    if (!request) return;
    closePreflight();
    startRepair(request.version, request.variant);
  });
  preflightLaunchButton.addEventListener("click", function () {
    var result = preflightResult;
    if (!result || !result.request || result.blocked) return;
    closePreflight();
    startPlay(result.request.version, result.request.variant, result.request.join, true);
  });

  window.__maestro.preflight = {
    onResult: showPreflight,
    // The missing mods are in: the same Play again, checks included, once
    // that job has let go (see onBusy).
    onFixed: function (request) { shell.playWhenIdle = request; }
  };

  /* ------------------------------------------------------------- repair -- */

  var repairButton = document.getElementById("repair-game");
  var jobCancelButton = document.getElementById("job-cancel");

  function startRepair(version, variant) {
    if (!hasBridge()) {
      holdStatus(t("Repair needs the app window, not a plain browser preview."), "error");
      return;
    }
    bridge.repair_game(version, variant).then(function (result) {
      if (result && !result.ok && result.error) holdStatus(result.error, "error");
    });
  }

  function repairSelected() {
    if (!shell.currentSelection) {
      holdStatus(t("Pick a version first, then click Repair again."), "error");
      return;
    }
    startRepair(shell.currentSelection.version, shell.currentSelection.variant);
  }

  jobCancelButton.addEventListener("click", function (event) {
    event.stopPropagation();
    jobCancelButton.disabled = true;
    bridge.cancel_repair().then(function (result) {
      if (result && result.ok) return;
      jobCancelButton.disabled = false;
      if (result && result.error) holdStatus(result.error, "error");
    });
  });

  window.__maestro.repair = {
    onStarted: function () {
      jobCancelButton.disabled = false;
      jobCancelButton.hidden = false;
    },
    onFinished: function () {
      jobCancelButton.hidden = true;
    }
  };

  /* ------------------------------------------------ crash + copy logs -- */

  var crashDialog = document.getElementById("crash");
  var crashMessage = document.getElementById("crash-message");
  var badmodDialog = document.getElementById("badmod");
  var crashOpenReport = document.getElementById("crash-open-report");
  var crashClose = document.getElementById("crash-close");
  var crashCopyLogs = document.getElementById("crash-copy-logs");
  var supportDialog = document.getElementById("support");
  var supportMessage = document.getElementById("support-message");
  var supportOpenFolder = document.getElementById("support-open-folder");
  var supportClose = document.getElementById("support-close");
  var copyLogButtons = document.querySelectorAll('[data-action="copy-logs"]');
  var COPY_LOGS_LABEL = t("Copy logs for help");

  var crashWhy = document.getElementById("crash-why");
  var crashFix = document.getElementById("crash-fix");
  var crashFound = null;

  // One button for the cause app.py found (core/crashhelp.py names them).
  // Each gives a promise of {ok, error, text}, or nothing when it only opens something.
  var CRASH_FIXES = {
    memory: {
      label: function (found) { return t("Give it {memory}", {memory: formatGb(found.memoryMb)}); },
      run: function (found, request) {
        if (request.instanceMemory) return bridge.set_instance_memory(request.version, request.variant, found.memoryMb);
        setRamValue(found.memoryMb);
        writeLocal("maestro.memoryMb", String(found.memoryMb));
        return Promise.resolve({ ok: true });
      },
      done: function (found) { return t("Memory set to {memory}. Press Play to try again.", {memory: formatGb(found.memoryMb)}); }
    },
    missing: {
      label: function () { return t("Install missing mod"); },
      run: function (found, request) { return bridge.install_missing_mods(request.version, request.variant, null); }
    },
    mods: {
      label: function () { return t("Open Mods"); },
      run: function (found, request) {
        window.Maestro.selectInstance(request);
        if (document.getElementById("mods-panel").hidden) document.getElementById("mods-toggle").click();
      }
    },
    repair: {
      label: function () { return t("Repair"); },
      run: function (found, request) { startRepair(request.version, request.variant); }
    },
    java: {
      label: function () { return t("Use Minecraft's own Java"); },
      run: function (found, request) { return bridge.choose_instance_java(request.version, request.variant, true); },
      done: function () { return t("Java is back to Automatic. Press Play to try again."); }
    },
    javaOptions: {
      label: function () { return t("Remove Java options"); },
      run: function (found, request) { return bridge.set_instance_java_options(request.version, request.variant, "", 0); },
      done: function () { return t("Java options removed. Press Play to try again."); }
    },
    config: {
      label: function () { return t("Reset that file"); },
      run: function () { return bridge.crash_reset_config(); },
      done: function (found, result) { return result.text; }
    }
  };

  crashFix.addEventListener("click", function () {
    var found = crashFound, fix = found && CRASH_FIXES[found.fix];
    if (!fix) return;
    crashDialog.hidden = true;
    var work = fix.run(found, found.request);
    if (!work) return;
    work.then(function (result) {
      if (!result || !result.ok) holdStatus((result && result.error) || t("That did not work. Please try again."), "error");
      else if (fix.done) holdStatus(fix.done(found, result), "ok");
    });
  });

  function showCrash(payload) {
    crashFound = payload;
    crashWhy.textContent = payload.why || "";
    crashWhy.hidden = !payload.why;
    crashMessage.textContent = payload.message;
    crashMessage.classList.toggle("report__hint", !!payload.why);
    var fix = CRASH_FIXES[payload.fix];
    crashFix.hidden = !fix;
    if (fix) crashFix.textContent = fix.label(payload);
    crashOpenReport.hidden = !payload.hasReport;
    document.getElementById("crash-badmod").hidden = !payload.findBadMod;
    crashDialog.hidden = false;
    (fix ? crashFix : crashCopyLogs).focus();
  }

  function setCopyLogsSaving(saving) {
    Array.prototype.forEach.call(copyLogButtons, function (button) {
      button.disabled = saving;
      button.textContent = saving ? t("Saving logs…") : COPY_LOGS_LABEL;
    });
  }

  // Settings and About describe whatever is selected now; the crash card
  // describes the game that just stopped (app.py remembers that one).
  function copyLogs(version, variant) {
    if (!hasBridge()) {
      holdStatus(t("Copying logs needs the app window, not a plain browser preview."), "error");
      return;
    }
    bridge.copy_logs(version || null, variant || null, currentMemoryMb()).then(function (result) {
      if (result && !result.ok && result.error) holdStatus(result.error, "error");
    });
  }

  function copyLogsForSelection() {
    if (!shell.currentSelection) {
      holdStatus(t("Pick a version first, then click Copy logs again."), "error");
      return;
    }
    copyLogs(shell.currentSelection.version, shell.currentSelection.variant);
  }

  crashDialog.addEventListener("click", function (event) {
    event.stopPropagation();
  });
  supportDialog.addEventListener("click", function (event) {
    event.stopPropagation();
  });
  crashClose.addEventListener("click", function () {
    crashDialog.hidden = true;
  });
  crashCopyLogs.addEventListener("click", function () {
    copyLogs(null, null);
  });
  crashOpenReport.addEventListener("click", function () {
    bridge.open_crash_report().then(function (result) {
      if (result && !result.ok && result.error) holdStatus(result.error, "error");
    });
  });
  document.getElementById("about-copy-logs").addEventListener("click", function (event) {
    event.stopPropagation();
    shell.closeAboutPanel();
    copyLogsForSelection();
  });
  supportClose.addEventListener("click", function () {
    supportDialog.hidden = true;
  });
  supportOpenFolder.addEventListener("click", function () {
    bridge.open_support_folder().then(function (result) {
      if (result && !result.ok && result.error) holdStatus(result.error, "error");
    });
  });

  window.__maestro.support = {
    onSaving: function () {
      setCopyLogsSaving(true);
    },
    onSaved: function (payload) {
      setCopyLogsSaving(false);
      crashDialog.hidden = true;
      supportMessage.textContent = payload.message;
      supportDialog.setAttribute("data-copied", payload.copied || "none");
      supportDialog.hidden = false;
      supportClose.focus();
    },
    onFailed: function () {
      // The reason is already in the status line, held, as an error.
      setCopyLogsSaving(false);
    }
  };

  // What app.js and the other panels use from here.
  shell.badmodDialog = badmodDialog;
  shell.closePreflight = closePreflight;
  shell.copyLogsForSelection = copyLogsForSelection;
  shell.crashDialog = crashDialog;
  shell.preflightDialog = preflightDialog;
  shell.preflightLaunchButton = preflightLaunchButton;
  shell.preflightMissingButton = preflightMissingButton;
  shell.preflightRamButton = preflightRamButton;
  shell.preflightRepairButton = preflightRepairButton;
  shell.repairButton = repairButton;
  shell.repairSelected = repairSelected;
  shell.showCrash = showCrash;
  shell.supportDialog = supportDialog;
  shell.updatePreflightLaunch = updatePreflightLaunch;
})();
