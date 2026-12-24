// ![[Attachments]] in the editor (ADR-0006, N5b): after ![[ a list of this
// note's attachments; one looks like a link; Ctrl+click (Cmd+click on a Mac)
// or Alt+Enter opens it in a new tab. The reading view shows an image in
// place (markdown.py); the editor shows the name only, so that typing never
// fetches files.
//
// The attachments come from the list under the note (note_page.html), read
// again each time; their names are text, never parsed as HTML.

import {
  Decoration,
  EditorView,
  MatchDecorator,
  ViewPlugin,
  keymap,
} from "./vendor/codemirror-view.js";

// As the server reads one (markdown.py): a [[link]] with "!" in front.
const EMBED = /!\[\[([^[\]|\n]{1,1000})(?:\|[^[\]\n]{0,1000})?\]\]/g;
const TYPING = /!\[\[[^[\]|\n]*$/;

// What ![[ offers: a source for the editor's single autocompletion.
export function completeEmbed(context) {
  const typed = context.matchBefore(TYPING);
  if (!typed) {
    return null;
  }
  const closed = context.state.sliceDoc(context.pos, context.pos + 2) === "]]";
  const options = attachments().map((item) => ({
    label: item.name,
    detail: item.image ? "afbeelding" : "bestand",
    type: "text",
    apply: closed ? item.name : `${item.name}]]`,
  }));
  return { from: typed.from + 3, options, validFor: /^[^[\]|\n]*$/ };
}

export function embedFeatures() {
  const openAt = (view, pos) => {
    const name = embedAt(view.state, pos);
    if (name === null) {
      return false;
    }
    const found = attachments().find(
      (item) => item.name.toLowerCase() === name.trim().toLowerCase(),
    );
    if (found) {
      // noopener: the new tab gets no handle on this page.
      window.open(found.url, "_blank", "noopener");
    }
    return true; // a missing one does nothing, but is not a [[link]] either
  };
  return [
    keymap.of([
      { key: "Alt-Enter", run: (view) => openAt(view, view.state.selection.main.head) },
    ]),
    highlight,
    EditorView.domEventHandlers({
      mousedown(event, view) {
        if (event.button !== 0 || !(event.ctrlKey || event.metaKey)) {
          return false;
        }
        const pos = view.posAtCoords({ x: event.clientX, y: event.clientY });
        if (pos === null || !openAt(view, pos)) {
          return false;
        }
        event.preventDefault();
        return true;
      },
    }),
  ];
}

// The name between ![[ and ]] (without |text) of the embed at `pos`, or null.
function embedAt(state, pos) {
  const line = state.doc.lineAt(pos);
  for (const found of line.text.matchAll(EMBED)) {
    const start = line.from + found.index;
    if (start <= pos && pos <= start + found[0].length) {
      return found[1];
    }
  }
  return null;
}

function attachments() {
  const found = [];
  for (const link of document.querySelectorAll(".attachments a[data-name]")) {
    // Only this note's own files: a link elsewhere is never opened.
    const url = new URL(link.href, location.href);
    if (url.origin !== location.origin || !url.pathname.startsWith("/notes/")) {
      continue;
    }
    found.push({
      name: link.dataset.name,
      image: link.dataset.image === "true",
      url: url.pathname,
    });
  }
  return found;
}

// --- an embed looks like a link -------------------------------------------

const mark = Decoration.mark({ class: "cm-embed" });
const decorator = new MatchDecorator({ regexp: EMBED, decoration: () => mark });
const highlight = ViewPlugin.fromClass(
  class {
    constructor(view) {
      this.decorations = decorator.createDeco(view);
    }

    update(update) {
      this.decorations = decorator.updateDeco(update, this.decorations);
    }
  },
  { decorations: (plugin) => plugin.decorations },
);
