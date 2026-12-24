/* The first start: sign in, pick a version, play. Python says whether this is one. */
(function () {
  "use strict";
  var t = window.MaestroText.t;
  var ui = window.MaestroPanels;
  var h = ui.h;
  var picked = false;
  var list = h("ol", { class: "guide__steps" });
  var card = h("section", { class: "guide", id: "guide", "aria-label": t("Getting started"), hidden: true }, [
    h("div", { class: "guide__head" }, [
      h("span", { class: "guide__title", text: t("Welcome. Three steps and you are in the game.") }),
      h("button", { class: "x-button x-button--small", id: "guide-skip", type: "button", text: t("Skip"), onclick: finish })
    ]),
    list
  ]);
  document.querySelector(".bottom-group").prepend(card);

  function finish() {
    card.hidden = true;
    ui.api().guide_done();
  }

  function press(id) {
    return function (event) {
      event.stopPropagation(); // A click elsewhere on the page closes the menu it would open.
      document.getElementById(id).click();
    };
  }

  function button(id, text, action, strong) {
    return h("button", { class: "x-button x-button--small" + (strong ? " x-button--strong" : ""), id: id, type: "button", text: text, onclick: action });
  }

  function render() {
    if (card.hidden) return;
    var selection = window.Maestro.selection();
    var name = selection ? document.getElementById("status-installed").textContent : "";
    var steps = [
      { done: window.Maestro.signedIn(), title: t("Sign in"), text: t("With the Microsoft account that owns Minecraft: Java Edition. Your browser opens for it."),
        buttons: [button("guide-sign-in", t("Sign in"), press("account-toggle"), true)] },
      { done: picked, title: t("Pick a version"), text: name ? t("{name} is selected. Optimized is the fastest; Fabric is for your own mods; Vanilla is the plain game.", {name: name}) : t("Choose one beside Play."),
        buttons: [button("guide-keep", t("Keep this one"), function () { picked = true; render(); }, true), button("guide-choose", t("Choose another"), press("version-toggle"))] },
      { done: false, title: t("Play"), text: t("The first start downloads the game, so it takes a few minutes."),
        buttons: [button("guide-play", t("Play"), press("play-button"), true)] }
    ];
    var now = steps.findIndex(function (step) { return !step.done; });
    var focused = card.contains(document.activeElement);
    list.replaceChildren.apply(list, steps.map(function (step, index) {
      return h("li", { class: "guide__step" + (step.done ? " is-done" : index === now ? " is-now" : ""), "aria-current": index === now ? "step" : null }, [
        h("span", { class: "guide__number", "aria-hidden": "true", text: step.done ? "✓" : String(index + 1) }),
        h("div", { class: "guide__text" }, [
          h("div", { class: "guide__name", text: step.title + (step.done ? " " + t("(done)") : "") }),
          index === now ? h("div", { class: "x-hint", text: step.text }) : null,
          index === now ? h("div", { class: "x-row i-row" }, step.buttons) : null
        ])
      ]);
    }));
    if (focused) list.querySelector("button").focus();
  }

  window.addEventListener("maestro-account", render);
  window.addEventListener("maestro-selection", function () {
    if (!card.hidden && window.Maestro.signedIn()) picked = true;
    render();
  });
  window.addEventListener("maestro-play", function () { if (!card.hidden) finish(); });
  // The first list means the game folder is settled and there is something to choose from.
  window.addEventListener("maestro-versions", function () {
    if (!card.hidden) return render();
    ui.api().guide_state().then(function (result) {
      if (!result || !result.show) return;
      card.hidden = false;
      render();
    });
  });
})();
