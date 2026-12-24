// [[Links]] in the editor (ADR-0006, N3b): after [[ a list of one's notes
// to pick from; a link looks like one; Ctrl+click (Cmd+click on a Mac) or
// Alt+Enter follows it. Which note a link names, the server decides
// (GET /notes/<id>/link), so that rule exists in one place only.
//
// The notes to pick from come from the tree on the page, read again each
// time: after a change in the tree the list is up to date.

import {
  Decoration,
  EditorView,
  MatchDecorator,
  ViewPlugin,
  keymap,
} from "./vendor/codemirror-view.js";

// As the server reads a link (links.py): one line, no brackets, and not
// after "!", which makes it an attachment (editor-embeds.js).
const LINK = /(?<!!)\[\[([^[\]|\n]{1,1000})(?:\|[^[\]\n]{0,1000})?\]\]/g;
const TYPING = /(?<!!)\[\[[^[\]|\n]*$/;

// What [[ offers: one source for the editor's single autocompletion, with
// the one for #tags (a second autocompletion() would clash).
export function linkCompletion(currentNote) {
  return (context) => complete(context, currentNote);
}

// `follow(written)`: go where the link between [[ and ]] goes.
export function linkFeatures(follow) {
  const followAt = (view, pos) => {
    const written = linkAt(view.state, pos);
    if (written === null) {
      return false;
    }
    follow(written);
    return true;
  };
  return [
    keymap.of([
      { key: "Alt-Enter", run: (view) => followAt(view, view.state.selection.main.head) },
    ]),
    highlight,
    EditorView.domEventHandlers({
      mousedown(event, view) {
        if (event.button !== 0 || !(event.ctrlKey || event.metaKey)) {
          return false;
        }
        const pos = view.posAtCoords({ x: event.clientX, y: event.clientY });
        if (pos === null || !followAt(view, pos)) {
          return false;
        }
        event.preventDefault();
        return true;
      },
    }),
  ];
}

// The text between [[ and ]] (without |alias) of the link at `pos`, or null.
function linkAt(state, pos) {
  const line = state.doc.lineAt(pos);
  for (const found of line.text.matchAll(LINK)) {
    const start = line.from + found.index;
    if (start <= pos && pos <= start + found[0].length) {
      return found[1];
    }
  }
  return null;
}

// --- completing [[ ----------------------------------------------------------

function complete(context, currentNote) {
  const typed = context.matchBefore(TYPING);
  if (!typed) {
    return null;
  }
  const closed = context.state.sliceDoc(context.pos, context.pos + 2) === "]]";
  const notes = notesInTree();
  const here = notes.find((note) => note.id === currentNote);
  const titles = new Map();
  for (const note of notes) {
    const key = note.title.toLowerCase();
    titles.set(key, (titles.get(key) || 0) + 1);
  }
  const options = [];
  for (const note of notes) {
    if (note.id === currentNote) {
      continue;
    }
    // The title alone when the server would find this note by it, as
    // links.py does: in the same folder, or the only one of that title.
    const byTitle = (here && note.folder === here.folder)
      || titles.get(note.title.toLowerCase()) === 1;
    const text = byTitle ? note.title : [...note.folders, note.title].join("/");
    options.push({
      label: text,
      detail: byTitle && note.folders.length ? note.folders.join(" / ") : undefined,
      type: "text",
      apply: closed ? text : `${text}]]`,
    });
  }
  return { from: typed.from + 2, options, validFor: /^[^[\]|\n]*$/ };
}

function notesInTree() {
  const notes = [];
  for (const item of document.querySelectorAll('nav.tree a.tree-item[data-kind="note"]')) {
    const folders = [];
    let folder = "";
    for (let at = item.closest("details"); at; at = at.parentElement.closest("details")) {
      const summary = at.querySelector(":scope > summary");
      folders.unshift(summary.dataset.name);
      folder ||= summary.dataset.id;
    }
    notes.push({ id: item.dataset.id, title: item.dataset.name, folder, folders });
  }
  return notes;
}

// --- a link looks like one ------------------------------------------------

const mark = Decoration.mark({ class: "cm-wikilink" });
const decorator = new MatchDecorator({ regexp: LINK, decoration: () => mark });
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
