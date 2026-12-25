// The notes editor (ADR-0006, N2a): CodeMirror in place of the text area,
// saving by itself a moment after typing stops. A separate file, never
// inline: the CSP only allows scripts from this site.
//
// CodeMirror sits in a shadow root: there it puts its styles in a
// constructed stylesheet, which the CSP allows; in the page itself it would
// add a <style> element, which the CSP blocks. The design tokens (CSS
// variables) still reach it, so it follows the theme.
//
// Without this script the page is a plain form that still works.

import { EditorState } from "./vendor/codemirror-state.js";
import { EditorView, keymap } from "./vendor/codemirror-view.js";
import {
  defaultKeymap,
  history,
  historyKeymap,
} from "./vendor/codemirror-commands.js";
import {
  HighlightStyle,
  Language,
  defineLanguageFacet,
  syntaxHighlighting,
} from "./vendor/codemirror-language.js";
import { tags } from "./vendor/lezer-highlight.js";
import { GFM, parser } from "./vendor/lezer-markdown.js";
import { autocompletion } from "./vendor/codemirror-autocomplete.js";
import { completeEmbed, embedFeatures, fileFeatures } from "./editor-embeds.js";
import { linkCompletion, linkFeatures } from "./editor-links.js";
import { outlineFeature } from "./editor-outline.js";
import { completeTag, tagFeatures, tagsWritten } from "./editor-tags.js";

const SAVE_AFTER_MS = 1000; // after the last key: not a request per key
const RETRY_AFTER_MS = 5000; // when the server could not be reached

const form = document.getElementById("note-form");
if (form) {
  start(form);
}

