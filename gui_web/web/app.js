/* The page's own shell: the way into Python, the background, the version
 * selector, the status line, accounts and Play. The panels are in files of
 * their own, loaded after this one, see window.MaestroShell further down.
 */

(function () {
  "use strict";
  var t = window.MaestroText.t;

  /* --------------------------------------------------------------- shell -- */

  // A launcher is not a web page: dragging images or opening a context menu
  // immediately breaks the illusion of a native window. This does not touch
  // OS file drags onto the window -- those are dragenter/dragover/drop, not
  // dragstart, and are handled separately below.
  document.addEventListener("dragstart", function (event) {
    event.preventDefault();
  });
  document.addEventListener("contextmenu", function (event) {
    event.preventDefault();
  });

  // Every control on this screen is wired to core/ now. The "[not wired]"
  // reporter that used to live here has nothing left to report.

  // Every call into Python goes through here (extra.js and the tabs get it as
  // window.Maestro.bridge). A call that fails outright answers {ok: false,
  // error} just like app.py's own refusals, so whatever switched a button off
  // for the call always hears back, switches it on again and says why.
  var CALL_FAILED = t("Something went wrong inside the launcher. Try again; if it keeps happening, restart MaestroLauncher.");

  var bridge = new Proxy({}, {
    get: function (_, name) {
      var python = window.pywebview && window.pywebview.api;
      if (!python || typeof python[name] !== "function") return undefined;
      return function () {
        var args = arguments;
        return new Promise(function (resolve) { resolve(python[name].apply(python, args)); })
          .catch(function (error) {
            console.log("[bridge] " + name + " failed: " + (error && error.message || error));
            return { ok: false, error: CALL_FAILED };
          });
      };
    }
  });

  // A failed call never gets here; this is for a bug in the page itself.
  window.addEventListener("unhandledrejection", function (event) {
    console.log("[bridge] unhandled rejection: " + (event.reason && event.reason.message || event.reason));
    if (typeof holdStatus === "function") {
      holdStatus(CALL_FAILED, "error");
    }
  });

  /* ---------------------------------------------------------- background -- */

  var DEFAULT_BACKGROUND_URL = "assets/background.jpg";
  var ACCEPTED_TYPES = ["image/png", "image/jpeg"];

  var root = document.documentElement;
  var backdrop = document.querySelector(".backdrop");
  var scrimRequest = 0;
  var backgroundRequest = 0;
  var dropHint = document.getElementById("dropzone-hint");
  var settingsToggle = document.getElementById("settings-toggle");
  var settingsPanel = document.getElementById("settings-panel");
  var fileInput = document.getElementById("background-file-input");

  function hasBridge() {
    return !!(window.pywebview && window.pywebview.api);
  }

  // pywebview injects window.pywebview asynchronously, strictly after this
  // script's own top-level code has already run -- it does not exist yet at
  // parse time even in the real app, and only appears once pywebview fires
  // 'pywebviewready'. Code that wants the bridge "on load" has to wait for
  // that event rather than checking hasBridge() immediately, or it always
  // takes the no-bridge path. The timeout is only there to resolve a plain
  // browser preview, where the event never fires at all; 700ms is well past
  // how long the real app takes to fire it, so a real app is never mistaken
  // for a preview.
  var BRIDGE_FALLBACK_MS = 700;

  function onBridgeReady(callback) {
    var settled = false;
    function fire() {
      if (settled) return;
      settled = true;
      callback(hasBridge());
    }
    if (hasBridge()) {
      fire();
      return;
    }
    window.addEventListener("pywebviewready", fire, { once: true });
    setTimeout(fire, BRIDGE_FALLBACK_MS);
  }

  function setBackgroundImage(url) {
    // Only the image is replaced; --bg, cover/center/no-repeat stay set by
    // the .backdrop rule in styles.css.
    backdrop.style.backgroundImage = 'url("' + url + '")';
  }

  // Sample the visible crop under each set of floating controls.
  var REGIONS = {
    logo: [0, 0, 0.34, 0.22],
    account: [0.78, 0, 1, 0.16],
    rail: [0.86, 0.17, 1, 0.83],
    bottom: [0.15, 0.72, 0.85, 1]
  };

  // Below this, an image is already as dark as the bundled night shot and
  // gets no extra help. Above it, darkening ramps up to maxAlpha.
  var DARK_FLOOR = 95;
  var BRIGHT_CEILING = 195;

  function regionBrightness(ctx, w, h, region) {
    var x0 = Math.max(0, Math.floor(w * region[0]));
    var y0 = Math.max(0, Math.floor(h * region[1]));
    var x1 = Math.min(w, Math.ceil(w * region[2]));
    var y1 = Math.min(h, Math.ceil(h * region[3]));
    var data = ctx.getImageData(x0, y0, Math.max(1, x1 - x0), Math.max(1, y1 - y0)).data;
    var total = 0;
    var count = 0;
    for (var i = 0; i < data.length; i += 4) {
      total += 0.2126 * data[i] + 0.7152 * data[i + 1] + 0.0722 * data[i + 2];
      count += 1;
    }
    return count ? total / count : 0;
  }

  function brightnessToAlpha(brightness, maxAlpha) {
    var t = (brightness - DARK_FLOOR) / (BRIGHT_CEILING - DARK_FLOOR);
    t = Math.max(0, Math.min(1, t));
    return t * maxAlpha;
  }

  // Reads the image back off the GPU to measure it, so this runs after
  // whatever URL is already on screen, not before.
  var sampleImage;
  var sampleTimer;
  function applyAdaptiveScrim(imageUrl) {
    var request = ++scrimRequest;
    var image = new Image();
    sampleImage = function () {
      if (request !== scrimRequest) return;
      if (!image.naturalWidth || !image.naturalHeight) return;
      var w = 240;
      var h = Math.max(1, Math.round(w * window.innerHeight / Math.max(1, window.innerWidth)));
      var canvas = document.createElement("canvas");
      canvas.width = w;
      canvas.height = h;
      var ctx = canvas.getContext("2d", { willReadFrequently: true });
      var scale = Math.max(w / image.naturalWidth, h / image.naturalHeight);
      var width = image.naturalWidth * scale;
      var height = image.naturalHeight * scale;
      ctx.drawImage(image, (w - width) / 2, (h - height) / 2, width, height);

      var logo = regionBrightness(ctx, w, h, REGIONS.logo);
      var account = regionBrightness(ctx, w, h, REGIONS.account);
      var rail = regionBrightness(ctx, w, h, REGIONS.rail);
      var bottom = regionBrightness(ctx, w, h, REGIONS.bottom);

      root.style.setProperty("--scrim-logo", brightnessToAlpha(logo, 0.62).toFixed(2));
      root.style.setProperty("--scrim-account", brightnessToAlpha(account, 0.55).toFixed(2));
      root.style.setProperty("--scrim-rail", brightnessToAlpha(rail, 0.7).toFixed(2));
      root.style.setProperty("--scrim-bottom", brightnessToAlpha(bottom, 0.55).toFixed(2));
    };
    image.onload = sampleImage;
    image.onerror = function () {
      console.log("[background] could not sample brightness for scrim tuning");
    };
    image.src = imageUrl;
  }

  window.addEventListener("resize", function () {
    clearTimeout(sampleTimer);
    if (sampleImage) sampleTimer = setTimeout(sampleImage, 150);
  });

  function applyBackground(url) {
    setBackgroundImage(url);
    applyAdaptiveScrim(url);
  }

  function resetToDefault() {
    setTheme("original");
    setDimming(0);
    applyBackground(DEFAULT_BACKGROUND_URL);
  }

  function handleImportResult(result) {
    if (result && result.ok && result.dataUrl) {
      if (root.dataset.theme === "black") setTheme("original");
      applyBackground(result.dataUrl);
    } else if (result && !result.cancelled) {
      holdStatus(result.error || t("Could not load this image. Choose a PNG or JPEG."), "error");
    }
  }

  function handleChosenFile(file) {
    if (ACCEPTED_TYPES.indexOf(file.type) === -1) {
      holdStatus(t("Choose a PNG or JPEG for your background."), "error");
      return;
    }
    var request = ++backgroundRequest;
    var reader = new FileReader();
    reader.onload = function () {
      if (request !== backgroundRequest) return;
      var dataUrl = reader.result;
      if (hasBridge()) {
        // Persisted to the app's own data directory and re-compressed there;
        // this data URL is only the instant on-screen preview.
        bridge.import_background_data(dataUrl).then(function (result) {
          if (request === backgroundRequest) handleImportResult(result);
        }).catch(backgroundError);
      } else {
        // No native bridge (previewing in a plain browser): apply visually
        // only, so the adaptive scrim can still be exercised.
        applyBackground(dataUrl);
      }
    };
    reader.onerror = backgroundError;
    reader.readAsDataURL(file);
  }

  function backgroundError() {
    holdStatus(t("Could not load your background. Choose a readable PNG or JPEG and try again."), "error");
  }

  function chooseBackground() {
    if (hasBridge()) {
      var request = ++backgroundRequest;
      bridge.pick_background().then(function (result) {
        if (request !== backgroundRequest) return;
        handleImportResult(result);
        if (result && result.ok) closeSettingsPanel();
      }).catch(backgroundError);
    } else {
      fileInput.click();
    }
  }

  function resetBackground() {
    var request = ++backgroundRequest;
    closeSettingsPanel();
    if (hasBridge()) {
      bridge.reset_background().then(function (result) {
        if (request !== backgroundRequest) return;
        if (result && result.ok) resetToDefault();
        else holdStatus(t("Could not restore the default background. Check the launcher data folder."), "error");
      }).catch(backgroundError);
    } else {
      resetToDefault();
    }
  }

  function openSettingsPanel() {
    measureDockClearance();
    settingsPanel.hidden = false;
    settingsToggle.setAttribute("aria-expanded", "true");
  }

  function closeSettingsPanel() {
    settingsPanel.hidden = true;
    settingsToggle.setAttribute("aria-expanded", "false");
  }

  // -- the rest of Settings: memory, game folder, instance folder

  function readLocal(key, fallback) {
    try {
      var value = window.localStorage.getItem(key);
      return value === null ? fallback : value;
    } catch (e) {
      return fallback;
    }
  }

  function writeLocal(key, value) {
    try {
      window.localStorage.setItem(key, value);
    } catch (e) {
      // Private window, cleared site data, or a browser blocking storage --
      // the setting just will not survive a restart. Not fatal.
    }
  }

  var themeButtons = Array.from(document.querySelectorAll("[data-theme-option]"));
  var dim = document.getElementById("background-dim");
  var dimValue = document.getElementById("dim-value");
  var reduce = document.getElementById("motion-toggle");
  var systemMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

  function setTheme(theme) {
    if (!themeButtons.some(function (item) { return item.dataset.themeOption === theme; })) theme = "original";
    root.dataset.theme = theme;
    themeButtons.forEach(function (item) {
      item.setAttribute("aria-pressed", String(item.dataset.themeOption === theme));
    });
    dim.disabled = theme === "black";
    writeLocal("maestro.theme", theme);
  }

  function setDimming(value) {
    dim.value = String(Math.max(0, Math.min(70, Number(value) || 0)));
    root.style.setProperty("--image-dim", Number(dim.value) / 100);
    dimValue.textContent = dim.value + "%";
    dim.style.setProperty("--filled", 100 * Number(dim.value) / Number(dim.max) + "%");
    dim.setAttribute("aria-valuetext", dimValue.textContent);
    writeLocal("maestro.dim", dim.value);
  }

  function applyMotion() {
    var reduced = systemMotion.matches || readLocal("maestro.reduceMotion", "false") === "true";
    root.dataset.motion = reduced ? "reduced" : "full";
    reduce.setAttribute("aria-checked", String(reduced));
    reduce.disabled = systemMotion.matches;
    reduce.title = systemMotion.matches ? t("Reduced motion is enabled in Windows.") : "";
  }

  themeButtons.forEach(function (button) {
    button.addEventListener("click", function () { setTheme(button.dataset.themeOption); });
  });
  dim.addEventListener("input", function () { setDimming(dim.value); });
  reduce.addEventListener("click", function () {
    writeLocal("maestro.reduceMotion", String(reduce.getAttribute("aria-checked") !== "true"));
    applyMotion();
  });
  systemMotion.addEventListener("change", applyMotion);
  setTheme(readLocal("maestro.theme", "original"));
  setDimming(readLocal("maestro.dim", "0"));
  applyMotion();

  // -- memory --
  //
  // Without a usable choice the game gets DEFAULT_MEMORY_MB, as in core/launch.py.
  // The slider once went down to 512 MB and remembered it, which is too little to
  // play with, so a saved amount only counts while the slider still offers it.

  var DEFAULT_MEMORY_MB = 2048;
  var ramSlider = document.getElementById("ram-slider");
  var ramValue = document.getElementById("ram-value");

  /** What the player chose, or 0. */
  function savedMemoryMb() {
    var saved = Number(readLocal("maestro.memoryMb", ""));
    return Number.isInteger(saved) && saved >= Number(ramSlider.min) && saved <= Number(ramSlider.max) ? saved : 0;
  }

  function formatGb(memoryMb) {
    return t("{number} GB", {number: (memoryMb / 1024).toFixed(1)});
  }

  function updateRamSliderFill() {
    var min = Number(ramSlider.min);
    var max = Number(ramSlider.max);
    var value = Number(ramSlider.value);
    var pct = max > min ? ((value - min) / (max - min)) * 100 : 0;
    ramSlider.style.setProperty("--filled", pct + "%");
    ramSlider.setAttribute("aria-valuetext", formatGb(value));
  }

  function setRamValue(memoryMb) {
    ramSlider.value = String(memoryMb);
    ramValue.textContent = formatGb(memoryMb);
    updateRamSliderFill();
  }

  ramSlider.addEventListener("click", function (event) {
    event.stopPropagation();
  });
  ramSlider.addEventListener("input", function () {
    ramValue.textContent = formatGb(Number(ramSlider.value));
    updateRamSliderFill();
    writeLocal("maestro.memoryMb", ramSlider.value);
  });

  onBridgeReady(function (available) {
    setRamValue(savedMemoryMb() || DEFAULT_MEMORY_MB);
    if (!available) return;
    bridge.get_launch_settings_bounds().then(function (result) {
      if (!result || !result.ok) return;
      ramSlider.min = String(result.minMemoryMb);
      setRamValue(savedMemoryMb() || result.defaultMemoryMb);
    });
  });

  // -- game folder --
  //
  // The choice is remembered here, in localStorage, and pushed into app.py's
  // Api with set_game_folder() -- at startup and after every Browse. Every
  // job (versions, installs, content, sign-in, Play) runs in whatever folder
  // the Api holds, so nothing that touches the folder may start before the
  // remembered one has been pushed: gameFolderReady resolves once it has,
  // whether or not the saved folder was still usable.

  var gameFolderPath = document.getElementById("game-folder-path");
  var browseFolderButton = document.getElementById("browse-folder");

  var resolveGameFolder;
  var gameFolderReady = new Promise(function (resolve) {
    resolveGameFolder = resolve;
  });

  // The folder app.py's Api is working in, as far as this page knows. Every
  // version list says which folder it is for, and one for any other folder
  // is stale -- see versions.onLoaded. null until known.
  var currentGameFolder = null;

  function setGameFolderDisplay(path, isFolder) {
    gameFolderPath.textContent = path;
    gameFolderPath.title = path;
    if (isFolder !== false) currentGameFolder = path;
  }

  function showCurrentGameFolder() {
    return bridge.get_game_folder().then(function (result) {
      if (result && result.ok) setGameFolderDisplay(result.path);
    });
  }

  onBridgeReady(function (available) {
    if (!available) {
      setGameFolderDisplay(t("Not available in this preview"), false);
      resolveGameFolder();
      return;
    }
    var saved = readLocal("maestro.gameFolder", "");
    if (!saved) {
      showCurrentGameFolder().then(resolveGameFolder, resolveGameFolder);
      return;
    }
    bridge.set_game_folder(saved).then(function (result) {
      if (result && result.ok) {
        setGameFolderDisplay(result.path);
        resolveGameFolder();
        return;
      }
      // Kept in storage on purpose: an unplugged drive is the usual reason,
      // and plugging it back in should bring the choice back next start.
      holdStatus(
        t("Could not use the saved game folder {folder}: {reason} Using the default for now.", {folder: saved, reason: (result && result.error) || t("unknown error")}),
        "error"
      );
      showCurrentGameFolder().then(resolveGameFolder, resolveGameFolder);
    }, function () {
      showCurrentGameFolder().then(resolveGameFolder, resolveGameFolder);
    });
  });

  browseFolderButton.addEventListener("click", function (event) {
    event.stopPropagation();
    if (!hasBridge()) {
      console.log("[not wired] the folder picker needs the app window, not a plain browser preview.");
      return;
    }
    bridge.pick_game_folder().then(function (result) {
      if (!result || !result.ok || !result.path) return;
      bridge.set_game_folder(result.path).then(function (applied) {
        if (!applied || !applied.ok) {
          holdStatus((applied && applied.error) || t("Could not use that folder."), "error");
          return;
        }
        var changed = typeof applied.changed === "boolean"
          ? applied.changed
          : applied.path !== currentGameFolder;
        setGameFolderDisplay(applied.path);
        writeLocal("maestro.gameFolder", applied.path);
        closeSettingsPanel();
        if (!changed) return;
        // Which versions are installed is a property of the folder, so the
        // list is stale the moment the folder changes.
        reloadVersions();
        // So is the login: it is saved inside the folder. app.py already
        // signed the old one out and said so; bring back whatever login the
        // new folder has, the same way startup does.
        bridge.restore_account();
      });
    });
  });

  // -- open instance folder --
  //
  // currentSelection is declared further down, in the version + profile
  // section -- still reachable here because this whole file is one closure
  // and this only runs later, in response to a click, by which point the
  // rest of the script has already run once.

  function openInstanceFolder() {
    closeSettingsPanel();
    if (!hasBridge()) {
      console.log("[not wired] opening the instance folder needs the app window.");
      return;
    }
    if (!currentSelection) {
      console.log("[settings] pick a version first.");
      return;
    }
    bridge.open_instance_folder(currentSelection.version, currentSelection.variant).then(function (result) {
      if (!result || !result.ok) {
        holdStatus((result && result.error) || t("Could not open the instance folder. Try again."), "error");
      }
    });
  }

  settingsToggle.addEventListener("click", function (event) {
    event.stopPropagation();
    closeAccountPanel();
    shell.closeSkinsPanel();
    closeVersionMenu();
    shell.closeContentPanel();
    shell.closeAboutPanel();
    if (settingsPanel.hidden) {
      openSettingsPanel();
    } else {
      closeSettingsPanel();
    }
  });

  settingsPanel.addEventListener("click", function (event) {
    var section = event.target.dataset.section;
    if (section) {
      settingsPanel.querySelectorAll("[data-section]").forEach(function (item) {
        item.setAttribute("aria-pressed", String(item.dataset.section === section));
      });
      settingsPanel.querySelectorAll("[data-page]").forEach(function (item) {
        item.hidden = item.dataset.page !== section;
      });
      settingsPanel.querySelector(".settings-panel__scroll").scrollTop = 0;
      return;
    }
    var action = event.target.getAttribute("data-action");
    if (action === "choose-background") {
      chooseBackground();
    } else if (action === "reset-background") {
      resetBackground();
    } else if (action === "open-instance-folder") {
      openInstanceFolder();
    } else if (action === "repair") {
      closeSettingsPanel();
      shell.repairSelected();
    } else if (action === "copy-logs") {
      closeSettingsPanel();
      shell.copyLogsForSelection();
    }
  });

  document.addEventListener("click", function (event) {
    if (!settingsPanel.hidden && !settingsPanel.contains(event.target) && event.target !== settingsToggle) {
      closeSettingsPanel();
    }
    if (!versionMenu.hidden && !versionMenu.contains(event.target) && event.target !== versionToggle) {
      closeVersionMenu();
    }
    if (!shell.contentPanel.hidden && !shell.contentPanel.contains(event.target) && event.target !== shell.contentToggle) {
      shell.closeContentPanel();
    }
    if (!shell.aboutPanel.hidden && !shell.aboutPanel.contains(event.target) && event.target !== shell.aboutToggle) {
      shell.closeAboutPanel();
    }
    if (!accountPanel.hidden && !accountPanel.contains(event.target) && !accountToggle.contains(event.target)) {
      closeAccountPanel();
    }
  });

  fileInput.addEventListener("change", function () {
    if (fileInput.files && fileInput.files[0]) {
      handleChosenFile(fileInput.files[0]);
    }
    fileInput.value = "";
    closeSettingsPanel();
  });

  /* --------------------------------------------------- version + profile -- */

  // The optimization pack's entry point. No second button beside Play --
  // it is a variant of the version already being chosen here, so choosing
  // it is choosing "1.21.1, but optimized" rather than a competing action.
  //
  // Data comes from core/installer.py through app.py's Api: list_versions()
  // kicks off a fetch on a background thread (a Mojang round trip plus a
  // local disk read) and never blocks this page. Results arrive here, not
  // through that call's return value, pushed by evaluate_js into
  // window.__maestro.versions.

  var versionToggle = document.getElementById("version-toggle");
  var versionMenu = document.getElementById("version-menu");
  var versionLabel = document.getElementById("version-label");
  var variantSwitch = document.getElementById("variant-switch");
  var privateProfile = document.getElementById("private-profile");
  privateProfile.addEventListener("click", function () {
    document.getElementById("instances-toggle").click();
  });
  var variantSwitchOptions = variantSwitch.querySelectorAll(".variant-switch__option");
  var versionSearch = document.getElementById("version-search");
  var versionList = document.getElementById("version-list");
  var versionEmpty = document.getElementById("version-empty");
  var versionGroupTemplate = document.getElementById("version-group-template");

  var VARIANT_LABEL = { fabric: "Fabric", optimized: "Fabric · Optimized", vanilla: "Vanilla" };
  var VARIANT_SHORT = { fabric: "Fabric", optimized: "Optimized", vanilla: "Vanilla" };
  var VARIANTS = ["fabric", "optimized", "vanilla"];
  var LOADER_NAMES = {fabric: "Fabric", quilt: "Quilt", forge: "Forge", neoforge: "NeoForge"};

  var versionsData = null;     // [{version, fabricInstalled, optimizedInstalled, vanillaInstalled}], null until loaded
  var packsData = [];          // Private folders (imported packs and named instances).
  var PACKS_GROUP = "__packs"; // groupElements key for the modpacks group
  var currentSelection = null; // {version, variant}
  var releasesShown = 0;
  var matches = [];
  var cataloguePending = false;
  var refreshQueued = false;
  var groupElements = Object.create(null);      // version -> its rendered .version-menu__group
  var jobBusy = false;         // a job holds app.py's busy flag -- see setBusy

  function requestVersions() {
    if (cataloguePending) return;
    cataloguePending = true;
    var folder = currentGameFolder;
    function failed(message) {
      if (folder === currentGameFolder) window.__maestro.versions.onError(message || t("Try opening the list again."));
    }
    bridge.list_versions().then(function (reply) {
      if (!reply || !reply.ok) failed(reply && reply.error);
    }).catch(function () { failed(); });
  }

  // A desktop shortcut: select its instance and play it, once the saved login is back.
  function takeLaunchRequest() {
    bridge.take_launch_request().then(function (result) {
      if (!result || !result.ok) return holdStatus((result && result.error) || t("Could not open the shortcut."), "error");
      if (!result.entry) return;
      window.Maestro.selectInstance(result.entry, true);
      var tries = 0;
      (function attempt() {
        startPlay(result.entry.version, result.entry.variant, null, false).then(function (reply) {
          tries += 1;
          if (reply && !reply.ok && reply.wait && tries < 60) window.setTimeout(attempt, 500);
        });
      })();
    });
  }

  function finishVersionRequest() {
    cataloguePending = false;
    if (refreshQueued) {
      refreshQueued = false;
      requestVersions();
    }
  }

  function openVersionMenu() {
    versionMenu.hidden = false;
    versionToggle.setAttribute("aria-expanded", "true");
    if (versionsData !== null && !jobBusy) {
      versionSearch.value = "";
      applyFilter();
    }
    versionSearch.focus({preventScroll: true});
    if (versionsData === null && hasBridge()) {
      gameFolderReady.then(function () {
        if (versionsData === null) requestVersions();
      });
    }
  }

  // After the game folder changes: forget the old folder's list and
  // selection, and fetch the new one. The default selection is re-picked
  // from whatever the new folder has installed.
  function reloadVersions() {
    versionsData = null;
    packsData = [];
    currentSelection = null;
    versionList.replaceChildren();
    groupElements = Object.create(null);
    matches = [];
    versionList.appendChild(versionEmpty);
    versionEmpty.hidden = false;
    versionEmpty.textContent = t("Loading versions…");
    versionLabel.textContent = t("Loading versions…");
    statusInstalled.textContent = "—";
    updateVariantSwitch();
    cataloguePending = false;
    refreshQueued = false;
    requestVersions();
  }

  function closeVersionMenu() {
    if (versionMenu.contains(document.activeElement)) versionToggle.focus({preventScroll: true});
    versionMenu.hidden = true;
    versionToggle.setAttribute("aria-expanded", "false");
  }

  // The switch beside the version button: which variant is chosen, and
  // whether each one is on disk yet (the tooltip says Play installs it).
  // Off while there is no version to apply it to, or a job is running.
  function instanceIcon(source) {
    var image = document.createElement("img");
    image.className = "instance-icon";
    image.alt = "";
    image.draggable = false;
    image.src = source;
    return image;
  }

  function updateVariantSwitch() {
    var entry = null;
    var isolated = currentSelection && findPack(currentSelection.variant);
    variantSwitch.hidden = !!isolated;
    privateProfile.hidden = !isolated;
    if (isolated) {
      privateProfile.replaceChildren();
      if (isolated.icon) privateProfile.appendChild(instanceIcon(isolated.icon));
      privateProfile.appendChild(document.createTextNode(t("{loader} · {version} · Manage", {loader: isolated.loader, version: isolated.version})));
    }
    if (currentSelection && versionsData) {
      for (var i = 0; i < versionsData.length; i += 1) {
        if (versionsData[i].version === currentSelection.version) { entry = versionsData[i]; break; }
      }
    }
    Array.prototype.forEach.call(variantSwitchOptions, function (option) {
      var variant = option.getAttribute("data-variant");
      var checked = !!currentSelection && currentSelection.variant === variant;
      option.setAttribute("aria-checked", checked ? "true" : "false");
      option.tabIndex = checked ? 0 : -1;
      option.disabled = !currentSelection || jobBusy;
      var installed = entry && entry[variant + "Installed"];
      option.title = !currentSelection ? "" : installed ? VARIANT_LABEL[variant]
        : t("{variant} -- installs when you press Play", {variant: VARIANT_LABEL[variant]});
    });
  }

  function isPackVariant(variant) {
    return typeof variant === "string" && /^(pack|instance):/.test(variant);
  }

  function findPack(variant) {
    for (var i = 0; i < packsData.length; i += 1) {
      if (packsData[i].variant === variant) return packsData[i];
    }
    return null;
  }

  function updateClosedLabel() {
    updateVariantSwitch();
    if (!currentSelection) return;
    if (isPackVariant(currentSelection.variant)) {
      var pack = findPack(currentSelection.variant);
      var name = pack ? pack.name : t("Modpack");
      versionLabel.textContent = name;
      versionToggle.setAttribute("aria-label", t("Choose version. Currently {label}", {label: pack ? pack.label : name}));
      statusInstalled.textContent = pack ? pack.label : name;
      shell.updateContentNote();
      return;
    }
    var label = currentSelection.version + " " + VARIANT_LABEL[currentSelection.variant];
    versionLabel.textContent = currentSelection.version;
    versionToggle.setAttribute("aria-label", t("Choose version. Currently {label}", {label: label}));
    statusInstalled.textContent = currentSelection.version + " · " + VARIANT_SHORT[currentSelection.variant];
    shell.updateContentNote();
  }

  // The default once data loads: the first version in the list (installed
  // ones sort first) and, within it, Fabric · Optimized -- the launcher's
  // headline. Plain Fabric only wins when it is on disk and Optimized is
  // not, so the default never starts a download the user didn't pick.
  // Vanilla is never the default, even when it is the only one on disk.
  function defaultSelection(versions) {
    if (!versions.length) return null;
    var first = versions.filter(function (row) { return !row.snapshot; })[0] || versions[0];
    var variant = first.fabricInstalled && !first.optimizedInstalled ? "fabric" : "optimized";
    return { version: first.version, variant: variant };
  }

  function setOptionState(optionEl, installed) {
    if (optionEl.getAttribute("data-state") !== "installing") {
      optionEl.setAttribute("data-state", installed ? "installed" : "not-installed");
      var release = optionEl.closest("[data-version]").dataset.version;
      optionEl.setAttribute("aria-label", t(installed ? "Select {variant} {version}" : "Install {variant} {version}",
        {variant: VARIANT_LABEL[optionEl.dataset.variant], version: release}));
    }
  }

  function buildGroup(entry) {
    var fragment = versionGroupTemplate.content.cloneNode(true);
    var group = fragment.querySelector(".version-menu__group");
    group.setAttribute("data-version", entry.version);
    var label = group.querySelector(".version-menu__group-label");
    label.textContent = entry.version;
    if (entry.snapshot) {
      var badge = document.createElement("span");
      badge.className = "version-menu__snapshot";
      badge.textContent = t("Snapshot");
      badge.title = t("A test version. It can break worlds: back up first.");
      label.appendChild(badge);
    }

    VARIANTS.forEach(function (variant) {
      var option = group.querySelector('[data-variant="' + variant + '"]');
      setOptionState(option, entry[variant + "Installed"]);
      // A list that arrives mid-job is as locked as the one it replaces.
      option.disabled = jobBusy;
    });

    return group;
  }

  // Imported modpacks, as one group above the releases. Each is played as a
  // whole -- its own Minecraft version, loader and mods -- so it is a single
  // row rather than a Fabric / Optimized / Vanilla trio.
  function buildPacksGroup(items) {
    var group = document.createElement("div");
    group.className = "version-menu__group";
    group.setAttribute("data-version", PACKS_GROUP);
    var heading = document.createElement("div");
    heading.className = "version-menu__group-label";
    heading.textContent = t("Instances & modpacks");
    group.appendChild(heading);
    var check = versionGroupTemplate.content.querySelector(".version-menu__check");
    items.forEach(function (pack) {
      var option = document.createElement("button");
      option.className = "version-menu__option";
      option.type = "button";
      option.setAttribute("role", "option");
      option.setAttribute("data-variant", pack.variant);
      option.setAttribute("data-pack-version", pack.version);
      option.setAttribute("data-state", "installed");
      option.setAttribute("aria-selected", "false");
      option.disabled = jobBusy;
      var main = document.createElement("span");
      main.className = "version-menu__option-main";
      main.appendChild(check.cloneNode(true));
      if (pack.icon) main.appendChild(instanceIcon(pack.icon));
      var text = document.createElement("span");
      text.className = "version-menu__option-text";
      var label = document.createElement("span");
      label.className = "version-menu__option-label";
      label.textContent = pack.label + " · " + (LOADER_NAMES[pack.loader] || "Vanilla");
      option.title = label.textContent;
      text.appendChild(label);
      main.appendChild(text);
      option.appendChild(main);
      group.appendChild(option);
    });
    return group;
  }

  function renderVersions() {
    // Keep the full catalogue in memory. Build rows only while the picker is open.
    versionList.replaceChildren(versionEmpty);
    groupElements = Object.create(null);
    matches = [];
    if (!versionsData.length && !packsData.length) {
      currentSelection = null;
      versionLabel.textContent = t("No versions");
      statusInstalled.textContent = "—";
      updateVariantSwitch();
      return;
    }

    // A selection for a version this list does not have is left over from
    // another folder's list; the default for this one replaces it.
    var stillListed = !!currentSelection && (isPackVariant(currentSelection.variant)
      ? !!findPack(currentSelection.variant)
      : versionsData.some(function (entry) {
        return entry.version === currentSelection.version;
      }));
    if (!stillListed) {
      var saved = findPack(readLocal("maestro.instance." + currentGameFolder, ""));
      currentSelection = saved ? {version: saved.version, variant: saved.variant} :
        defaultSelection(versionsData || []) ||
          (packsData.length ? { version: packsData[0].version, variant: packsData[0].variant } : null);
      offerSkippedMods();
    }
    updateClosedLabel();
  }

  // Tell app.py which version is selected so it can re-check, once per
  // version per session, whether mods skipped for lack of a build have one
  // now. It asks before installing. Vanilla loads no mods, so app.py offers
  // none for it.
  function offerSkippedMods() {
    if (!currentSelection || !hasBridge()) return;
    bridge.check_skipped(currentSelection.version, currentSelection.variant);
    window.__maestro.badmod.onSelected(currentSelection);
  }

  function markSelected() {
    Object.keys(groupElements).forEach(function (version) {
      var options = groupElements[version].querySelectorAll(".version-menu__option");
      Array.prototype.forEach.call(options, function (option) {
        var isSelected = !!currentSelection
          && (version === PACKS_GROUP || currentSelection.version === version)
          && currentSelection.variant === option.getAttribute("data-variant");
        option.setAttribute("aria-selected", isSelected ? "true" : "false");
      });
    });
  }

  function selectVariant(version, variant) {
    currentSelection = { version: version, variant: variant };
    writeLocal("maestro.instance." + currentGameFolder, isPackVariant(variant) ? variant : "");
    updateClosedLabel();
    markSelected();
    offerSkippedMods();
    window.dispatchEvent(new Event("maestro-selection"));
  }

  function appendReleases() {
    var end = Math.min(matches.length, releasesShown + 12);
    if (releasesShown >= end) return;
    var fragment = document.createDocumentFragment();
    for (; releasesShown < end; releasesShown += 1) {
      var entry = matches[releasesShown];
      var group = buildGroup(entry);
      groupElements[entry.version] = group;
      if (currentSelection && !isPackVariant(currentSelection.variant) && entry.version === currentSelection.version) {
        var selected = findOption(entry.version, currentSelection.variant);
        if (selected) selected.setAttribute("aria-selected", "true");
      }
      fragment.appendChild(group);
    }
    versionList.appendChild(fragment);
  }

  function applyFilter() {
    if (versionMenu.hidden || versionsData === null) return;
    var query = versionSearch.value.trim().toLowerCase();
    matches = versionsData.filter(function (entry) {
      return entry.version.toLowerCase().includes(query);
    });
    var packs = packsData.filter(function (pack) {
      return (pack.label + " " + pack.version + " " + pack.loader).toLowerCase().includes(query);
    });
    releasesShown = 0;
    groupElements = Object.create(null);
    versionList.replaceChildren(versionEmpty);
    versionList.scrollTop = 0;
    versionEmpty.hidden = !!(matches.length || packs.length);
    versionEmpty.textContent = query ? t("No matches. Try another version or instance name.") : t("No versions found.");
    if (packs.length) {
      var group = buildPacksGroup(packs);
      groupElements[PACKS_GROUP] = group;
      versionList.appendChild(group);
      markSelected();
    }
    appendReleases();
  }

  versionList.addEventListener("scroll", function () {
    if (releasesShown < matches.length &&
        versionList.scrollTop + versionList.clientHeight >= versionList.scrollHeight - 360) appendReleases();
  }, {passive: true});

  versionMenu.addEventListener("keydown", function (event) {
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    event.preventDefault();
    var options = versionList.querySelectorAll(".version-menu__option:enabled");
    var index = Array.prototype.indexOf.call(options, document.activeElement);
    if (index === options.length - 1 && event.key === "ArrowDown") {
      appendReleases();
      options = versionList.querySelectorAll(".version-menu__option:enabled");
    }
    var next = event.key === "ArrowDown" ? index + 1 : index - 1;
    if (next < 0) versionSearch.focus();
    else if (options[next]) options[next].focus();
  });

  function findOption(version, variant) {
    var group = groupElements[version];
    if (!group) return null;
    return group.querySelector('[data-variant="' + variant + '"]');
  }

  function beginInstall(version, variant) {
    var option = findOption(version, variant);
    if (!option || option.getAttribute("data-state") !== "not-installed") return;
    if (!hasBridge()) {
      console.log("[not wired] no pywebview bridge in this preview -- open the app window to install for real.");
      return;
    }
    option.setAttribute("data-state", "installing");
    var progressWrap = option.querySelector(".version-menu__progress");
    var progressFill = option.querySelector(".version-menu__progress-fill");
    progressWrap.hidden = false;
    progressFill.style.transform = "scaleX(0)";
    bridge.install_variant(version, variant).then(function (result) {
      // Refused (something else is running): no worker will ever report
      // back, so the row must not stay "installing" forever.
      if (result && !result.ok) {
        window.__maestro.versions.onInstallError({ version: version, variant: variant, error: result.error });
        if (result.error) holdStatus(result.error, "error");
      }
    });
  }

  document.getElementById("version-other").addEventListener("click", function () {
    closeVersionMenu();
    window.__maestro.instances.create();
  });

  versionToggle.addEventListener("click", function (event) {
    event.stopPropagation();
    closeAccountPanel();
    shell.closeSkinsPanel();
    closeSettingsPanel();
    shell.closeContentPanel();
    shell.closeAboutPanel();
    if (versionMenu.hidden) {
      openVersionMenu();
    } else {
      closeVersionMenu();
    }
  });

  variantSwitch.addEventListener("click", function (event) {
    var option = event.target.closest(".variant-switch__option");
    if (!option || option.disabled || !currentSelection) return;
    var variant = option.getAttribute("data-variant");
    if (variant === currentSelection.variant) return;
    selectVariant(currentSelection.version, variant);
  });

  // Arrow keys move along the group, as a radiogroup should.
  variantSwitch.addEventListener("keydown", function (event) {
    if (!currentSelection || jobBusy) return;
    var step = event.key === "ArrowRight" || event.key === "ArrowDown" ? 1
      : event.key === "ArrowLeft" || event.key === "ArrowUp" ? -1 : 0;
    if (!step) return;
    event.preventDefault();
    var order = Array.prototype.map.call(variantSwitchOptions, function (o) { return o.getAttribute("data-variant"); });
    var next = (order.indexOf(currentSelection.variant) + step + order.length) % order.length;
    selectVariant(currentSelection.version, order[next]);
    variantSwitchOptions[next].focus();
  });

  versionSearch.addEventListener("click", function (event) {
    event.stopPropagation();
  });
  versionSearch.addEventListener("input", applyFilter);

  versionMenu.addEventListener("click", function (event) {
    var option = event.target.closest(".version-menu__option");
    if (!option) return;
    var group = option.closest(".version-menu__group");
    var version = group.getAttribute("data-version");
    var variant = option.getAttribute("data-variant");
    var state = option.getAttribute("data-state");

    if (state === "installing") return;
    if (isPackVariant(variant)) {
      selectVariant(option.getAttribute("data-pack-version"), variant);
      closeVersionMenu();
      return;
    }
    if (state === "not-installed") {
      beginInstall(version, variant);
      return;
    }

    selectVariant(version, variant);
    closeVersionMenu();
  });

  // Handlers app.py's evaluate_js calls into. Kept as a plain object on
  // window, not addEventListener, because this is Python pushing into the
  // page rather than the page's own DOM events.
  window.__maestro = window.__maestro || {};
  // Settings > Show snapshots.
  window.addEventListener("maestro-option", function (event) {
    if (event.detail.name === "snapshots") window.Maestro.refreshVersions();
  });

  window.__maestro.versions = {
    onStatus: function (text) {
      if (versionsData === null) {
        versionEmpty.textContent = text;
      }
    },
    onLoaded: function (payload) {
      // app.py already drops a list whose folder changed mid-fetch; this is
      // the page's own half of that, in case one is ever in flight anyway.
      if (payload.directory && currentGameFolder && payload.directory !== currentGameFolder) {
        console.log("[versions] ignored a list for " + payload.directory + ", now in " + currentGameFolder);
        return;
      }
      finishVersionRequest();
      versionsData = payload.versions || [];
      packsData = (payload.instances || []).concat(payload.packs || []);
      renderVersions();
      applyFilter();
      window.dispatchEvent(new Event("maestro-versions"));
      takeLaunchRequest();
      if (payload.warning) {
        console.log("[versions] " + payload.warning);
      }
      if (!versionsData.length && !packsData.length) {
        versionEmpty.textContent = t("No versions found.");
        versionEmpty.hidden = false;
      }
    },
    onError: function (message) {
      finishVersionRequest();
      versionEmpty.textContent = t("Could not load versions: {message}", {message: message});
      versionEmpty.hidden = false;
    },
    onInstallProgress: function (payload) {
      var option = findOption(payload.version, payload.variant);
      if (!option) return;
      var fill = option.querySelector(".version-menu__progress-fill");
      if (fill) fill.style.transform = "scaleX(" + (payload.percent / 100) + ")";
    },
    onInstallComplete: function (payload) {
      var option = findOption(payload.version, payload.variant);
      if (option) {
        option.removeAttribute("data-state");
        setOptionState(option, true);
      }
      var progressWrap = option && option.querySelector(".version-menu__progress");
      if (progressWrap) progressWrap.hidden = true;
      versionsData.forEach(function (entry) {
        if (entry.version !== payload.version) return;
        entry[payload.variant + "Installed"] = true;
        // Fabric is installed on top of the plain version, so that is on
        // disk now too.
        if (payload.variant !== "vanilla") entry.vanillaInstalled = true;
      });
      if (payload.variant !== "vanilla") {
        var vanillaOpt = findOption(payload.version, "vanilla");
        if (vanillaOpt) setOptionState(vanillaOpt, true);
      }
      // This is where Play would launch the freshly installed profile once
      // that wiring lands; for now the row is just selectable like any
      // other installed variant.
      selectVariant(payload.version, payload.variant);
      closeVersionMenu();
    },
    onInstallError: function (payload) {
      var option = findOption(payload.version, payload.variant);
      if (option) {
        option.setAttribute("data-state", "not-installed");
        var progressWrap = option.querySelector(".version-menu__progress");
        if (progressWrap) progressWrap.hidden = true;
      }
      console.log("[versions] install failed for " + payload.version + " (" + payload.variant + "): " + payload.error);
    }
  };

  // Kick off the initial fetch once the bridge exists, same as the
  // background restore below, rather than waiting for the first time
  // someone opens the menu -- the button's own closed label needs the
  // answer too.
  onBridgeReady(function (available) {
    if (available) {
      // Both read the game folder (the saved login lives inside it), so
      // both wait for the remembered one to be pushed.
      gameFolderReady.then(function () {
        requestVersions();
        // Bring back a saved login without opening a browser. app.py uses
        // auth.refresh() for this, not login_or_refresh(), so a dead token
        // leaves the panel signed out rather than launching a browser
        // nobody asked for.
        bridge.restore_account();
      });
      // A courtesy check, not a job: nothing here shows unless there is
      // genuinely a newer build, and it fails silently otherwise -- see
      // onAvailable below.
      bridge.check_for_update();
      // The installer reopens the launcher whether or not it succeeded;
      // this is where the reopened copy says which.
      bridge.take_update_outcome().then(function (result) {
        var outcome = result && result.outcome;
        if (!outcome) return;
        if (outcome.succeeded) {
          flashStatus(t("Updated to {version}.", {version: outcome.version}));
        } else {
          shell.showUpdateFailed(outcome.message, outcome.url);
        }
      });
    } else {
      versionEmpty.textContent = t("Version data requires the app window, not a plain browser preview.");
    }
  });

  // Drag-and-drop onto the home screen. dragover must be prevented on every
  // fire, not just the first, or the browser's default (navigate to the
  // file) wins.
  function carriesFiles(event) {
    var types = event.dataTransfer && event.dataTransfer.types;
    return !!types && Array.prototype.indexOf.call(types, "Files") !== -1; // The browser's word, in every language.
  }

  // A background-image drop only makes sense on the bare home screen. With
  // any floating panel open -- Content's own dropzone included, which stops
  // its drop from ever reaching here -- swapping the background out from
  // under it would be a non sequitur, so this yields to whichever panel is
  // actually open instead.
  function anyOverlayPanelOpen() {
    return !settingsPanel.hidden || !versionMenu.hidden || !shell.contentPanel.hidden || !shell.aboutPanel.hidden ||
      !shell.reportDialog.hidden || !shell.skinsPanel.hidden || !shell.preflightDialog.hidden || !shell.crashDialog.hidden ||
      !shell.supportDialog.hidden;
  }

  ["dragenter", "dragover"].forEach(function (type) {
    document.addEventListener(type, function (event) {
      if (!carriesFiles(event)) return;
      event.preventDefault(); // Also over an open panel: a file that misses it must not replace the page.
      if (anyOverlayPanelOpen()) return;
      dropHint.hidden = false;
    });
  });

  document.addEventListener("dragleave", function (event) {
    // Only clear on leaving the window itself, not a child element.
    if (event.clientX <= 0 || event.clientY <= 0 || event.relatedTarget === null) {
      dropHint.hidden = true;
    }
  });

  document.addEventListener("drop", function (event) {
    if (!carriesFiles(event)) return;
    event.preventDefault();
    if (anyOverlayPanelOpen()) return;
    dropHint.hidden = true;
    var files = event.dataTransfer.files;
    if (files && files[0]) {
      handleChosenFile(files[0]);
    }
  });

  /* ------------------------------------------------- job: status + bar -- */

  // One progress bar and one status line for everything, a single shared
  // footer: the version install, the optimization pack, a mod
  // download, an import and a launch all report through here.
  //
  // Three tones, and the difference matters. Work in flight replaces itself.
  // A finished job gets a sentence that then gets out of the way, because a
  // result left up turns the line into a log of the last thing that
  // happened. A failure stays until the next action, because a message that
  // erases itself is one nobody may have read.

  var RESULT_DWELL_MS = 6000;

  var jobBar = document.getElementById("job");
  var jobFill = document.getElementById("job-fill");
  var jobStatus = document.getElementById("job-status");
  var statusInstalled = document.getElementById("status-installed");
  var statusDot = document.getElementById("status-dot");
  var statusAccountText = document.getElementById("status-account-text");

  var statusClearTimer = null;

  // A held message outranks anything merely happening. Without this, the
  // version fetch finishing at startup would blank the line and take an
  // account error with it -- the message arrives from one job and is erased
  // by an unrelated one completing, which is exactly when someone needs to
  // read it. Held messages are replaced only by another held message, or
  // released when the next job actually starts.
  var statusHeld = false;

  function writeStatus(text, tone) {
    if (statusClearTimer !== null) {
      clearTimeout(statusClearTimer);
      statusClearTimer = null;
    }
    jobStatus.textContent = text || "";
    if (tone) {
      jobStatus.setAttribute("data-tone", tone);
    } else {
      jobStatus.removeAttribute("data-tone");
    }
  }

  // Work in flight, and anything else that is fine to lose.
  function setStatus(text, tone) {
    if (statusHeld) return;
    writeStatus(text, tone);
  }

  // Something the person has to see: an error, or a condition blocking play.
  // Stays put until the next job starts or another held message replaces it.
  function holdStatus(text, tone) {
    writeStatus(text, tone);
    statusHeld = true;
  }

  function releaseStatus() {
    statusHeld = false;
  }

  function flashStatus(text) {
    if (statusHeld) return;
    writeStatus(text);
    statusClearTimer = setTimeout(function () {
      statusClearTimer = null;
      jobStatus.textContent = "";
    }, RESULT_DWELL_MS);
  }

  function formatTransfer(bytes) {
    if (bytes < 1024) return t("{number} B", {number: bytes});
    if (bytes < 1048576) return t("{number} KiB", {number: (bytes / 1024).toFixed(1)});
    return t("{number} MiB", {number: (bytes / 1048576).toFixed(1)});
  }

  function progressText(payload) {
    var parts = [payload.status || t("Working")];
    if (payload.unit === "bytes") {
      parts.push(formatTransfer(payload.current || 0) +
        (payload.total > 0 ? " / " + formatTransfer(payload.total) : ""));
    }
    if (payload.total !== 0) parts.push(Math.max(0, Math.min(100, payload.percent || 0)) + "%");
    return parts.join(" · ");
  }

  function activity(kind, text) {
    if (text) window.dispatchEvent(new CustomEvent("maestro-activity", {detail: {kind: kind, text: text}}));
  }

  function showProgress(payload) {
    var percent = Math.max(0, Math.min(100, payload.percent || 0));
    var unknown = payload.total === 0;
    jobBar.hidden = false;
    jobBar.classList.toggle("is-indeterminate", unknown);
    if (unknown) jobBar.removeAttribute("aria-valuenow");
    else jobBar.setAttribute("aria-valuenow", String(percent));
    jobFill.style.transform = unknown ? "none" : "scaleX(" + percent / 100 + ")";
    var text = progressText(payload);
    setStatus(text);
    window.dispatchEvent(new CustomEvent("maestro-progress", {detail: {
      text: text, percent: unknown ? null : percent
    }}));
  }

  function clearProgress() {
    jobBar.hidden = true;
    jobBar.classList.remove("is-indeterminate");
    jobBar.removeAttribute("aria-valuenow");
    jobFill.style.transform = "scaleX(0)";
    window.dispatchEvent(new CustomEvent("maestro-progress", {detail: null}));
  }

  // Locked inputs while a job runs, so nothing changes under it. Play is the
  // deliberate exception while signed out -- see the click handler.
  //
  // The version menu is left open if it was: an install started from it
  // draws its progress inline in its own row, which nobody would ever see
  // if the menu closed the moment the job began. Its options are locked
  // instead, like every other input.
  function setBusy(busy) {
    jobBusy = busy;
    var locked = [
      playButton,
      versionToggle,
      versionSearch,
      accountToggle,
      shell.searchButton,
      shell.searchInput,
      shell.addFilesButton,
      shell.aboutUpdateLink,
      browseFolderButton,
      shell.repairButton,
      accountAddButton,
      shell.skinChooseButton,
      shell.skinUploadButton,
      shell.preflightRamButton,
      shell.preflightRepairButton,
      shell.preflightMissingButton,
      shell.preflightLaunchButton,
      shell.sortSelect,
      shell.categorySelect,
      shell.moreButton
    ];
    Array.prototype.forEach.call(
      shell.contentPanel.querySelectorAll(".content-panel__type, .content-panel__result-install"),
      function (element) {
        locked.push(element);
      }
    );
    Array.prototype.forEach.call(versionList.querySelectorAll(".version-menu__option"), function (element) {
      locked.push(element);
    });
    Array.prototype.forEach.call(accountList.querySelectorAll("button"), function (element) {
      locked.push(element);
    });
    locked.forEach(function (element) {
      if (element) element.disabled = busy;
    });
    updateVariantSwitch();
    shell.contentDropzone.classList.toggle("is-locked", busy);
    if (busy) {
      closeAccountPanel();
    } else {
      // The preflight's own rule (a blocker keeps Launch off) outlives the job.
      shell.updatePreflightLaunch();
    }
    window.dispatchEvent(new Event("maestro-busy"));
  }

  /* ----------------------------------------------------------- account -- */

  // Several saved Microsoft accounts, one active. app.py sends names, uuids,
  // flags and each account's cached skin image -- never a token. A face is
  // cropped from the skin (the 8x8 face plus its hat layer) onto a canvas;
  // no third-party head service is ever asked.

  var accountToggle = document.getElementById("account-toggle");
  var accountPanel = document.getElementById("account-panel");
  var accountLabel = document.getElementById("account-label");
  var accountList = document.getElementById("account-list");
  var accountRowTemplate = document.getElementById("account-row-template");
  var accountAddButton = document.getElementById("account-add");
  var accountSkinButton = document.getElementById("account-skin");
  var accountFace = document.getElementById("account-face");
  var accountGenericHead = accountToggle.querySelector(".skin svg");

  var accountUsername = null;
  var accountUuid = null;
  var savedAccounts = [];

  function closeAccountPanel() {
    accountPanel.hidden = true;
    accountToggle.setAttribute("aria-expanded", "false");
  }

  // Draws the face (and the hat layer over it) of a skin onto an 8x8 canvas.
  // Calls done(true) once drawn, done(false) if the image cannot be read.
  function drawFace(canvas, dataUrl, done) {
    var image = new Image();
    image.onload = function () {
      var ctx = canvas.getContext("2d");
      ctx.imageSmoothingEnabled = false;
      ctx.clearRect(0, 0, 8, 8);
      ctx.drawImage(image, 8, 8, 8, 8, 0, 0, 8, 8);
      ctx.drawImage(image, 40, 8, 8, 8, 0, 0, 8, 8);
      if (done) done(true);
    };
    image.onerror = function () {
      if (done) done(false);
    };
    image.src = dataUrl;
  }

  function activeSavedAccount() {
    for (var i = 0; i < savedAccounts.length; i += 1) {
      if (savedAccounts[i].active) return savedAccounts[i];
    }
    return null;
  }

  function showFace(skinUrl) {
    if (!skinUrl || !accountUsername) {
      accountFace.hidden = true;
      accountGenericHead.style.display = "";
      return;
    }
    drawFace(accountFace, skinUrl, function (drawn) {
      accountFace.hidden = !drawn;
      accountGenericHead.style.display = drawn ? "none" : "";
    });
  }

  function setAccount(username, uuid) {
    var previousUuid = accountUuid;
    accountUsername = username || null;
    accountUuid = accountUsername ? uuid || null : null;
    if (previousUuid !== accountUuid) shell.clearPending();
    window.dispatchEvent(new Event("maestro-account"));
    if (accountUsername) {
      accountToggle.setAttribute("data-signed-in", "true");
      accountToggle.setAttribute("aria-label", t("Account: {name}. Open the account list.", {name: accountUsername}));
      accountLabel.textContent = accountUsername;
      statusDot.setAttribute("data-state", "on");
      statusAccountText.textContent = accountUsername;
    } else {
      accountToggle.setAttribute("data-signed-in", "false");
      accountToggle.setAttribute("aria-label", savedAccounts.length
        ? t("Signed out. Open the account list.")
        : t("Sign in to your Microsoft account"));
      accountLabel.textContent = t("Sign in");
      statusDot.setAttribute("data-state", "off");
      statusAccountText.textContent = t("Signed out");
      shell.closeSkinsPanel();
    }
    var active = activeSavedAccount();
    showFace(active && accountUuid && active.uuid === accountUuid ? active.skin : null);
    accountSkinButton.hidden = !accountUsername;
    // Switched to another account with the Skin panel open: it was showing
    // (and could have uploaded a picked file to) the old one. Load the new
    // account's skin instead, dropping anything picked for the old one.
    if (accountUuid && previousUuid && accountUuid !== previousUuid && shell.skinsPanel && !shell.skinsPanel.hidden) {
      shell.openSkinsPanel();
    }
  }

  function renderAccounts() {
    accountList.replaceChildren();
    if (!savedAccounts.length) {
      var empty = document.createElement("div");
      empty.className = "account-panel__empty";
      empty.textContent = t("No accounts yet.");
      accountList.appendChild(empty);
    }
    savedAccounts.forEach(function (entry) {
      var fragment = accountRowTemplate.content.cloneNode(true);
      var row = fragment.querySelector(".account-row");
      var main = row.querySelector(".account-row__main");
      var remove = row.querySelector(".account-row__remove");
      var signedInHere = entry.active && accountUuid === entry.uuid;
      row.setAttribute("data-uuid", entry.uuid);
      row.setAttribute("data-active", entry.active ? "true" : "false");
      main.setAttribute("aria-checked", entry.active ? "true" : "false");
      row.querySelector(".account-row__name").textContent = entry.username;
      var state = row.querySelector(".account-row__state");
      if (entry.needsSignIn) {
        state.textContent = t("Sign in again");
        row.setAttribute("data-needs-sign-in", "true");
        main.title = t("This login expired. Click to sign in again.");
      } else if (entry.active && !signedInHere) {
        state.textContent = t("Not signed in");
      } else {
        state.textContent = entry.active ? t("Playing as") : "";
      }
      remove.setAttribute("aria-label", t("Remove {name}", {name: entry.username}));
      if (entry.skin) {
        drawFace(row.querySelector("canvas"), entry.skin, function (drawn) {
          if (drawn) row.querySelector(".account-row__head").setAttribute("data-has-face", "true");
        });
      }
      main.disabled = jobBusy;
      remove.disabled = jobBusy;
      accountList.appendChild(fragment);
    });
    // A list arriving after sign-in may carry the face the label lacked.
    var active = activeSavedAccount();
    showFace(active && accountUuid && active.uuid === accountUuid ? active.skin : null);
    if (!accountUsername) setAccount(null);
  }

  function startSignIn() {
    if (!hasBridge()) {
      holdStatus(t("Signing in needs the app window, not a plain browser preview."), "error");
      return;
    }
    closeAccountPanel();
    bridge.sign_in().then(function (result) {
      if (result && !result.ok && result.error) holdStatus(result.error, "error");
    });
  }

  accountToggle.addEventListener("click", function (event) {
    event.stopPropagation();
    closeSettingsPanel();
    closeVersionMenu();
    shell.closeContentPanel();
    shell.closeAboutPanel();
    shell.closeSkinsPanel();

    // Signed out with nothing saved, the button is the sign-in action.
    // Otherwise it opens the account list: switch, add, remove.
    if (!accountUsername && !savedAccounts.length) {
      startSignIn();
      return;
    }
    accountPanel.hidden = !accountPanel.hidden;
    accountToggle.setAttribute("aria-expanded", String(!accountPanel.hidden));
    if (!accountPanel.hidden && hasBridge()) {
      // Fresh from the store: a login that expired since the last push
      // shows "Sign in again" rather than a tick.
      bridge.get_accounts().then(function (result) {
        if (!result || !result.ok) return;
        savedAccounts = result.accounts || [];
        renderAccounts();
      });
    }
  });

  accountAddButton.addEventListener("click", function (event) {
    event.stopPropagation();
    startSignIn();
  });

  accountList.addEventListener("click", function (event) {
    event.stopPropagation();
    if (!hasBridge()) return;
    var row = event.target.closest(".account-row");
    if (!row) return;
    var uuid = row.getAttribute("data-uuid");
    if (event.target.closest(".account-row__remove")) {
      // app.py asks for confirmation in a dialog owned by the window.
      bridge.remove_account(uuid).then(function (result) {
        if (result && !result.ok && result.error) holdStatus(result.error, "error");
      });
      return;
    }
    if (row.getAttribute("data-needs-sign-in") === "true") {
      // Microsoft's account picker: choosing the same account renews it.
      startSignIn();
      return;
    }
    if (row.getAttribute("data-active") === "true" && accountUuid === uuid) {
      closeAccountPanel();
      return;
    }
    closeAccountPanel();
    bridge.switch_account(uuid).then(function (result) {
      if (result && !result.ok && result.error) holdStatus(result.error, "error");
    });
  });

  accountSkinButton.addEventListener("click", function (event) {
    event.stopPropagation();
    closeAccountPanel();
    shell.openSkinsPanel();
  });

  /* -------------------------------------------------------------- play -- */

  var playButton = document.getElementById("play-button");
  var playState = "idle"; // idle | launching | playing
  var trackedGamePid = null;
  var playWhenIdle = null;

  function setPlayState(state) {
    playState = state;
    playButton.dataset.state = state;
    playButton.textContent =
      state === "launching" ? t("LAUNCHING...") : state === "playing" ? t("PLAYING NOW") : t("PLAY");
    window.dispatchEvent(new CustomEvent("maestro-play-state", { detail: state }));
  }

  function currentMemoryMb() {
    return savedMemoryMb() || Number(ramSlider.value) || DEFAULT_MEMORY_MB;
  }

  // The one way a launch starts: Play, the preflight checklist's buttons,
  // and window.Maestro.play (Join from the Servers tab) all come through
  // here, so every one of them gets the same pre-flight check in app.py.
  function startPlay(version, variant, join, acceptWarnings) {
    if (!hasBridge()) {
      holdStatus(t("Launching needs the app window, not a plain browser preview."), "error");
      return Promise.resolve({ ok: false });
    }
    return bridge
      .play(version, variant, currentMemoryMb(), join || null, !!acceptWarnings)
      .then(function (result) {
        if (result && !result.ok && result.error) holdStatus(result.error, "error");
        if (result && result.ok) window.dispatchEvent(new Event("maestro-play"));
        return result;
      });
  }

  playButton.addEventListener("click", function () {
    if (!hasBridge()) {
      holdStatus(t("Launching needs the app window, not a plain browser preview."), "error");
      return;
    }
    if (playState === "playing") {
      bridge.focus_game().then(function (result) {
        if (result && !result.ok && result.error) holdStatus(result.error, "error");
      });
      return;
    }
    if (!currentSelection) {
      holdStatus(t("Pick a version first."), "error");
      return;
    }
    // Play stays pressable while signed out on purpose: a button that
    // quietly does nothing teaches nothing,
    // whereas pressing it says what is missing.
    startPlay(currentSelection.version, currentSelection.variant, null, false);
  });

  window.__maestro = window.__maestro || {};

  window.__maestro.job = {
    onBusy: function (busy) {
      // A job starting is the next action, so whatever was being held has
      // been superseded and this job's own reporting takes the line.
      if (busy) releaseStatus();
      setBusy(busy);
      if (busy) return;
      clearProgress();
      var next = playWhenIdle;
      playWhenIdle = null;
      if (next) startPlay(next.version, next.variant, next.join, false);
    },
    onStatus: function (text) {
      setStatus(text);
    },
    onProgress: function (payload) {
      showProgress(payload);
    },
    onResult: function (text) {
      clearProgress();
      flashStatus(text);
      activity("done", text);
    },
    onError: function (text) {
      clearProgress();
      holdStatus(text, "error");
      activity("error", text);
    },
    // Something to read that is not a failure -- the mixed shared mods
    // folder, mods still skipped after a catch-up install. Held like an
    // error, without the error tone. A held error still outranks it: the
    // notice is added after the error rather than erasing it.
    onNotice: function (text) {
      activity("notice", text);
      if (statusHeld && jobStatus.getAttribute("data-tone") === "error") {
        var current = jobStatus.textContent;
        if (current.indexOf(text) === -1) holdStatus(current + " " + text, "error");
        return;
      }
      holdStatus(text);
    },
    onPlayStarted: function (payload) {
      console.log(
        "[play] " + payload.profile + " running as pid " + payload.pid + ", log: " + payload.logPath
      );
    }
  };

  window.__maestro.play = {
    // A launch that supersedes whatever the button was tracking before --
    // always wins, the same way a fresh press of Play always would.
    onLaunching: function (payload) {
      trackedGamePid = payload.pid;
      setPlayState("launching");
    },
    // These two only ever describe the launch the button is currently
    // tracking: a background watcher for an earlier, already-superseded
    // game reporting in later must not undo the current state.
    onPlaying: function (payload) {
      if (payload.pid !== trackedGamePid) return;
      setPlayState("playing");
      window.dispatchEvent(new Event("maestro-playtime"));
    },
    onExited: function (payload) {
      if (payload.pid !== trackedGamePid) return;
      setPlayState("idle");
      window.dispatchEvent(new Event("maestro-playtime"));
    },
    onWatchFailed: function (payload) {
      if (payload.pid === trackedGamePid) setPlayState("idle");
    },
    onCrashed: function (payload) {
      shell.showCrash(payload);
    }
  };

  window.__maestro.account = {
    onRestoring: function (payload) {
      accountLabel.textContent = payload.username + "…";
    },
    onSignedIn: function (payload) {
      setAccount(payload.username, payload.uuid);
      renderAccounts();
    },
    onSignedOut: function (payload) {
      setAccount(null);
      renderAccounts();
      if (payload && payload.message) holdStatus(payload.message);
    },
    onAccounts: function (payload) {
      savedAccounts = (payload && payload.accounts) || [];
      renderAccounts();
    }
  };

  document.addEventListener("keydown", function (event) {
    if (event.isComposing || event.defaultPrevented) return;
    if (event.key === "Tab") {
      var dialogs = document.querySelectorAll('.report:not([hidden])');
      var active = dialogs[dialogs.length - 1];
      if (!active) return;
      var controls = Array.from(active.querySelectorAll("button:enabled")).filter(function (button) {
        return button.getClientRects().length;
      });
      var index = controls.indexOf(document.activeElement);
      if (index < 0 || (event.shiftKey ? index === 0 : index === controls.length - 1)) {
        event.preventDefault();
        if (controls.length) controls[event.shiftKey ? controls.length - 1 : 0].focus();
      }
      return;
    }
    if (event.key !== "Escape") return;
    // Equal z-index: the last visible dialog in the DOM is on top.
    // Consume this key before extra.js can close the panel underneath.
    if (!document.getElementById("viewer").hidden) window.__maestro.screenshots.close();
    else if (!shell.supportDialog.hidden) shell.supportDialog.hidden = true;
    else if (!shell.badmodDialog.hidden) shell.badmodDialog.hidden = true; // The search stays as it is.
    else if (!shell.crashDialog.hidden) shell.crashDialog.hidden = true;
    else if (!shell.preflightDialog.hidden) shell.closePreflight();
    else if (!shell.reportDialog.hidden) shell.closeReport();
    else if (!versionMenu.hidden) { closeVersionMenu(); versionToggle.focus(); }
    else if (!settingsPanel.hidden) { closeSettingsPanel(); settingsToggle.focus(); }
    else if (!shell.contentPanel.hidden) { shell.closeContentPanel(); shell.contentToggle.focus(); }
    else if (!shell.aboutPanel.hidden) { shell.closeAboutPanel(); shell.aboutToggle.focus(); }
    else if (!shell.skinsPanel.hidden) { shell.closeSkinsPanel(); accountToggle.focus(); }
    else if (!accountPanel.hidden) { closeAccountPanel(); accountToggle.focus(); }
    else return;
    event.preventDefault();
    event.stopImmediatePropagation();
  }, true);

  // How much room the dock and the readout under it need, measured rather
  // than guessed: the bottom group's height depends on what is in it, and a
  // fixed offset went stale the moment the progress bar was added.
  var bottomGroup = document.querySelector(".bottom-group");

  function measureDockClearance() {
    var top = bottomGroup.getBoundingClientRect().top;
    root.style.setProperty("--dock-clearance", Math.round(window.innerHeight - top + 16) + "px");
  }

  // Settings and About size themselves against this too, so it has to be
  // right before any panel opens, not only once Content has: measured now,
  // on every resize, and whenever the bottom group itself changes height
  // (the progress bar appearing, a status line wrapping).
  measureDockClearance();
  window.addEventListener("resize", measureDockClearance);
  if (window.ResizeObserver) {
    new ResizeObserver(measureDockClearance).observe(bottomGroup);
  }

  /* ------------------------------------ window.MaestroShell (the panels) -- */

  // What the files split off from this one (content.js, skins.js, about.js and
  // troubleshoot.js) share with it and with each other. They load right after
  // this file and put their own names on it, so those are only there once the
  // page has loaded: use them in handlers, never while a file runs.
  var shell = window.MaestroShell = {
    accountPanel: accountPanel,
    bridge: bridge,
    carriesFiles: carriesFiles,
    closeAccountPanel: closeAccountPanel,
    closeSettingsPanel: closeSettingsPanel,
    closeVersionMenu: closeVersionMenu,
    currentMemoryMb: currentMemoryMb,
    findPack: findPack,
    flashStatus: flashStatus,
    formatGb: formatGb,
    hasBridge: hasBridge,
    holdStatus: holdStatus,
    measureDockClearance: measureDockClearance,
    setRamValue: setRamValue,
    startPlay: startPlay,
    writeLocal: writeLocal,
    get accountUsername() { return accountUsername; },
    get accountUuid() { return accountUuid; },
    get currentSelection() { return currentSelection; },
    get jobBusy() { return jobBusy; },
    get playWhenIdle() { return playWhenIdle; },
    set playWhenIdle(value) { playWhenIdle = value; }
  };

  /* ------------------------------------------- window.Maestro (extra.js) -- */

  // What extra.js (mods, modpacks, servers -- loaded after this file) may
  // use. play() is the very path the Play button takes, pre-flight included.
  window.Maestro = {
    bridge: bridge,
    checkReleases: function () { return shell.checkReleases(); },
    lastCheck: function () { return shell.lastCheck; },
    progressText: progressText,
    play: function (options) {
      var opts = options || {};
      var version = opts.version || (currentSelection && currentSelection.version) || "";
      var variant = opts.variant || (currentSelection && currentSelection.variant) || "";
      if (!version && !isPackVariant(variant)) {
        holdStatus(t("Pick a version first."), "error");
        return Promise.resolve({ ok: false, error: t("Pick a version first.") });
      }
      return startPlay(version, variant, opts.join || null, false);
    },
    refreshVersions: function () {
      if (!hasBridge()) return;
      // Keeps the selection when it is still listed -- see renderVersions.
      gameFolderReady.then(function () {
        // A pack may have finished importing after the active scan read its folders.
        if (cataloguePending) refreshQueued = true;
        else requestVersions();
      });
    },
    selection: function () {
      return currentSelection ? { version: currentSelection.version, variant: currentSelection.variant } : null;
    },
    instanceChoices: function () {
      return {
        directory: currentGameFolder, private: packsData.slice(),
        releases: (versionsData || []).map(function (row) { return row.version; }),
        installed: (versionsData || []).filter(function (row) {
          return row.optimizedInstalled || row.fabricInstalled || row.vanillaInstalled;
        }).map(function (row) {
          return { version: row.version, variant: row.optimizedInstalled ? "optimized" : row.fabricInstalled ? "fabric" : "vanilla" };
        }),
        // Optimized has its own folder; Fabric and Vanilla share one.
        folders: (versionsData || []).reduce(function (rows, row) {
          if (row.optimizedInstalled) rows.push({ version: row.version, variant: "optimized", name: "Optimized" });
          if (row.fabricInstalled) rows.push({ version: row.version, variant: "fabric", name: "Fabric" });
          else if (row.vanillaInstalled) rows.push({ version: row.version, variant: "vanilla", name: "Vanilla" });
          return rows;
        }, [])
      };
    },
    // The selected instance was deleted: another selection, and a word about it.
    forgetInstance: function (text) {
      var gone = currentSelection;
      packsData = packsData.filter(function (row) { return row.variant !== gone.variant; });
      renderVersions(); // Picks another one: this one is no longer listed.
      applyFilter();
      if (currentSelection) selectVariant(currentSelection.version, currentSelection.variant);
      flashStatus(text);
    },
    selectInstance: function (entry, updated) {
      if (updated && VARIANTS.indexOf(entry.variant) === -1) {
        var known = findPack(entry.variant);
        if (known && known.icon && !entry.icon) entry.icon = known.icon;
        packsData = [entry].concat(packsData.filter(function (row) { return row.variant !== entry.variant; }));
        renderVersions();
        applyFilter();
      }
      var listed = findPack(entry.variant);
      if (listed && listed.version === entry.version) selectVariant(entry.version, entry.variant);
      else if (VARIANTS.indexOf(entry.variant) !== -1 &&
               (versionsData || []).some(function (row) { return row.version === entry.version; })) {
        selectVariant(entry.version, entry.variant);
      } else return false;
      return true;
    },
    signedIn: function () { return !!accountUsername; },
    takeLaunchRequest: takeLaunchRequest,
    memoryMb: function () {
      return currentMemoryMb();
    },
    showError: function (text) {
      clearProgress();
      holdStatus(text, "error");
    },
    showNotice: function (text) {
      window.__maestro.job.onNotice(text);
    },
    showResult: function (text) {
      flashStatus(text);
    },
    isBusy: function () {
      return jobBusy;
    }
  };

  // Restore whatever background was saved last session, or tune the scrim
  // vars for the bundled one (should land at ~0 -- it was measured bare).
  onBridgeReady(function (available) {
    if (!available) {
      applyAdaptiveScrim(DEFAULT_BACKGROUND_URL);
      return;
    }
    var request = backgroundRequest;
    bridge.get_custom_background().then(function (result) {
      if (request !== backgroundRequest) return;
      if (result && result.ok && result.dataUrl) {
        applyBackground(result.dataUrl);
      } else {
        applyAdaptiveScrim(DEFAULT_BACKGROUND_URL);
      }
    });
  });
})();
