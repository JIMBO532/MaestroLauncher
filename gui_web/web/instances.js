/* Private folders share the version picker and the launcher's job queue. */
(function () {
  "use strict";
  var t = window.MaestroText.t;
  var ui = window.MaestroPanels;
  var m = window.Maestro;
  var h = ui.h;
  var view = "manage";
  var group = "resourcepacks";
  var snapshot = null;
  var serial = 0;
  var pending = null;

  function button(id, label, action, primary) {
    return h("button", {
      type: "button", id: id, text: label, onclick: action,
      class: "x-button" + (primary ? " x-button--primary" : "")
    });
  }

  function row(children) { return h("div", { class: "x-row i-row" }, children); }
  var LOADERS = {vanilla: "Vanilla", fabric: "Fabric", quilt: "Quilt", forge: "Forge", neoforge: "NeoForge"};
  function hint(text) { return h("div", { class: "x-hint", text: text }); }
  function field(text, control) {
    return h("label", { class: "i-field" }, [h("span", { class: "x-label", text: text }), control]);
  }
  function select(id, choices, current) {
    return h("select", { id: id, class: "x-select" }, choices.map(function (item) {
      return h("option", { value: item[0], text: item[1], selected: item[0] === current });
    }));
  }
  function when(seconds) {
    if (!seconds) return t("Not played yet");
    return new Date(seconds * 1000).toLocaleString(window.MaestroText.locale, {
      month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit"
    });
  }
  function duration(seconds) {
    if (seconds < 60) return seconds ? t("< 1 min") : t("{minutes} min", {minutes: 0});
    var hours = Math.floor(seconds / 3600);
    return hours ? t("{hours} h {minutes} min", {hours: hours, minutes: Math.floor(seconds / 60 % 60)}) : t("{minutes} min", {minutes: Math.floor(seconds / 60 % 60)});
  }
  function message(text, tone) { ui.setMessage(note, text, tone); }
  function fail(error) { message(error || t("Could not finish. Refresh and try again."), "error"); }

  var title = h("div", { class: "x-panel__subtitle" });
  var note = h("div", { class: "x-note", role: "status", hidden: true });
  var body = h("div", { class: "x-scroll i-body" });
  var tabs = h("div", { class: "i-tabs", role: "group", "aria-label": t("Instance details") });
  var add = button("instance-new", t("New instance"), function () { edit("create"); });
  var back = ui.iconButton("back", t("Back to instance"), function () { show("manage"); });
  var toggle = ui.railItem("instances-toggle", t("Instances"), "instances", "instances-panel");
  var panel = h("section", { class: "x-panel i-panel", id: "instances-panel", hidden: true,
                             "aria-label": t("Instances") }, [
    h("div", { class: "x-panel__header" }, [
      back, h("div", { class: "x-panel__heading" }, [
        h("div", { class: "x-panel__title", text: t("Instances") }), title
      ]), add
    ]), tabs, note, body
  ]);
  var views = {manage: t("Manage"), worlds: t("Worlds"), launch: t("Launch"), packs: t("Packs"), screenshots: t("Screenshots"), recent: t("Recent")};
  Object.keys(views).forEach(function (name) {
    tabs.appendChild(button("instance-tab-" + name, views[name], function () { show(name); }));
  });

  function show(name) {
    view = name;
    message("");
    render();
  }

  function render() {
    var editing = !views[view];
    back.hidden = !editing;
    add.hidden = editing;
    add.disabled = !!pending || !m.selection();
    tabs.hidden = editing;
    body.replaceChildren();
    body.scrollTop = 0;
    Object.keys(views).forEach(function (name) {
      document.getElementById("instance-tab-" + name).setAttribute("aria-pressed", String(name === view));
    });
    if (!snapshot) {
      title.textContent = m.selection() ? t("Selected beside Play") : t("Pick a version beside Play");
      body.appendChild(button("instance-refresh", t("Refresh"), function () { load(); }));
      return;
    }
    title.textContent = snapshot.name + " · " + LOADERS[snapshot.loader] + " · " + snapshot.version;
    title.title = title.textContent;
    if (view === "pack") renderPackUpdate();
    else if (view === "delete") renderDelete();
    else if (window.MaestroTransfer.pages[view]) renderElsewhere(window.MaestroTransfer.pages[view]);
    else if (editing) renderForm();
    else if (view === "worlds") renderElsewhere(window.MaestroWorlds);
    else if (view === "screenshots") renderElsewhere(window.MaestroScreenshots);
    else if (view === "launch") renderLaunch();
    else if (view === "packs") renderPacks();
    else if (view === "recent") renderRecent();
    else renderManage();
  }

  async function load(status) {
    var token = ++serial;
    var selected = m.selection();
    var bridge = ui.api();
    snapshot = null;
    render();
    if (!selected) return fail(t("Pick a version beside Play, then open Instances."));
    if (!bridge || !bridge.get_instance_info) return fail(t("Open Instances in the launcher window."));
    message(t("Checking local files…"));
    try {
      var result = await bridge.get_instance_info(selected.version, selected.variant);
      if (token !== serial || panel.hidden) return;
      if (!result || !result.ok) return fail(result && result.error);
      snapshot = result;
      if (wantsNew && !pending) view = "create";
      wantsNew = false;
      render();
      message(status || "", "ok");
    } catch (e) {
      if (token === serial) fail();
    }
  }

  function choose(entry) {
    if (pending || m.isBusy()) return fail(t("Wait for the current job to finish first."));
    if (!m.selectInstance(entry)) fail(t("This version is no longer available. Pick another instance."));
  }

  function openFolder(kind) {
    var bridge = ui.api();
    if (!snapshot || !bridge) return;
    bridge.open_instance_data(snapshot.version, snapshot.variant, kind).then(function (result) {
      if (!result || !result.ok) fail(result && result.error);
    }).catch(function () { fail(); });
  }

  function renderManage() {
    var items = m.instanceChoices().private.slice();
    if (snapshot.shared) items.unshift({ label: snapshot.name, variant: snapshot.variant, version: snapshot.version });
    var picker = select("instance-select", items.map(function (item) {
      return [item.variant, item.label];
    }), snapshot.variant);
    picker.addEventListener("change", function () { choose(items[picker.selectedIndex]); });
    var rename = button("instance-rename", t("Rename"), function () { edit("rename"); });
    rename.hidden = !snapshot.named;
    var stats = snapshot.settings;
    body.append(
      field(t("Selected beside Play"), picker),
      snapshot.shared ? "" : renderPicture(),
      hint(snapshot.shared ? t("Built-in versions share worlds, resource packs and shaders.")
                           : t("Worlds, mods, packs and game options stay in this folder.")),
      snapshot.modpack ? h("div", { class: "i-block" }, [
        h("div", { class: "x-label", text: t("Modpack version {version}", {version: snapshot.modpack.version || t("unknown")}) }),
        row([button("instance-pack-update", t("Update modpack"), function () { edit("pack"); })])
      ]) : "",
      row([button("instance-duplicate", t("Duplicate"), function () { edit("duplicate"); }), rename,
           button("instance-export", t("Export"), function () { edit("export"); }),
          snapshot.loader === "vanilla" ? "" : button("instance-mod-list", t("Copy mod list"), copyModList),
           button("instance-settings", t("Copy settings…"), function () { edit("settings"); }),
           snapshot.loader === "vanilla" ? "" : button("instance-upgrade", t("Newer Minecraft…"), function () { edit("upgrade"); }),
           button("instance-open", t("Open folder"), function () { openFolder("instance"); }),
           button("instance-delete", t("Delete…"), function () { edit("delete"); })]),
      h("div", { class: "i-block" }, [
        h("div", { class: "x-label", text: t("World backups") }),
        hint(t("A verified ZIP is saved locally before a detected world format upgrade.")),
        row([button("instance-backup", t("Back up now"), function () { submit("backup"); }),
             button("instance-backups", t("View backups"), function () { openFolder("backups"); })])
      ]),
      hint(stats.lastPlayed ? t("{duration} played · {when}", {duration: duration(stats.seconds), when: when(stats.lastPlayed)}) : t("Not played yet"))
    );
    if (snapshot.running) message(t("Close Minecraft before copying or changing files."), "warn");
  }

  // For a friend without the Friends tab: they paste it under Mods > Import modpack.
  function copyModList(event) {
    var control = event.currentTarget;
    control.disabled = true;
    message(t("Looking up your mods…"));
    ui.api().mods_copy_list(snapshot.version, snapshot.variant).then(function (result) {
      control.disabled = false;
      if (result && result.ok) message(t("Copied a list of {what}. A friend pastes it under Mods > Import modpack.", {what: result.message}), "ok");
      else fail(result && result.error);
    });
  }

  function renderPicture() {
    var entry = m.instanceChoices().private.filter(function (item) { return item.variant === snapshot.variant; })[0] || {};
    function set(remove) {
      return function (event) {
        change(event.currentTarget, function () {
          return ui.api().instance_icon(snapshot.version, snapshot.variant, remove).then(function (result) {
            if (result && result.ok) {
              entry.icon = result.icon || null; // The version menu's own entry; the refresh redraws it.
              m.refreshVersions();
            }
            return result;
          });
        }, remove ? t("Picture removed.") : t("Picture saved."));
      };
    }
    return row([
      entry.icon ? h("img", { class: "instance-icon instance-icon--large", src: entry.icon, alt: "" }) : "",
      button("instance-icon", entry.icon ? t("Change picture…") : t("Choose a picture…"), set(false)),
      entry.icon ? button("instance-icon-remove", t("Remove"), set(true)) : "",
      button("instance-shortcut", t("Create desktop shortcut"), function () {
        ui.api().instance_shortcut(snapshot.version, snapshot.variant).then(function (result) {
          if (result && result.ok) message(result.message, "ok");
          else fail(result && result.error);
        });
      })
    ]);
  }

  function renderElsewhere(owner) {
    var shown = snapshot;
    var name = view;
    owner.open({
      body: body, selection: snapshot, message: message, fail: fail,
      leave: function () { show("manage"); },
      finish: function (text) { view = "manage"; load(text); },
      isOpen: function () { return !panel.hidden && view === name && snapshot === shown; }
    });
  }

  function edit(action) {
    if (!snapshot || pending) return;
    show(action);
  }

  function renderForm() {
    var action = view;
    var create = action === "create";
    var exporting = action === "export";
    var label = {create: t("New instance"), duplicate: t("Duplicate instance"),
                 rename: t("Rename instance"), export: t("Private .mrpack export")}[action];
    var input = h("input", { id: "instance-name", class: "x-input", type: "text",
      placeholder: t("e.g. Weekend survival"), maxlength: "48", required: true, autocomplete: "off" });
    if (action === "rename") input.value = snapshot.name;
    if (action === "duplicate") input.value = t("{name} copy", {name: snapshot.name.slice(0, 43)});
    var releases = m.instanceChoices().releases.slice();
    if (releases.indexOf(snapshot.version) < 0) releases.unshift(snapshot.version);
    var version = select("instance-version", releases.map(function (v) { return [v, v]; }), snapshot.version);
    var loader = select("instance-loader", [], "");
    var loaderNote = hint("");
    loaderNote.id = "instance-loader-note";
    if (create) {
      askLoaders(version.value, loader, loaderNote);
      version.addEventListener("change", function () { askLoaders(version.value, loader, loaderNote); });
    }
    var picker = create ? window.MaestroTransfer.settingsPicker(function () { return { version: version.value }; }, function () {
      // Created before the answer is here, it would be without the settings.
      confirm.disabled = picker.waiting();
    }) : null;
    if (create) version.addEventListener("change", picker.refresh);
    var confirm = button("instance-save", {create: t("Create"), duplicate: t("Duplicate"),
                         rename: t("Save name"), export: t("Export locally")}[action], null, true);
    confirm.type = "submit";
    var form = h("form", { class: "i-form", onsubmit: function (event) {
      event.preventDefault();
      submit(action, input.value, create ? version.value : snapshot.version, loader.value, picker && picker.value());
    } }, [
      h("div", { class: "i-heading", text: label }),
      exporting ? null : field(t("Name"), input),
      create ? row([field("Minecraft", version), field(t("Mod loader"), loader)]) : null,
      create ? loaderNote : null,
      create ? picker.node : null,
      hint({
        create: t("Starts empty, with separate worlds and packs. Play installs Minecraft and the mod loader. Mods only work with the loader they were made for."),
        rename: t("Your files, launch settings and saved server links stay in place."),
        duplicate: t("Copies mod JARs and pack ZIPs, including disabled ones. Worlds, unpacked folders, options and launcher settings stay behind."),
        export: t("Saves mod JARs and pack ZIPs locally. Excludes worlds, unpacked folders, accounts and settings. Only share files you have permission to distribute.")
      }[action]),
      row([button("instance-cancel", t("Cancel"), function () { show("manage"); }), confirm])
    ]);
    body.append(form);
    if (create) body.append(h("div", { class: "i-block" }, [
      hint(t("Do you have instances in Prism Launcher, MultiMC or CurseForge?")),
      row([button("instance-import", t("Import from another launcher…"), function () { edit("launchers"); })])
    ]));
    if (!exporting) { input.focus(); input.select(); }
  }

  var wantsNew = false;  // the version menu asked for the New instance form
  // Which loaders exist for a Minecraft version is asked online, once per version.
  var offered = {};

  function fillLoaders(version, loader, note) {
    var known = offered[version];
    var wanted = loader.value || snapshot.loader;
    var kinds = known ? known.loaders.slice() : [["fabric", "Fabric"]];
    kinds.push(["vanilla", "Vanilla"]);
    if (!kinds.some(function (item) { return item[0] === wanted; })) wanted = kinds[0][0];
    loader.replaceChildren.apply(loader, kinds.map(function (item) {
      return h("option", { value: item[0], text: item[1], selected: item[0] === wanted });
    }));
    note.textContent = known ? known.error : t("Looking up Forge, NeoForge and Quilt for {version}…", {version: version});
    note.hidden = !note.textContent;
  }

  function askLoaders(version, loader, note) {
    if (offered[version] && offered[version].error) delete offered[version];
    fillLoaders(version, loader, note);
    if (offered[version]) return;
    ui.api().loader_choices(version).then(function (result) {
      if (result && !result.ok) window.__maestro.instances.onLoaders({ version: version, loaders: [["fabric", "Fabric"]], error: result.error });
    });
  }

  function renderDelete() {
    var shown = snapshot;
    var what = hint(t("Looking at what is in it…"));
    var confirm = button("instance-save", t("Move to Recycle Bin"), function () { submit("delete"); });
    confirm.classList.add("x-button--danger");
    confirm.disabled = true;
    body.append(h("div", { class: "i-form" }, [
      h("div", { class: "i-heading", text: t("Delete {name}?", {name: snapshot.name}) }),
      what,
      hint(snapshot.shared
        ? t("Your worlds, resource packs, shaders and screenshots are shared by all built-in versions. They stay. Playing this version again starts with fresh mods.")
        : t("Other instances and the shared worlds stay. You can restore it from the Recycle Bin.")),
      row([button("instance-cancel", t("Cancel"), function () { show("manage"); }), confirm])
    ]));
    document.getElementById("instance-cancel").focus();
    function failed(error) {
      if (snapshot !== shown || view !== "delete") return;
      what.textContent = "";
      fail(error);
    }
    ui.api().instance_contents(snapshot.version, snapshot.variant).then(function (found) {
      if (snapshot !== shown || view !== "delete") return;
      if (!found || !found.ok) return failed(found && found.error);
      var worlds = found.worlds;
      var parts = [];
      if (worlds.length) {
        var named = worlds.slice(0, 5).join(", ") + (worlds.length > 5 ? "…" : "");
        parts.push(worlds.length > 1 ? t("{count} worlds ({names})", {count: worlds.length, names: named}) : t("the world {name}", {name: named}));
      }
      parts.push(t(found.mods === 1 ? "{count} mod" : "{count} mods", {count: found.mods}), t("its settings"));
      what.textContent = t("This deletes {what}. {size} MB in total.", {what: parts.join(", "), size: (found.size / 1048576).toFixed(1)});
      what.classList.toggle("i-warning", worlds.length > 0);
      confirm.disabled = false;
    }, function () { failed(); });
  }

  function renderPackUpdate() {
    var bridge = ui.api();
    var picker = select("instance-pack-version", [["", t("Looking for newer versions…")]], "");
    var update = button("instance-pack-save", t("Update"), function () { run(picker.value); }, true);
    var file = button("instance-pack-file", t("Update from file…"), function () { run(""); });
    var cancel = button("instance-cancel", t("Cancel"), function () {
      if (pending) bridge.packs_cancel();
      else show("manage");
    });
    picker.disabled = update.disabled = true;
    picker.hidden = !snapshot.modpack.online;
    update.hidden = picker.hidden;
    body.append(h("div", { class: "i-form" }, [
      h("div", { class: "i-heading", text: t("Update modpack") }),
      hint(t("Installed: {version}", {version: snapshot.modpack.version || t("unknown version")})),
      picker,
      hint(t("Your worlds, the mods you added and the settings you changed stay. Everything is downloaded first; if anything goes wrong the modpack stays as it is. A world opened in a newer Minecraft can't go back, so make a backup first if the version changes.")),
      row([cancel, file, update])
    ]));
    if (snapshot.modpack.online) {
      bridge.pack_versions(snapshot.version, snapshot.variant).then(function (result) {
        if (result && !result.ok) window.__maestro.instances.onPackVersions({ variant: snapshot.variant, versions: [], error: result.error });
      });
    }

    async function run(id) {
      if (pending) return;
      if (m.isBusy()) return fail(t("Wait for the current job to finish first."));
      var job = {};
      pending = job;
      update.disabled = file.disabled = picker.disabled = true;
      message(t("Updating…"));
      var result = await bridge.pack_update(snapshot.version, snapshot.variant, id);
      if (pending !== job || (result && result.ok)) return;
      pending = null;
      packReady();
      if (result && result.cancelled) message("");
      else fail(result && result.error);
    }
  }

  function packReady() {
    var picker = document.getElementById("instance-pack-version");
    if (!picker) return;
    picker.disabled = document.getElementById("instance-pack-save").disabled = !picker.value;
    document.getElementById("instance-pack-file").disabled = false;
  }

  async function submit(action, name, version, loader, settings) {
    if (!snapshot || pending) return;
    if (m.isBusy()) return fail(t("Wait for the current job to finish first."));
    var bridge = ui.api();
    var job = {};
    pending = job;
    var submitter = document.getElementById(action === "backup" ? "instance-backup" : "instance-save");
    if (submitter) submitter.disabled = true;
    message(action === "backup" ? t("Checking world files…") : t("Working…"));
    try {
      var response = await bridge.instance_action(action, version || snapshot.version,
                                                 snapshot.variant, name || "", loader || "", settings || null);
      // A synchronous fixture or a short rename can complete before the promise resolves.
      if (pending !== job || (response && response.ok)) return;
      pending = null;
      if (submitter) submitter.disabled = false;
      fail(response && response.error);
    } catch (e) {
      if (pending !== job) return;
      pending = null;
      if (submitter) submitter.disabled = false;
      fail();
    }
  }

  window.__maestro.instances = {
    onLaunchRequest: function () { m.takeLaunchRequest(); },
    create: function () {
      wantsNew = true;
      if (panel.hidden) toggle.click();
      else load();
    },
    onLoaders: function (result) {
      offered[result.version] = result;
      var version = document.getElementById("instance-version");
      if (!version || version.value !== result.version || !snapshot) return;
      fillLoaders(result.version, document.getElementById("instance-loader"), document.getElementById("instance-loader-note"));
    },
    onPackVersions: function (result) {
      var picker = document.getElementById("instance-pack-version");
      if (!picker || !snapshot || result.variant !== snapshot.variant) return;
      var choices = result.versions.map(function (item) { return h("option", { value: item.id, text: item.label }); });
      if (!choices.length) {
        choices = [h("option", { value: "", text: result.error ? t("Could not look for updates") : t("This is the newest version") })];
      }
      picker.replaceChildren.apply(picker, choices);
      if (pending) return; // An update from a file runs; it unlocks these when it ends.
      packReady();
      if (result.error) fail(result.error);
    },
    onComplete: function (result) {
      pending = null;
      var directory = m.instanceChoices().directory;
      if (directory && result.directory && directory !== result.directory) return;
      if (!result.ok) {
        var submitter = document.getElementById(result.action === "backup" ? "instance-backup" : "instance-save");
        if (submitter) submitter.disabled = false;
        packReady();
        fail(result.error);
        return;
      }
      view = "manage";
      if (result.deleted) return m.forgetInstance(result.message);
      if (result.entry) {
        m.selectInstance(result.entry, true);
        if (result.action === "pack" && !panel.hidden) load(result.message);
      }
      else if (!panel.hidden) load(result.message);
    }
  };

  // ``typed`` is for what someone wrote: a refused one stays there to be corrected.
  async function change(control, operation, status, typed) {
    if (control.disabled || pending) return;
    var token = serial;
    control.disabled = true;
    try {
      var result = await operation();
      if (token !== serial || panel.hidden) return;
      if (result && result.ok) return load(result.untried ? t("Saved, but not tried yet: Java is downloaded the first time you play this version. If the game doesn't start then, remove these options.") : status);
      if (!typed) render();
      if (!result || !result.cancelled) fail(result && result.error);
    } catch (e) {
      if (token === serial) fail();
    } finally { control.disabled = false; }
  }

  function renderLaunch() {
    var prefs = snapshot.settings;
    var bridge = ui.api();
    var options = [[0, t("Default · {number} GB", {number: (m.memoryMb() / 1024).toFixed(1)})]];
    var slider = document.getElementById("ram-slider");
    for (var mb = +slider.min; mb <= +slider.max; mb += +slider.step) {
      options.push([mb, t("{number} GB", {number: (mb / 1024).toFixed(1)})]);
    }
    if (!options.some(function (pair) { return pair[0] === prefs.memoryMb; })) {
      options.push([prefs.memoryMb, t("{number} MB", {number: prefs.memoryMb})]);
    }
    var ram = select("instance-memory", options, prefs.memoryMb);
    ram.addEventListener("change", function () {
      change(ram, function () {
        return bridge.set_instance_memory(snapshot.version, snapshot.variant, +ram.value);
      }, t("Memory saved for this selection."));
    });
    function java(event) {
      var control = event.currentTarget;
      change(control, function () {
        return bridge.choose_instance_java(snapshot.version, snapshot.variant, control === reset);
      }, t("Java saved for this selection."));
    }
    var reset = button("instance-java-reset", t("Automatic"), java);
    reset.disabled = !prefs.java && !prefs.invalidJava;
    var sizes = [["", t("As in the game")], ["fullscreen", t("Fullscreen")], ["854x480", "854 × 480"], ["1280x720", "1280 × 720"],
      ["1600x900", "1600 × 900"], ["1920x1080", "1920 × 1080"]];
    if (!sizes.some(function (pair) { return pair[0] === prefs.window; })) sizes.push([prefs.window, prefs.window.replace("x", " × ")]);
    sizes.push(["custom", t("Another size…")]);
    var size = select("instance-window", sizes, prefs.window);
    function side(id, label) {
      return h("input", { id: id, class: "x-input", type: "text", inputmode: "numeric", maxlength: "4", "aria-label": label, placeholder: label });
    }
    var wide = side("instance-window-width", t("Width")), high = side("instance-window-height", t("Height"));
    function saveWindow(control, value, typed) {
      change(control, function () { return bridge.set_instance_window(snapshot.version, snapshot.variant, value); }, t("Window saved for this selection."), typed);
    }
    var custom = row([wide, high, button("instance-window-save", t("Save"), function (event) {
      saveWindow(event.currentTarget, wide.value.trim() + "x" + high.value.trim(), true);
    })]);
    custom.hidden = true;
    size.addEventListener("change", function () {
      custom.hidden = size.value !== "custom";
      if (custom.hidden) saveWindow(size, size.value);
      else wide.focus();
    });
    var flags = h("input", { id: "instance-java-options", class: "x-input", type: "text", maxlength: "2000", spellcheck: "false", autocomplete: "off", placeholder: t("None") });
    flags.value = prefs.javaOptions;
    var saveFlags = button("instance-java-options-save", t("Save"), function () {
      message(t("Trying these with Java…"));
      change(saveFlags, function () {
        return bridge.set_instance_java_options(snapshot.version, snapshot.variant, flags.value, m.memoryMb());
      }, t("Java options saved for this selection."), true);
    });
    body.append(
      field(t("Memory"), ram), field(t("Game window"), size), custom,
      hint(t("Changes apply to this selection the next time you play or join a server.")),
      h("div", { class: "i-block" }, [
        h("div", { class: "x-label", text: t("Java runtime") }),
        h("div", { class: "i-path", text: prefs.invalidJava ? t("Invalid choice · reset to Automatic") :
          prefs.java || t("Automatic · provided by Minecraft") }),
        row([button("instance-java", t("Choose Java…"), java), reset]),
        hint(t("Choose java.exe or javaw.exe only from a Java installation you trust."))
      ]),
      h("div", { class: "i-block" }, [
        field(t("Java options"), flags), row([saveFlags]),
        hint(t("For experts. Leave this empty unless you know what an option does."))
      ])
    );
  }

  function renderPacks() {
    var bridge = ui.api();
    var files = snapshot.packs[group] || [];
    var kind = select("instance-pack-kind", [["resourcepacks", t("Resource packs")], ["shaderpacks", t("Shaders")]], group);
    kind.setAttribute("aria-label", t("Pack type"));
    kind.addEventListener("change", function () { group = kind.value; render(); });
    body.append(row([kind,
      button("instance-pack-add", t("Add"), function () {
        document.getElementById("content-toggle").click();
        document.querySelector('.content-panel__type[data-type="' +
          (group === "resourcepacks" ? "resourcepack" : "shader") + '"]').click();
      }),
      button("instance-pack-open", t("Folder"), function () { openFolder(group); })
    ]));
    body.append(hint((snapshot.shared ? t("Shared across built-in versions. Show makes a pack available in Minecraft. Select it in the game to use it.") : t("Show makes a pack available in Minecraft. Select it in the game to use it."))));
    if (!files.length) body.append(h("div", { class: "x-empty", text: t("No packs here yet.") }));
    files.forEach(function (pack) {
      var action = button(null, pack.enabled ? t("Hide") : t("Show"), function () {
        change(action, function () {
          return bridge.toggle_instance_pack(snapshot.version, snapshot.variant, group, pack.name, !pack.enabled);
        }, pack.enabled ? t("Pack hidden.") : t("Pack available in Minecraft."));
      });
      action.disabled = snapshot.running;
      action.setAttribute("aria-label", action.textContent + " " + pack.name);
      body.append(h("div", { class: "x-item" + (pack.enabled ? "" : " is-off") }, [
        h("div", { class: "x-item__main" }, [
          h("div", { class: "x-item__name", title: pack.name, text: pack.name }),
          hint((pack.folder ? (pack.enabled ? t("Folder · Available") : t("Folder · Hidden")) : (pack.enabled ? t("ZIP · Available") : t("ZIP · Hidden"))))
        ]), action
      ]));
    });
    if (snapshot.running) message(t("Close Minecraft before moving packs."), "warn");
  }

  function renderRecent() {
    var choices = m.instanceChoices();
    var count = 0;
    snapshot.recent.forEach(function (item) {
      var found = choices.private.find(function (p) { return p.variant === item.variant && p.version === item.version; });
      var kind = {fabric: "Fabric", optimized: "Optimized", vanilla: "Vanilla"}[item.variant];
      if (!found && !(kind && choices.releases.indexOf(item.version) >= 0)) return;
      count += 1;
      var label = found ? found.label : kind + " · " + item.version;
      body.append(h("div", { class: "x-item" }, [
        h("div", { class: "x-item__main" }, [
          h("div", {class: "x-item__name", text: label, title: label}),
          hint(when(item.lastPlayed) + " · " + duration(item.seconds))
        ]),
        button(null, t("Select"), function () { choose(item); })
      ]));
    });
    if (!count) body.append(h("div", { class: "x-empty",
      text: t("After you reach the Minecraft menu, recently played versions will appear here.") }));
  }

  ui.register("instances", toggle, panel, function () { view = "manage"; load(); });
  window.addEventListener("maestro-selection", function () {
    if (!panel.hidden) { view = "manage"; load(); }
  });
  window.addEventListener("maestro-versions", function () {
    if (!panel.hidden && !pending && views[view]) load();
  });
  window.addEventListener("maestro-playtime", function () {
    if (!panel.hidden && !pending && views[view]) load();
  });
})();
