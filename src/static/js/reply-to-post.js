(function () {
  "use strict";

  function insertMention(textarea, username) {
    const mention = "@" + username + " ";
    const current = textarea.value || "";
    let index = current.indexOf(mention);
    if (index === -1) {
      textarea.value = mention + current;
      index = 0;
    }
    textarea.focus();
    if (typeof textarea.setSelectionRange === "function") {
      const caret = index + mention.length;
      textarea.setSelectionRange(caret, caret);
    }
    if (typeof textarea.scrollIntoView === "function") {
      textarea.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }

  document.addEventListener("click", function (event) {
    const target = event.target;
    if (!target || typeof target.closest !== "function") {
      return;
    }
    const button = target.closest("[data-reply-to]");
    if (!button) {
      return;
    }
    const username = button.getAttribute("data-reply-to");
    if (!username) {
      return;
    }
    const scope = button.closest("[data-thread-id]");
    const textarea = scope
      ? scope.querySelector("[data-reply-input]")
      : document.getElementById("reply-content");
    if (!textarea) {
      return;
    }
    insertMention(textarea, username);
  });
})();