function start(form) {
  const textarea = document.getElementById("body");
  const title = document.getElementById("title");
  const status = document.getElementById("save-status");
  const host = document.getElementById("editor");

  let dirty = false; // changed since the last save began
  let saving = null; // the save under way, a Promise
  let timer = null;
  let stopped = false; // after a conflict: never save over it
  // The title a save sends. Kept on leaving the field or Enter, not while
  // typing: a new title rewrites the links to this note elsewhere
  // (ADR-0006), and that should happen once, not for every letter.
  let keptTitle = title.value;
  let savedTags = tagsWritten(textarea.value);

  const show = (text, kind = "") => {
    status.textContent = text; // textContent: never parsed as HTML
    status.dataset.kind = kind;
  };

  // --- the editor ---------------------------------------------------------

  const markdown = new Language(
    defineLanguageFacet(),
    parser.configure(GFM),
    [],
    "markdown",
  );
  const view = new EditorView({
    root: host.attachShadow({ mode: "open" }),
    parent: host.shadowRoot,
    state: EditorState.create({
      doc: textarea.value,
      extensions: [
        history(),
        keymap.of([
          { key: "Mod-s", run: () => (saveNow(), true) },
          { key: "Mod-e", run: () => (leaveTo(readingUrl()), true) },
          ...defaultKeymap,
          ...historyKeymap,
        ]),
        markdown,
        autocompletion({
          override: [
            linkCompletion(form.action.split("/").pop()),
            completeEmbed,
            completeTag,
          ],
          icons: false, // a note, an attachment or a tag: an icon tells nothing
        }),
        linkFeatures(followLink),
        embedFeatures(),
        // In the page's status line: a save would soon overwrite it here.
        fileFeatures((text, kind) =>
          document.dispatchEvent(new CustomEvent("notes:say", { detail: { text, kind } })),
        ),
        tagFeatures(leaveTo),
        outlineFeature(document.getElementById("outline")),
        syntaxHighlighting(markdownStyle()),
        theme(),
        EditorView.lineWrapping,
        EditorView.contentAttributes.of({
          "aria-label": "Tekst, in Markdown",
          spellcheck: "true",
          lang: "nl",
        }),
        EditorView.updateListener.of((update) => {
          if (update.docChanged) {
            // The form stays the one source: a save sends the form.
            textarea.value = update.state.doc.toString();
            changed();
          }
        }),
      ],
    }),
  });
  textarea.hidden = true;
  host.hidden = false;
  document.getElementById("save-button").hidden = true;

  // The title, and the folder (in the menu, joined by form="note-form").
  const keepTitle = () => {
    const typed = title.value.trim();
    if (!typed) {
      title.value = keptTitle; // a note always has a title
    } else if (typed !== keptTitle) {
      keptTitle = typed;
      changed();
    }
  };
  title.addEventListener("blur", keepTitle);
  document.addEventListener("change", (event) => {
    if (event.target.form === form && event.target !== title) {
      changed();
    }
  });
  // Enter keeps the title and goes to the text, instead of sending the
  // form; Escape puts the kept title back.
  title.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      keepTitle();
      view.focus();
    } else if (event.key === "Escape") {
      event.preventDefault();
      title.value = keptTitle;
      view.focus();
    }
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    saveNow();
  });

  // --- saving -------------------------------------------------------------

  function changed() {
    if (stopped) {
      return;
    }
    dirty = true;
    show("Niet opgeslagen");
    clearTimeout(timer);
    timer = setTimeout(saveNow, SAVE_AFTER_MS);
  }

  function saveNow() {
    clearTimeout(timer);
    if (stopped || !dirty) {
      return saving || Promise.resolve(true);
    }
    if (saving) {
      // One save at a time: the next one names the revision this one gets.
      return saving.then(() => saveNow());
    }
    saving = send().finally(() => {
      saving = null;
    });
    return saving;
  }

  async function send() {
    dirty = false; // typing from now on makes it dirty again
    show("Opslaan…");
    const fields = new FormData(form);
    fields.set("title", keptTitle);
    const sentTags = tagsWritten(String(fields.get("body")));
    let response;
    try {
      response = await fetch(form.action, {
        method: "POST",
        body: fields,
        headers: { Accept: "application/json" },
        credentials: "same-origin",
      });
    } catch {
      dirty = true;
      show("Geen verbinding; ik probeer het zo opnieuw.", "error");
      timer = setTimeout(saveNow, RETRY_AFTER_MS);
      return false;
    }
    const answer = await response.json().catch(() => ({}));
    if (response.ok) {
      for (const field of document.querySelectorAll('input[name="revision"]')) {
        field.value = String(answer.revision);
      }
      renameInTree(answer.title, answer.revision);
      // Other tags: the "Tags" beside the tree counts again.
      if (sentTags !== savedTags) {
        savedTags = sentTags;
        document.dispatchEvent(new CustomEvent("notes:tagged"));
      }
      if (Array.isArray(answer.relinked) && answer.relinked.length) {
        document.dispatchEvent(
          new CustomEvent("notes:relinked", { detail: { relinked: answer.relinked } }),
        );
      }
      if (dirty) {
        timer = setTimeout(saveNow, SAVE_AFTER_MS);
        show("Niet opgeslagen");
      } else {
        show("Opgeslagen");
      }
      return true;
    }
    dirty = true;
    if (response.status === 409) {
      stopped = true;
      conflict(answer.error, answer.copy_title);
    } else if (response.status === 400) {
      show(answer.error || "Niet opgeslagen.", "error");
    } else if (response.status === 404) {
      stopped = true;
      show("Deze notitie bestaat niet meer.", "error");
    } else if (response.status === 403) {
      show("Niet opgeslagen: laad de pagina opnieuw (je sessie is verlopen).", "error");
    } else {
      show("Niet opgeslagen: er ging iets mis op de server.", "error");
    }
    return false;
  }

  function renameInTree(name, revision) {
    if (typeof name !== "string") {
      return;
    }
    // The tree, the top bar and the tab show the saved title, as a reload
    // would; the tree's next change starts from this revision.
    const item = document.querySelector('.tree a[aria-current="page"]');
    if (item) {
      item.querySelector(".tree-name").textContent = name;
      item.dataset.name = name;
      item.dataset.revision = String(revision);
    }
    const top = document.querySelector(".topbar-title");
    if (top) {
      top.textContent = name;
    }
    document.title = name;
  }

  // --- a conflict: the user chooses, nothing is thrown away ----------------

  function conflict(message, copyTitle) {
    show("Niet opgeslagen", "error");
    const box = document.createElement("div");
    box.className = "alert alert-warning";
    box.setAttribute("role", "alert");
    const text = document.createElement("div");
    const why = document.createElement("p");
    why.textContent = message || "Deze notitie is intussen gewijzigd.";
    const actions = document.createElement("p");
    actions.className = "actions";
    const keep = button(`Mijn versie bewaren als "${copyTitle}"`, "");
    const load = button("Opgeslagen versie laden", "button-secondary");
    actions.append(keep, load);
    text.append(why, actions);
    box.append(text);
    form.before(box);

    keep.addEventListener("click", async () => {
      keep.disabled = true;
      const copy = new FormData();
      copy.set("csrf_token", form.elements.csrf_token.value);
      copy.set("title", copyTitle);
      copy.set("body", textarea.value);
      copy.set("folder_id", form.elements.folder_id.value);
      const response = await fetch("/notes", {
        method: "POST",
        body: copy,
        headers: { Accept: "application/json" },
        credentials: "same-origin",
      }).catch(() => null);
      const answer = response ? await response.json().catch(() => ({})) : {};
      if (response && response.status === 201 && typeof answer.url === "string") {
        dirty = false;
        location.assign(answer.url);
      } else {
        keep.disabled = false;
        why.textContent = answer.error || "Bewaren lukte niet; probeer het opnieuw.";
      }
    });
    load.addEventListener("click", () => {
      if (confirm("Jouw wijzigingen gaan dan verloren. Doorgaan?")) {
        dirty = false;
        location.reload();
      }
    });
  }

  function button(label, kind) {
    const element = document.createElement("button");
    element.type = "button";
    element.className = kind;
    element.textContent = label;
    return element;
  }

  // The tree asks before it changes this note: then it starts from our revision.
  document.addEventListener("notes:flush", (event) => {
    event.detail.saved = saveNow();
  });

  // --- leaving the page: save first ----------------------------------------

  function readingUrl() {
    return `${form.action}?view=read`;
  }

  // A [[link]]: the server says where it goes; a missing note is made first.
  async function followLink(written) {
    if (!(await saveNow())) {
      return;
    }
    const url = `${form.action}/link?to=${encodeURIComponent(written)}`;
    const answer = await ask(url, { headers: { Accept: "application/json" } });
    if (answer.title !== undefined) {
      const made = new FormData();
      made.set("csrf_token", form.elements.csrf_token.value);
      made.set("title", answer.title);
      made.set("folder_id", answer.folder_id);
      Object.assign(answer, await ask("/notes/new", {
        method: "POST",
        body: made,
        headers: { Accept: "application/json" },
      }));
    }
    if (typeof answer.url === "string" && answer.url.startsWith("/notes/")) {
      location.assign(answer.url);
    } else {
      show(answer.error || "Die link kon ik niet volgen.", "error");
    }
  }

  async function ask(url, options) {
    const response = await fetch(url, { ...options, credentials: "same-origin" })
      .catch(() => null);
    if (!response) {
      return { error: "Geen verbinding. Probeer het opnieuw." };
    }
    const answer = await response.json().catch(() => ({}));
    return response.ok ? answer : { error: answer.error };
  }

  async function leaveTo(url) {
    if (await saveNow()) {
      location.assign(url);
    }
  }

  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[href]");
    if (
      event.defaultPrevented || // the tree's own buttons, inside its links
      !link ||
      !(dirty || saving) ||
      link.origin !== location.origin ||
      event.button !== 0 ||
      event.metaKey ||
      event.ctrlKey ||
      event.shiftKey ||
      event.altKey
    ) {
      return;
    }
    event.preventDefault();
    leaveTo(link.href);
  });
  window.addEventListener("beforeunload", (event) => {
    if (dirty || saving || title.value.trim() !== keptTitle) {
      event.preventDefault(); // the browser asks whether to leave
    }
  });
}

