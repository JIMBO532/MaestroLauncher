/* Friends: who is online, and joining them. Everything shown comes from other
   people's launchers, so it only ever reaches the page as text (ui.h). */
(function () {
  "use strict";
  var t = window.MaestroText.t;
  var ui = window.MaestroPanels;
  var h = ui.h;
  var STATUS_LABELS = { online: t("Online"), away: t("Away"), offline: t("Offline") };
  var state = null;
  var shown = "";
  var view = "friends";
  var plan = null;
  var working = false;
  var pushes = 0;

  function api() {
    var bridge = ui.api();
    return bridge && bridge.friends_open ? bridge : null;
  }
  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }
  function button(text, onclick, extra) {
    return h("button", { type: "button", class: "x-button" + (extra ? " " + extra : ""), text: text, onclick: onclick });
  }
  function say(text, tone) { ui.setMessage(note, text, tone); }

  /* ------------------------------------------------------------- structure */

  var subtitle = h("div", { class: "x-panel__subtitle" });
  var note = h("div", { class: "x-note", role: "status", hidden: true });
  var problem = h("div", { class: "x-note", role: "status", "data-tone": "warn", hidden: true });
  var tabs = h("div", { class: "i-tabs", role: "group", "aria-label": t("Friends sections") });
  var tabButtons = {};
  [["friends", t("Friends")], ["add", t("Add")], ["privacy", t("Privacy")]].forEach(function (item) {
    tabButtons[item[0]] = h("button", {
      type: "button", class: "x-button", id: "friends-tab-" + item[0], text: item[1],
      onclick: function () { say(""); show(item[0]); }
    });
    tabs.appendChild(tabButtons[item[0]]);
  });

  // The controls stay in place while the lists around them refresh, so typing
  // or an open menu is never interrupted by a friend coming online.
  var mode = h("select", { id: "friends-mode", class: "x-select" }, [
    h("option", { value: "auto", text: t("Automatic (Away after 10 minutes)") }),
    h("option", { value: "online", text: t("Online") }),
    h("option", { value: "away", text: t("Away") }),
    h("option", { value: "hidden", text: t("Appear offline") })
  ]);
  mode.addEventListener("change", function () { choose("friends_set_mode", mode.value); });
  var requests = h("div", { class: "f-group", id: "friends-requests" });
  var modLists = h("div", { class: "f-group", id: "friends-mods" });
  var list = h("div", { class: "f-group", id: "friends-list" });
  var friendsView = h("div", { class: "x-scroll i-body" }, [
    h("label", { class: "i-field" }, [h("span", { class: "x-label", text: t("Your status") }), mode]),
    requests, modLists, list
  ]);

  var code = h("output", { class: "f-code", id: "friends-code" });
  var copy = button(t("Copy"), function () {
    api().friends_copy_code().then(function (r) {
      say(r && r.ok ? t("Code copied. Send it to a friend.") : (r && r.error) || t("Couldn't copy the code."), r && r.ok ? "ok" : "error");
    });
  });
  var input = h("input", {
    id: "friends-input", class: "x-input", type: "text", maxlength: "32", autocomplete: "off",
    spellcheck: "false", placeholder: "MF-ABCDE-12345"
  });
  input.addEventListener("keydown", function (event) { if (event.key === "Enter") add(); });
  var send = button(t("Send request"), add, "x-button--strong");
  send.id = "friends-send";
  var sent = h("div", { class: "f-group", id: "friends-sent" });
  var addView = h("div", { class: "x-scroll i-body" }, [
    h("div", { class: "i-field" }, [
      h("span", { class: "x-label", text: t("Your friend code") }),
      h("div", { class: "x-row" }, [code, copy])
    ]),
    h("div", { class: "x-hint", text: t("Only give it to people you know. They still need your OK to become a friend.") }),
    h("label", { class: "i-field" }, [h("span", { class: "x-label", text: t("Add a friend by their code") }), input]),
    h("div", { class: "x-row x-row--end" }, [send]),
    sent
  ]);

  var share = h("button", {
    id: "friends-share", class: "x-switch-row", type: "button", role: "switch", "aria-checked": "false",
    onclick: function () { choose("friends_set_share", share.getAttribute("aria-checked") !== "true"); }
  }, [h("span", { text: t("Share current server with friends") }), h("span", { class: "x-switch", "aria-hidden": "true" })]);
  var sound = h("button", {
    id: "friends-sound", class: "x-switch-row", type: "button", role: "switch", "aria-checked": "true",
    onclick: function () { choose("friends_set_invite_sound", sound.getAttribute("aria-checked") !== "true"); }
  }, [h("span", { text: t("Play a sound when a friend invites you") }), h("span", { class: "x-switch", "aria-hidden": "true" })]);
  var notice = h("button", {
    id: "friends-notice", class: "x-switch-row", type: "button", role: "switch", "aria-checked": "false",
    onclick: function () { choose("friends_set_online_notice", notice.getAttribute("aria-checked") !== "true"); }
  }, [h("span", { text: t("Tell me when a friend comes online") }), h("span", { class: "x-switch", "aria-hidden": "true" })]);
  var blocked = h("div", { class: "f-group", id: "friends-blocked" });
  var privacyView = h("div", { class: "x-scroll i-body" }, [
    share,
    h("div", { class: "x-hint", text: t("Lets all your friends see and join the server you're on. When it's off, only someone you invite sees it. If a server runs at someone's home, its address can show where they connect from. Addresses on your own network and single-player worlds are never shared.") }),
    sound,
    h("div", { class: "x-hint", text: t("So you notice an invite while Minecraft is in fullscreen. Silent while you appear offline.") }),
    notice,
    blocked,
    h("div", { class: "i-block" }, [
      h("div", { class: "x-row i-row" }, [
        button(t("New friend code"), function () { run("friends_new_code", [], t("You have a new friend code.")); }),
        button(t("Turn off Friends"), function () { run("friends_set_enabled", [false], t("Friends is off.")); }),
        button(t("Delete my friends data"), function () { run("friends_delete", [], t("Your friends data was deleted.")); })
      ])
    ])
  ]);

  var joinText = h("p", { class: "f-text" });
  var joinOptions = h("div", { class: "i-form", id: "friends-join-options" });
  var joinView = h("div", { class: "x-scroll i-body" }, [
    joinText, joinOptions, h("div", { class: "x-row x-row--end" }, [button(t("Cancel"), function () { show("friends"); })])
  ]);

  // One friend: what this player keeps about them, on this PC only.
  var chosen = null;
  var personName = h("div", { class: "x-label", id: "friend-name" });
  var nickname = h("input", { id: "friend-nickname", class: "x-input", type: "text", maxlength: "32", autocomplete: "off", spellcheck: "false" });
  nickname.addEventListener("keydown", function (event) { if (event.key === "Enter") keepNote(); });
  function noteSwitch(id, text) {
    var node = h("button", { id: id, class: "x-switch-row", type: "button", role: "switch", "aria-checked": "false", onclick: function () {
      node.setAttribute("aria-checked", node.getAttribute("aria-checked") === "true" ? "false" : "true");
      keepNote();
    } }, [h("span", { text: text }), h("span", { class: "x-switch", "aria-hidden": "true" })]);
    return node;
  }
  var favourite = noteSwitch("friend-favourite", t("Favourite: always at the top"));
  var muted = noteSwitch("friend-muted", t("Mute: no sounds or notifications"));
  var personView = h("div", { class: "x-scroll i-body" }, [
    personName,
    h("label", { class: "i-field" }, [h("span", { class: "x-label", text: t("Nickname") }), h("div", { class: "x-row" }, [
      nickname, button(t("Save"), function () { keepNote(t("Nickname saved.")); })
    ])]),
    favourite, muted,
    h("div", { class: "x-hint", text: t("Only you see this. It stays on this PC.") }),
    h("div", { class: "x-row i-row" }, [button(t("Send my mods"), sendMods)]),
    h("div", { class: "x-hint", text: t("Sends the list of mods of the version selected beside Play. Your friend can make a new instance with the same ones. Worlds, settings and other files are never sent.") }),
    h("div", { class: "x-row i-row" }, [
      button(t("Back"), function () { show("friends"); }),
      button(t("Block"), function () { leave("friends_block"); }),
      button(t("Remove friend"), function () { leave("friends_remove"); })
    ])
  ]);

  function open(friend) {
    chosen = friend;
    personName.textContent = friend.name;
    nickname.value = friend.nickname || "";
    favourite.setAttribute("aria-checked", friend.favourite ? "true" : "false");
    muted.setAttribute("aria-checked", friend.muted ? "true" : "false");
    say("");
    show("person");
    nickname.focus();
  }
  function keepNote(done) {
    run("friends_set_note", [
      chosen.id, nickname.value, favourite.getAttribute("aria-checked") === "true", muted.getAttribute("aria-checked") === "true"
    ], done || t("Saved."));
  }
  // Looking takes the list from the service, so it can be opened once.
  function takeMods(who, look) {
    run("friends_take_mods", [who.id]).then(function (r) { if (look && r && r.ok) ui.showModList(r.code, called(who)); });
  }
  function sendMods() {
    if (working) return;
    var selection = window.Maestro.selection() || {};
    var to = called(chosen);
    var waiting = run("friends_send_mods", [chosen.id, selection.version || "", selection.variant || ""]);
    if (working) say(t("Looking up your mods…"));
    waiting.then(function (r) {
      if (r && r.ok) say(t("Sent to {name}: {what}.", {name: to, what: r.message}), "ok");
      else if (r && r.cancelled) say("");
    });
  }
  function leave(action) {
    run(action, [chosen.id, chosen.name]).then(function (r) { if (r && r.ok) show("friends"); });
  }

  var introText = h("p", { class: "f-text" });
  var turnOn = button(t("Turn on Friends"), function () { run("friends_set_enabled", [true]); }, "x-button--strong");
  turnOn.id = "friends-enable";
  var reset = button(t("Delete my friends data"), function () { run("friends_delete", [], t("Your friends data was deleted.")); });
  var introView = h("div", { class: "x-scroll i-body" }, [introText, h("div", { class: "x-row i-row" }, [turnOn, reset])]);

  var views = { intro: introView, friends: friendsView, add: addView, privacy: privacyView, join: joinView, person: personView };
  var toggle = ui.railItem("friends-toggle", t("Friends"), "friends", "friends-panel");
  var badge = h("span", { class: "rail__item-badge", id: "friends-badge", hidden: true });
  toggle.appendChild(badge);
  var panel = h("section", { class: "x-panel i-panel", id: "friends-panel", hidden: true, "aria-label": t("Friends") }, [
    h("div", { class: "x-panel__header" }, [
      h("div", { class: "x-panel__heading" }, [h("div", { class: "x-panel__title", text: t("Friends") }), subtitle])
    ]),
    tabs, problem, note, introView, friendsView, addView, privacyView, joinView, personView
  ]);

  /* ------------------------------------------------------------- rendering */

  function show(name) {
    view = name;
    if (name !== "join") plan = null;
    var on = !!(state && state.enabled);
    var current = on ? view : "intro";
    Object.keys(views).forEach(function (key) { views[key].hidden = key !== current; });
    tabs.hidden = !on;
    Object.keys(tabButtons).forEach(function (key) {
      var pressed = key === view || ((view === "join" || view === "person") && key === "friends");
      tabButtons[key].setAttribute("aria-pressed", pressed ? "true" : "false");
    });
  }

  function person(who, meta, status, actions) {
    return h("div", { class: "x-item", "data-id": who.id }, [
      h("div", { class: "x-item__main" }, [
        h("div", { class: "x-item__title" }, [
          status ? h("span", { class: "x-dot", "data-state": status, "aria-hidden": "true" }) : null,
          who.favourite ? h("span", { class: "f-star", text: "★", role: "img", "aria-label": t("Favourite") }) : null,
          h("span", { class: "x-item__name", text: who.name, title: who.name })
        ]),
        meta ? h("div", { class: "x-item__meta", text: meta, title: meta }) : null
      ]),
      h("div", { class: "f-actions" }, actions)
    ]);
  }

  function group(node, label, people, row) {
    clear(node);
    node.hidden = !people.length;
    if (!people.length) return;
    node.appendChild(h("div", { class: "x-label", text: label + " (" + people.length + ")" }));
    people.forEach(function (who) { node.appendChild(row(who)); });
  }

  function called(who) { return who.nickname || who.name; }

  function friendRow(friend) {
    var meta = STATUS_LABELS[friend.status] + (friend.activity ? " · " + friend.activity : "");
    if (friend.nickname) meta = friend.name + " · " + meta;
    if (friend.muted) meta += " · " + t("Muted");
    return person({ id: friend.id, name: called(friend), favourite: friend.favourite }, meta, friend.status, [
      friend.joinable ? h("button", {
        type: "button", class: "x-button x-button--primary x-button--small", text: t("Join"),
        "aria-label": t("Join {name}", {name: called(friend)}), onclick: function () { join(friend); }
      }) : null,
      friend.status !== "offline" ? h("button", {
        type: "button", class: "x-button x-button--small", text: t("Invite"),
        "aria-label": t("Invite {name} to your server", {name: called(friend)}),
        onclick: function () { run("friends_invite", [friend.id], t("Invite sent to {name}.", {name: called(friend)})); }
      }) : null,
      ui.iconButton("edit", t("Nickname, favourite and more for {name}", {name: called(friend)}), function () { open(friend); })
    ]);
  }

  function render(next) {
    var text = JSON.stringify(next);
    if (text === shown) return;
    var before = state && state.account && state.account.uuid;
    shown = text;
    state = next;
    if (before !== (state.account && state.account.uuid)) {
      // Another account: nothing typed or planned for the last one carries over.
      input.value = "";
      say("");
      view = "friends";
    }
    subtitle.textContent = state.account ? state.account.name + (state.enabled ? " · " +
      (state.mode === "hidden" ? t("Appearing offline") : state.connected ? STATUS_LABELS[state.status] : t("Not connected")) : "") : "";
    ui.setMessage(problem, state.message, "warn");
    badge.hidden = !state.requests.length;
    toggle.setAttribute("aria-label", state.requests.length ? t("Friends, {count} new requests", {count: state.requests.length}) : t("Friends"));

    introText.textContent = !state.configured
      ? t("Friends isn't available in this version of the launcher yet.")
      : !state.account
        ? t("Sign in at the top right to use Friends.")
        : t("See when your friends are online and join their server. Friends see your player name, whether you're online, and which version you play. Your current server stays private unless you share it or invite someone. Nothing is sent until you turn this on.");
    turnOn.hidden = !state.configured || !state.account;
    reset.hidden = turnOn.hidden || !state.message;

    if (document.activeElement !== mode) mode.value = state.mode;
    share.setAttribute("aria-checked", state.shareServer ? "true" : "false");
    sound.setAttribute("aria-checked", state.inviteSound ? "true" : "false");
    notice.setAttribute("aria-checked", state.onlineNotice ? "true" : "false");
    code.textContent = state.code || t("Connecting…");
    copy.disabled = !state.code;

    // Keep the keyboard where it was when a list is rebuilt around it.
    var focused = document.activeElement;
    var row = focused && focused.closest ? focused.closest(".x-item[data-id]") : null;
    var keep = row && panel.contains(row) ? [row.parentNode.id, row.getAttribute("data-id"), focused.getAttribute("aria-label")] : null;
    group(requests, t("Friend requests"), state.requests, function (who) {
      return person(who, t("Name not verified"), null, [
        button(t("Accept"), function () { run("friends_respond", [who.id, true]); }, "x-button--strong x-button--small"),
        button(t("Decline"), function () { run("friends_respond", [who.id, false]); }, "x-button--small"),
        ui.iconButton("block", t("Block {name}", {name: who.name}), function () { run("friends_block", [who.id, who.name]); })
      ]);
    });
    group(modLists, t("Mods from friends"), state.modLists || [], function (who) {
      return person({ id: who.id, name: called(who) }, t("Sent you their mods"), null, [
        button(t("See mods"), function () { takeMods(who, true); }, "x-button--strong x-button--small"),
        button(t("No thanks"), function () { takeMods(who, false); }, "x-button--small")
      ]);
    });
    group(list, t("Friends"), state.friends, friendRow);
    if (!state.friends.length) {
      list.hidden = false;
      list.appendChild(h("div", { class: "x-empty", text: state.connected
        ? t("No friends yet. Open Add to share your code or enter a friend's.")
        : t("Your friends show up here once the launcher connects.") }));
    }
    group(sent, t("Waiting for an answer"), state.sent, function (who) {
      return person(who, "", null, [button(t("Cancel"), function () { run("friends_cancel", [who.id]); }, "x-button--small")]);
    });
    group(blocked, t("Blocked"), state.blocked, function (who) {
      return person(who, "", null, [button(t("Unblock"), function () { run("friends_unblock", [who.id]); }, "x-button--small")]);
    });
    if (keep) {
      Array.from(document.getElementById(keep[0]).querySelectorAll("button")).some(function (node) {
        if (node.closest(".x-item").getAttribute("data-id") !== keep[1] || node.getAttribute("aria-label") !== keep[2]) return false;
        node.focus();
        return true;
      });
    }
    show(view);
    showInvite();
  }

  /* --------------------------------------------------------------- invites */

  var inviteCard = document.getElementById("invite");
  var inviteWhere = document.getElementById("invite-where");
  var inviteProblem = document.getElementById("invite-problem");
  var inviteJoin = document.getElementById("invite-join");
  var invite = null;
  var inviteShownAt = 0;
  var answering = false;
  var answered = {}; // So a list that was already on its way can't bring one back.

  function sameInvite(a, b) { return a.id === b.id && a.at === b.at; }

  // One at a time. The one on screen stays until it is answered or over, so a
  // second invite never swaps the Join button under the pointer.
  function showInvite() {
    if (answering) return;
    var waiting = state.invites.filter(function (other) { return !answered[other.id + other.at]; });
    if (invite && waiting.some(function (other) { return sameInvite(invite, other); })) return;
    invite = waiting[0] || null;
    // The keyboard focus stays where it is: whoever is typing keeps typing.
    inviteCard.hidden = !invite;
    if (!invite) return;
    document.getElementById("invite-title").textContent = t("{name} invited you", {name: called(invite)});
    inviteWhere.textContent = inviteWhere.title = invite.activity;
    inviteProblem.textContent = "";
    inviteShownAt = Date.now();
  }

  // A click already on its way when the invite appeared was meant for something else.
  function tooSoon() { return Date.now() - inviteShownAt < 500; }

  function dismissInvite() {
    var bridge = api();
    var seen = pushes;
    if (!invite || !bridge || answering) return;
    answered[invite.id + invite.at] = true;
    bridge.friends_dismiss_invite(state.account.uuid, invite.id, invite.at).then(function (r) { if (r && r.ok) settle(seen, r); });
    showInvite();
  }

  function acceptInvite() {
    var bridge = api();
    var selection = window.Maestro.selection() || {};
    var account = state.account;
    var asked = invite;
    if (!asked || !bridge || !account || answering) return;
    answering = true;
    inviteJoin.disabled = true;
    inviteProblem.textContent = "";
    function failed(text) {
      answering = false;
      inviteJoin.disabled = false;
      showInvite();
      if (invite && sameInvite(invite, asked)) inviteProblem.textContent = text;
    }
    bridge.friends_invite_plan(account.uuid, asked.id, asked.at, selection.version || "", selection.variant || "").then(function (r) {
      if (!r || !r.ok) { failed((r && r.error) || t("Couldn't join. Try again.")); return; }
      answering = false;
      inviteJoin.disabled = false;
      dismissInvite();
      plan = r;
      if (r.exact) { start(r.options[0]); return; }
      if (panel.hidden) toggle.click();
      offer();
    }, function () { failed(t("Couldn't join. Try again.")); });
  }

  // Answering, or just touching, the card does not close an open panel.
  inviteCard.addEventListener("click", function (event) { event.stopPropagation(); });
  document.getElementById("invite-later").addEventListener("click", function () { if (!tooSoon()) dismissInvite(); });
  inviteJoin.addEventListener("click", function () { if (!tooSoon()) acceptInvite(); });

  /* --------------------------------------------------------------- actions */

  // Python pushes every change, so an answer is only news when nothing was
  // pushed while it was on its way.
  function settle(seen, r) { if (seen === pushes) render(r.state); }

  function syncControls() {
    if (!state) return;
    mode.value = state.mode;
    share.setAttribute("aria-checked", state.shareServer ? "true" : "false");
    sound.setAttribute("aria-checked", state.inviteSound ? "true" : "false");
    notice.setAttribute("aria-checked", state.onlineNotice ? "true" : "false");
  }

  // Privacy choices never wait behind another action.
  function choose(name, value) {
    var bridge = api();
    var seen = pushes;
    if (!bridge || !state || !state.account) { syncControls(); return; }
    say("");
    bridge[name](state.account.uuid, value).then(function (r) {
      if (r && r.ok) settle(seen, r);
      else say((r && r.error) || t("Couldn't change that. Try again."), "error");
      syncControls();
    }, function () { say(t("Couldn't change that. Try again."), "error"); syncControls(); });
  }

  // One at a time, always for the account on screen when the button was pressed.
  function run(name, args, done) {
    var bridge = api();
    if (!bridge) { say(t("This needs the launcher window, not a plain browser preview."), "error"); return Promise.resolve(null); }
    if (working || !state || !state.account) return Promise.resolve(null);
    working = true;
    var seen = pushes;
    panel.setAttribute("aria-busy", "true");
    say("");
    return bridge[name].apply(bridge, [state.account.uuid].concat(args)).then(function (r) {
      if (r && r.ok) {
        settle(seen, r);
        if (done) say(done, "ok");
      } else if (r && !r.cancelled) say(r.error || t("That didn't work. Try again."), "error");
      return r;
    }, function () { say(t("That didn't work. Try again."), "error"); }).then(function (r) {
      working = false;
      panel.removeAttribute("aria-busy");
      return r;
    });
  }

  function add() {
    if (!input.value.trim()) { input.focus(); return; }
    send.disabled = true;
    run("friends_add", [input.value]).then(function (r) {
      send.disabled = false;
      if (r && r.ok) { input.value = ""; say(t("Request sent. They show up once they accept."), "ok"); }
    });
  }

  function join(friend) {
    var bridge = api();
    var selection = window.Maestro.selection() || {};
    if (working || !bridge) return;
    working = true;
    say("");
    bridge.friends_join_plan(state.account.uuid, friend.id, selection.version || "", selection.variant || "").then(function (r) {
      working = false;
      if (!r || !r.ok) { say((r && r.error) || t("Couldn't join. Try again."), "error"); return; }
      plan = r;
      if (r.exact) start(r.options[0]);
      else offer();
    }, function () {
      working = false;
      say(t("Couldn't join. Try again."), "error");
    });
  }

  function offer() {
    joinText.textContent = t("Joining {name}.", {name: plan.name}) + " " + plan.message;
    clear(joinOptions);
    plan.options.forEach(function (option, index) {
      var text = option.installed ? t("Join with {label}", {label: option.label}) : t("Install {label} and join", {label: option.label});
      joinOptions.appendChild(button(text, function () { start(option); }, index ? "" : "x-button--primary"));
    });
    show("join");
    var first = joinView.querySelector("button");
    if (first) first.focus();
  }

  // The same path as Play and Servers' Join, pre-flight checklist included.
  function start(option) {
    var target = plan.join;
    show("friends");
    ui.close("friends");
    window.Maestro.play({ version: option.version, variant: option.variant, join: target });
  }

  /* --------------------------------------------------------------- startup */

  function load() {
    var bridge = api();
    if (!bridge) return;
    var seen = pushes;
    bridge.friends_open().then(function (r) { if (r && r.ok) settle(seen, r); });
  }

  ui.register("friends", toggle, panel, load);
  show("friends");
  window.__maestro.friends = {
    onState: function (next) { pushes += 1; render(next); },
    onOnline: function (text) { window.Maestro.showResult(text); }
  };
  if (api()) load();
  else window.addEventListener("pywebviewready", load);
})();
