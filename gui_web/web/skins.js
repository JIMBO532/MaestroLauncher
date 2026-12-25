/* The Skin panel: the account's own skin, front and back, and uploading another. wardrobe.js and capes.js add to it. */
(function () {
  "use strict";
  var t = window.MaestroText.t;
  var shell = window.MaestroShell; // app.js, and what the other panels put there
  var accountPanel = shell.accountPanel;
  var bridge = shell.bridge;
  var carriesFiles = shell.carriesFiles;
  var closeSettingsPanel = shell.closeSettingsPanel;
  var closeVersionMenu = shell.closeVersionMenu;
  var hasBridge = shell.hasBridge;
  var holdStatus = shell.holdStatus;
  var measureDockClearance = shell.measureDockClearance;

  // A flat front and back view, drawn from the skin PNG one texel at a time
  // and scaled up without smoothing. Layout of a 64x64 skin (and the old
  // 64x32, which has no separate left limbs or outer layers -- the right
  // ones are mirrored, as the game does).

  var skinsPanel = document.getElementById("skins-panel");
  var skinsWho = document.getElementById("skins-who");
  var skinsMeta = document.getElementById("skins-meta");
  var skinsNote = document.getElementById("skins-note");
  var skinFront = document.getElementById("skin-front");
  var skinBack = document.getElementById("skin-back");
  var skinChooseButton = document.getElementById("skin-choose");
  var skinFileLabel = document.getElementById("skin-file");
  var skinPending = document.getElementById("skin-pending");
  var skinDiscardButton = document.getElementById("skin-discard");
  var skinUploadButton = document.getElementById("skin-upload");
  var skinModelButtons = skinPending.querySelectorAll(".skins-panel__model");

  var currentSkin = null;        // {skin, cape, variant, offline} as app.py sent it
  var pendingSkinUrl = null;     // a picked file's preview, not uploaded yet
  var pendingModel = "classic";
  var savedPreview = null;       // {image, variant} of a saved skin being looked at (wardrobe.js)
  var capePreview = null;        // {image} of a cape being looked at (capes.js); no image is no cape
  var skinTurn = 0;              // pictures load in any order; only the last one asked for is drawn

  function loadImage(url) {
    return new Promise(function (resolve, reject) {
      if (!url) {
        resolve(null);
        return;
      }
      var image = new Image();
      image.onload = function () { resolve(image); };
      image.onerror = function () { reject(new Error("unreadable image")); };
      image.src = url;
    });
  }

  // Slim skins leave the outer column of each arm empty: a 64x64 skin with a
  // transparent texel at (55, 20) has 3-pixel arms.
  function looksSlim(image) {
    if (!image || image.naturalHeight !== 64) return false;
    var probe = document.createElement("canvas");
    probe.width = 64;
    probe.height = 64;
    var ctx = probe.getContext("2d", { willReadFrequently: true });
    ctx.drawImage(image, 0, 0);
    return ctx.getImageData(55, 20, 1, 1).data[3] === 0;
  }

  // The game draws a skin's inner layer fully opaque (only the outer layer
  // -- hat, jacket, sleeves, trousers -- may be see-through), so a gap in
  // the inner layer shows as its colour, usually black. Same here, so the
  // preview matches what other players see.
  function opaqueInnerLayer(image) {
    var canvas = document.createElement("canvas");
    canvas.width = image.naturalWidth;
    canvas.height = image.naturalHeight;
    var ctx = canvas.getContext("2d", { willReadFrequently: true });
    ctx.drawImage(image, 0, 0);
    var regions = [[0, 0, 32, 16], [0, 16, 64, 16]];
    if (canvas.height === 64) regions.push([16, 48, 32, 16]);
    regions.forEach(function (r) {
      var data = ctx.getImageData(r[0], r[1], r[2], r[3]);
      for (var i = 3; i < data.data.length; i += 4) data.data[i] = 255;
      ctx.putImageData(data, r[0], r[1]);
    });
    return canvas;
  }

  // A figure is 16 texels wide on a canvas of any size.
  function part(ctx, image, sx, sy, w, h, dx, dy, mirror) {
    var S = ctx.canvas.width / 16;
    if (!mirror) {
      ctx.drawImage(image, sx, sy, w, h, dx * S, dy * S, w * S, h * S);
      return;
    }
    ctx.save();
    ctx.translate((dx + w) * S, dy * S);
    ctx.scale(-1, 1);
    ctx.drawImage(image, sx, sy, w, h, 0, 0, w * S, h * S);
    ctx.restore();
  }

  function clearCanvas(canvas) {
    var ctx = canvas.getContext("2d");
    ctx.imageSmoothingEnabled = false;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    return ctx;
  }

  // dx/dy below are in texels on a 16x32 figure, centred horizontally.
  // Without a back canvas only the front is drawn.
  function drawSkinViews(image, slim, cape, frontCanvas, backCanvas) {
    var front = clearCanvas(frontCanvas);
    var back = backCanvas && clearCanvas(backCanvas);
    if (image) drawFigure(front, back, image, slim);
    if (back && cape) part(back, cape, 1, 1, 10, 16, 3, 8);        // outside face; the inside is at 12
  }

  function drawFigure(front, back, image, slim) {
    var legacy = image.naturalHeight === 32;
    image = opaqueInnerLayer(image);
    var a = slim && !legacy ? 3 : 4;   // arm width
    var ox = (16 - (8 + 2 * a)) / 2;   // left edge of the figure
    var bx = ox + a;                   // body/head x

    // -- front: the player's right side is on the viewer's left --
    part(front, image, 8, 8, 8, 8, bx, 0);                         // head
    part(front, image, 20, 20, 8, 12, bx, 8);                      // body
    part(front, image, 44, 20, a, 12, ox, 8);                      // right arm
    part(front, image, 4, 20, 4, 12, bx, 20);                      // right leg
    if (legacy) {
      part(front, image, 44, 20, a, 12, bx + 8, 8, true);          // left arm (mirrored)
      part(front, image, 4, 20, 4, 12, bx + 4, 20, true);          // left leg (mirrored)
    } else {
      part(front, image, 36, 52, a, 12, bx + 8, 8);                // left arm
      part(front, image, 20, 52, 4, 12, bx + 4, 20);               // left leg
      part(front, image, 20, 36, 8, 12, bx, 8);                    // jacket
      part(front, image, 44, 36, a, 12, ox, 8);                    // right sleeve
      part(front, image, 52, 52, a, 12, bx + 8, 8);                // left sleeve
      part(front, image, 4, 36, 4, 12, bx, 20);                    // right trouser
      part(front, image, 4, 52, 4, 12, bx + 4, 20);                // left trouser
    }
    part(front, image, 40, 8, 8, 8, bx, 0);                        // hat
    if (!back) return;

    // -- back: the player's right side is on the viewer's right --
    part(back, image, 24, 8, 8, 8, bx, 0);                         // head
    part(back, image, 32, 20, 8, 12, bx, 8);                       // body
    part(back, image, 48 + a, 20, a, 12, bx + 8, 8);               // right arm
    part(back, image, 12, 20, 4, 12, bx + 4, 20);                  // right leg
    if (legacy) {
      part(back, image, 48 + a, 20, a, 12, ox, 8, true);           // left arm (mirrored)
      part(back, image, 12, 20, 4, 12, bx, 20, true);              // left leg (mirrored)
    } else {
      part(back, image, 40 + a, 52, a, 12, ox, 8);                 // left arm
      part(back, image, 28, 52, 4, 12, bx, 20);                    // left leg
      part(back, image, 32, 36, 8, 12, bx, 8);                     // jacket
      part(back, image, 48 + a, 36, a, 12, bx + 8, 8);             // right sleeve
      part(back, image, 56 + a, 52, a, 12, ox, 8);                 // left sleeve
      part(back, image, 12, 36, 4, 12, bx + 4, 20);                // right trouser
      part(back, image, 12, 52, 4, 12, bx, 20);                    // left trouser
    }
    part(back, image, 56, 8, 8, 8, bx, 0);                         // hat
  }

  // Draws on the stage, then calls shown(info), or failed() for a picture that cannot be read.
  function renderSkin(skinUrl, capeUrl, variant, shown, failed) {
    var turn = ++skinTurn;
    Promise.all([loadImage(skinUrl), loadImage(capeUrl)]).then(function (images) {
      if (turn !== skinTurn) return;
      var image = images[0];
      var slim = variant ? variant === "slim" : looksSlim(image);
      drawSkinViews(image, slim, images[1], skinFront, skinBack);
      shown({ slim: slim, hasSkin: !!image, hasCape: !!images[1] });
    }, function () {
      if (turn === skinTurn) failed();
    });
  }

  function skinEvent(what) {
    window.dispatchEvent(new CustomEvent("maestro-skins", { detail: what }));
  }

  function describeSkin(info, offline) {
    var parts = [];
    if (info.hasSkin) parts.push(info.slim ? t("Slim model") : t("Classic model"));
    else if (!offline) parts.push(t("Default skin"));
    if (info.hasCape) parts.push(t("Cape"));
    if (offline) parts.push(t("Offline copy"));
    skinsMeta.textContent = parts.join(" · ");
  }

  function setSkinNote(text) {
    skinsNote.textContent = text || "";
    skinsNote.hidden = !text;
  }

  // The cape being looked at, else the one the account wears.
  function capeShown() {
    return capePreview ? capePreview.image : currentSkin && currentSkin.cape;
  }

  function showCurrentSkin() {
    if (!currentSkin || (!currentSkin.skin && !capeShown())) {
      skinTurn += 1;
      clearCanvas(skinFront);
      clearCanvas(skinBack);
      skinsMeta.textContent = !currentSkin ? "" : currentSkin.offline ? t("Offline") : t("Default skin");
      return;
    }
    renderSkin(currentSkin.skin, capeShown(), currentSkin.variant, function (info) {
      describeSkin(info, currentSkin.offline);
    }, function () {
      setSkinNote(t("That skin image could not be read."));
    });
  }

  function showPendingSkin() {
    renderSkin(pendingSkinUrl, capeShown(), pendingModel, function (info) {
      skinsMeta.textContent = (info.slim ? t("Preview · Slim model · not uploaded yet") : t("Preview · Classic model · not uploaded yet"));
    }, function () {
      setSkinNote(t("That file could not be shown. Choose another one."));
    });
  }

  function showSavedSkin() {
    renderSkin(savedPreview.image, capeShown(), savedPreview.variant, function (info) {
      skinsMeta.textContent = info.slim ? t("Preview · Slim model") : t("Preview · Classic model");
    }, function () {
      setSkinNote(t("That skin image could not be read."));
    });
  }

  // A picked file first, then the saved skin being looked at, then what the account wears.
  function showSkin() {
    if (pendingSkinUrl) showPendingSkin();
    else if (savedPreview) showSavedSkin();
    else showCurrentSkin();
  }

  function setPendingModel(model) {
    pendingModel = model;
    Array.prototype.forEach.call(skinModelButtons, function (button) {
      button.setAttribute("aria-checked", button.getAttribute("data-model") === model ? "true" : "false");
    });
  }

  function clearPending() {
    pendingSkinUrl = null;
    skinPending.hidden = true;
    skinFileLabel.textContent = "";
  }

  function openSkinsPanel() {
    if (!shell.accountUsername) {
      holdStatus(t("Sign in first to see your skin."), "error");
      return;
    }
    measureDockClearance();
    closeSettingsPanel();
    closeVersionMenu();
    shell.closeContentPanel();
    shell.closeAboutPanel();
    skinsPanel.hidden = false;
    skinsWho.textContent = shell.accountUsername;
    clearPending();
    savedPreview = capePreview = null;
    setSkinNote("");
    skinsMeta.textContent = t("Loading your skin…");
    skinTurn += 1;
    clearCanvas(skinFront);
    clearCanvas(skinBack);
    currentSkin = null;
    skinEvent("opened");
    if (!hasBridge()) return;
    bridge.get_skin().then(function (result) {
      if (result && !result.ok && result.error) {
        skinsMeta.textContent = "";
        setSkinNote(result.error);
      }
    });
  }

  function closeSkinsPanel() {
    skinsPanel.hidden = true;
  }

  skinsPanel.addEventListener("click", function (event) {
    event.stopPropagation();
  });

  document.addEventListener("click", function (event) {
    if (!skinsPanel.hidden && !skinsPanel.contains(event.target) && !accountPanel.contains(event.target)) {
      closeSkinsPanel();
    }
  });

  skinChooseButton.addEventListener("click", function () {
    if (!hasBridge()) return;
    var owner = shell.accountUuid;
    bridge.pick_skin_file().then(function (result) {
      if (owner !== shell.accountUuid || !result || result.cancelled) return;
      if (!result.ok) {
        setSkinNote(result.error);
        return;
      }
      setSkinNote("");
      savedPreview = null;
      pendingSkinUrl = result.dataUrl;
      skinEvent("picked");
      skinFileLabel.textContent = result.name;
      skinPending.hidden = false;
      setPendingModel(currentSkin && currentSkin.variant === "slim" ? "slim" : "classic");
      showPendingSkin();
    });
  });

  Array.prototype.forEach.call(skinModelButtons, function (button) {
    button.addEventListener("click", function () {
      setPendingModel(button.getAttribute("data-model"));
      if (pendingSkinUrl) showPendingSkin();
    });
  });

  skinDiscardButton.addEventListener("click", function () {
    clearPending();
    showSkin();
  });

  skinUploadButton.addEventListener("click", function () {
    if (!pendingSkinUrl) return;
    setSkinNote("");
    bridge.upload_skin(pendingModel).then(function (result) {
      if (result && !result.ok && result.error) setSkinNote(result.error);
    });
  });

  window.__maestro.skins = {
    onProfile: function (payload) {
      if (!payload || payload.uuid !== shell.accountUuid) return;
      currentSkin = payload;
      skinsWho.textContent = payload.username;
      setSkinNote(payload.note || "");
      skinEvent("profile");
      if (!pendingSkinUrl && !savedPreview) showSkin(); // else keep showing their preview
    },
    onError: function (text) {
      skinsMeta.textContent = "";
      setSkinNote(text);
    },
    onUploaded: function (payload) {
      if (payload && payload.uuid && payload.uuid !== shell.accountUuid) return; // It was for the account before.
      clearPending();
      savedPreview = null;
      setSkinNote("");
      skinEvent("uploaded");
      skinsMeta.textContent = t("Uploaded. Loading your new skin…");
    },
    onUploadFailed: function (text) {
      setSkinNote(text);
    }
  };

  // What wardrobe.js and capes.js need from here.
  window.MaestroSkins = {
    carriesFiles: carriesFiles,
    note: setSkinNote,
    // Show a saved skin on the stage, or with null whatever was there before.
    preview: function (skin) {
      if (skin) clearPending();
      savedPreview = skin;
      showSkin();
    },
    account: function () { return shell.accountUuid; },
    // Show {image} as the cape on the stage, or with null the one that is worn.
    previewCape: function (cape) {
      capePreview = cape;
      showSkin();
    },
    // The account wears this picture now.
    wearCape: function (image) {
      capePreview = null;
      if (currentSkin) currentSkin.cape = image;
      showSkin();
    },
    drawCape: function (canvas, url) {
      loadImage(url).then(function (image) {
        if (image) clearCanvas(canvas).drawImage(image, 1, 1, 10, 16, 0, 0, canvas.width, canvas.height);
      }, function () {}); // An empty tile; its name still works.
    },
    drawFront: function (canvas, url, variant) {
      loadImage(url).then(function (image) {
        drawSkinViews(image, variant === "slim", null, canvas, null);
      }, function () {}); // An empty tile; its name and buttons still work.
    }
  };

  // What app.js and the other panels use from here.
  shell.clearPending = clearPending;
  shell.closeSkinsPanel = closeSkinsPanel;
  shell.openSkinsPanel = openSkinsPanel;
  shell.skinChooseButton = skinChooseButton;
  shell.skinUploadButton = skinUploadButton;
  shell.skinsPanel = skinsPanel;
})();