// --- looks: only design tokens, as everywhere (docs/frontend-design.md) ----

function theme() {
  return EditorView.theme({
    // As the reading view: the text on the page, not in a box. The edge
    // shows only on hover, and in the focus colour while typing.
    "&": {
      minHeight: "60vh",
      color: "var(--foreground)",
      backgroundColor: "transparent",
      border: "1px solid transparent",
      borderRadius: "var(--radius-md)",
      fontSize: "var(--text-reading)",
    },
    "&:hover": { borderColor: "var(--border)" },
    "&.cm-focused": {
      outline: "none",
      borderColor: "var(--focus-ring)",
    },
    ".cm-scroller": {
      fontFamily: "var(--font-sans)",
      lineHeight: "var(--line-height-reading)",
    },
    ".cm-content": {
      padding: "var(--space-md) var(--space-lg)",
      caretColor: "var(--foreground)",
      maxWidth: "70ch",
    },
    // CodeMirror's own indent of each line: off, so the text lines up.
    ".cm-line": { padding: "0" },
    ".cm-cursor": { borderLeftColor: "var(--foreground)" },
    // [[Links]]: Ctrl+click (Cmd+click) or Alt+Enter follows one.
    ".cm-wikilink": {
      color: "var(--primary)",
      textDecoration: "underline",
      textUnderlineOffset: "2px",
    },
    // ![[Attachments]]: Ctrl+click (Cmd+click) or Alt+Enter opens one.
    ".cm-embed": {
      color: "var(--primary)",
      textDecoration: "underline dotted",
      textUnderlineOffset: "2px",
    },
    // As in the reading view: set apart from the text around it.
    ".cm-tag": {
      borderRadius: "var(--radius-sm)",
      background: "var(--primary-subtle)",
      color: "var(--primary)",
    },
    // The list after [[ or #, in the theme's colours.
    ".cm-tooltip": {
      color: "var(--foreground)",
      backgroundColor: "var(--surface-elevated)",
      border: "1px solid var(--border)",
      borderRadius: "var(--radius-md)",
      boxShadow: "var(--shadow-md)",
    },
    ".cm-tooltip.cm-tooltip-autocomplete > ul": {
      fontFamily: "var(--font-sans)",
      maxHeight: "16em",
    },
    ".cm-tooltip.cm-tooltip-autocomplete > ul > li": {
      padding: "var(--space-xs) var(--space-sm)",
    },
    ".cm-tooltip-autocomplete ul li[aria-selected]": {
      color: "var(--foreground)",
      backgroundColor: "var(--primary-subtle)",
    },
    ".cm-completionMatchedText": {
      textDecoration: "none",
      fontWeight: "var(--weight-semibold)",
    },
    ".cm-completionDetail": {
      marginLeft: "var(--space-sm)",
      color: "var(--muted)",
      fontStyle: "normal",
    },
  });
}

function markdownStyle() {
  return HighlightStyle.define([
    { tag: tags.heading1, fontSize: "1.6em", fontWeight: "600" },
    { tag: tags.heading2, fontSize: "1.3em", fontWeight: "600" },
    { tag: tags.heading3, fontSize: "1.1em", fontWeight: "600" },
    {
      tag: [tags.heading4, tags.heading5, tags.heading6],
      fontWeight: "600",
    },
    { tag: tags.strong, fontWeight: "700" },
    { tag: tags.emphasis, fontStyle: "italic" },
    { tag: tags.strikethrough, textDecoration: "line-through" },
    { tag: [tags.link, tags.url], color: "var(--primary)" },
    {
      tag: tags.monospace,
      fontFamily: "var(--font-mono)",
      fontSize: "0.875em",
    },
    { tag: tags.quote, color: "var(--foreground-secondary)" },
    // The Markdown marks themselves (#, **, >, -): there, but quiet.
    {
      tag: [tags.processingInstruction, tags.contentSeparator, tags.meta],
      color: "var(--muted)",
    },
  ]);
}
