/* The page's words. Everything is written in English where it is used, and that English is also
   its name in i18n/<language>.json. A text a file does not have stays English. What comes out is
   plain text: it goes into the page with textContent or an attribute, never as HTML. */
window.MaestroText = (function () {
  "use strict";
  var ATTRIBUTES = ["aria-label", "title", "placeholder", "alt"];
  var language = /^#[a-z]{2,3}(-[A-Za-z]{2,4})?$/.test(location.hash) ? location.hash.slice(1) : "en"; // app.py puts it there.
  var words = {};

  // Waits for the file on purpose: the other scripts write their texts as soon as they load.
  if (language !== "en") {
    try {
      var request = new XMLHttpRequest();
      request.open("GET", "i18n/" + language + ".json", false);
      request.send();
      words = JSON.parse(request.responseText);
    } catch (error) {
      console.log("[language] " + language + " could not be read: " + error.message);
      language = "en";
    }
  }

  function t(text, values) {
    var own = Object.prototype.hasOwnProperty.call(words, text) ? words[text] : "";
    return (typeof own === "string" && own || text).replace(/\{(\w+)\}/g, function (whole, name) {
      return values && Object.prototype.hasOwnProperty.call(values, name) ? String(values[name]) : whole;
    });
  }

  function translate(root) {
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    var node;
    while ((node = walker.nextNode())) {
      if (/^(SCRIPT|STYLE)$/.test(node.parentNode.nodeName)) continue;
      var text = node.data.trim().replace(/\s+/g, " ");
      if (text && t(text) !== text) node.data = node.data.match(/^\s*/)[0] + t(text) + node.data.match(/\s*$/)[0];
    }
    ATTRIBUTES.forEach(function (name) {
      root.querySelectorAll("[" + name + "]").forEach(function (element) { element.setAttribute(name, t(element.getAttribute(name))); });
    });
    root.querySelectorAll("template").forEach(function (template) { translate(template.content); });
  }

  if (language !== "en") {
    document.documentElement.lang = language;
    translate(document.body);
  }

  return {
    t: t,
    language: language,
    locale: language === "en" ? undefined : language, // for dates; undefined is what Windows uses
    use: function (code) {
      location.hash = code;
      location.reload();
    }
  };
})();
