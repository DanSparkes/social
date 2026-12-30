(function () {
  "use strict";

  function insertMention(textarea, username) {
    var mention = "@" + username + " ";
    var current = textarea.value || "";
    var index = current.indexOf(mention);
    if (index === -1) {
      textarea.value = mention + current;
      index = 0;
    }
    textarea.focus();
    if (typeof textarea.setSelectionRange === "function") {
      var caret = index + mention.length;
      textarea.setSelectionRange(caret, caret);
    }
    if (typeof textarea.scrollIntoView === "function") {
      textarea.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }

  document.addEventListener("click", function (event) {
    var target = event.target;
    if (!target || typeof target.closest !== "function") {
      return;
    }
    var button = target.closest("[data-reply-to]");
    if (!button) {
      return;
    }
    var username = button.getAttribute("data-reply-to");
    if (!username) {
      return;
    }
    var scope = button.closest("[data-thread-id]");
    var textarea = scope
      ? scope.querySelector("[data-reply-input]")
      : document.getElementById("reply-content");
    if (!textarea) {
      return;
    }
    insertMention(textarea, username);
  });
})();
