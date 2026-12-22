/* Find the bad mod. core/badmod.py decides what to switch off; this asks
   "crashed or worked?" after every test and starts the next one. */
(function () {
  "use strict";
  var t = window.MaestroText.t;

  var dialog = document.getElementById("badmod");
  var message = document.getElementById("badmod-message");
  var hint = document.getElementById("badmod-hint");
  var actions = document.getElementById("badmod-actions");
  var current = null; // what the page was last told: {version, variant, stage, ...}
  var asked = {};     // selections looked at in this session

  function button(text, action, primary) {
    var node = document.createElement("button");
    node.type = "button";
    node.className = primary ? "report__close" : "settings-panel__mini-button";
    node.textContent = text;
    node.addEventListener("click", action);
    return node;
  }

  function spacer() {
    var node = document.createElement("span");
    node.className = "report__spacer";
    return node;
  }

  function say(text) {
    hint.textContent = text;
    hint.hidden = !text;
  }

  function lock(locked) {
    Array.prototype.forEach.call(actions.querySelectorAll("button"), function (node) { node.disabled = locked; });
  }

  function step(action, after) {
    var at = current || {};
    lock(true);
    return window.Maestro.bridge.badmod_step(action, at.version || "", at.variant || "").then(function (result) {
      lock(false);
      if (!result || !result.ok) {
        say((result && result.error) || t("That did not work. Try again."));
        return;
      }
      if (after) after(result);
    });
  }

  function stop(action) {
    return step(action, function (result) {
      dialog.hidden = true;
      current = null;
      window.Maestro.showResult(result.text);
      window.dispatchEvent(new Event("maestro-mods-changed"));
    });
  }

  function test() {
    // Again before every start: puts the right half off even after the launcher was closed halfway.
    step("start", function () {
      var at = current;
      dialog.hidden = true;
      window.Maestro.play({ version: at.version, variant: at.variant });
    });
  }

  function show(state) {
    current = state;
    var names = state.suspects.join(", ");
    actions.textContent = "";
    if (state.stage === "testing" && state.asking) {
      message.textContent = t("Did Minecraft crash this time?");
      say(t("Test {round}. {off} of {total} mods were off.", {round: state.round, off: state.off, total: state.total}) + " " +
          (state.crashed ? t("It looks like it crashed.") : t("It looks like you closed it yourself.")));
      var crashed = button(t("It crashed"), function () { step("crashed"); }, state.crashed);
      var worked = button(t("It worked"), function () { step("worked"); }, !state.crashed);
      actions.append(button(t("Stop"), function () { stop("stop"); }), spacer(),
                     state.crashed ? worked : crashed, state.crashed ? crashed : worked);
    } else if (state.stage === "testing") {
      message.textContent = state.resumed
        ? t("You were looking for a bad mod here, and some of your mods are still off.")
        : t("Test {round}: {off} of {total} mods are off for now.", {round: state.round, off: state.off, total: state.total});
      say((state.roundsLeft === 1 ? t("Start the game and do what made it crash. Then close it and say what happened. At most {roundsLeft} more test. Use a test world: a world opened without its mods can lose their blocks.", {roundsLeft: state.roundsLeft}) : t("Start the game and do what made it crash. Then close it and say what happened. At most {roundsLeft} more tests. Use a test world: a world opened without its mods can lose their blocks.", {roundsLeft: state.roundsLeft})));
      actions.append(button(t("Stop and put my mods back"), function () { stop("stop"); }), spacer(),
                     button(t("Later"), function () { dialog.hidden = true; }), button(t("Start test"), test, true));
    } else {
      message.textContent = {
        found: t(state.suspects.length > 1 ? "{names} cause the crash. They need each other, so they go together."
          : "{names} causes the crash.", {names: names}),
        unsure: t("Most likely {names}, but the game also crashed without it. There may be more than one bad mod.", {names: names}),
        not_a_mod: t("The game crashes with these mods off as well, so they are not the cause. Try Repair, or copy the logs for help.")
      }[state.stage];
      say(state.stage === "not_a_mod" ? "" : t("Updating it may help. You can turn it on again in Mods."));
      actions.append(spacer());
      if (state.stage !== "not_a_mod") actions.append(button(t("Turn it off"), function () { stop("disable"); }));
      actions.append(button(t("Put my mods back"), function () { stop("stop"); }, true));
    }
    dialog.hidden = false;
    actions.lastChild.focus();
  }

  dialog.addEventListener("click", function (event) { event.stopPropagation(); });
  document.getElementById("crash-badmod").addEventListener("click", function () {
    current = null;
    window.Maestro.bridge.badmod_step("start").then(function (result) {
      if (result && result.ok) document.getElementById("crash").hidden = true;
      else window.Maestro.showError((result && result.error) || t("Could not start looking."));
    });
  });

  window.__maestro = window.__maestro || {};
  window.__maestro.badmod = {
    onState: show,
    open: function (selection) {
      return window.Maestro.bridge.badmod_step("start", selection.version, selection.variant);
    },
    // A search left open is offered when its instance is selected, once per session.
    onSelected: function (selection) {
      var key = selection.version + "|" + selection.variant;
      if (asked[key] || !window.Maestro.bridge) return;
      asked[key] = true;
      window.Maestro.bridge.badmod_state(selection.version, selection.variant);
    }
  };
})();
