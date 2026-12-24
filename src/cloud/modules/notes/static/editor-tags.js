// #Tags in the editor (ADR-0006, N4c-2): a tag looks like one; after # a
// list of the tags one has; Ctrl+click (Cmd+click on a Mac) or Alt+Enter
// opens the notes with that tag.
//
// What a tag is, the server decides (tags.py, markdown.py); this follows
// it closely: # at the start of a word, letters, digits, _ - and /, at
// least one letter; not in code, a heading or a link. The tags to pick from
// come from the "Tags" section beside the tree, read again each time.

import { syntaxTree } from "./vendor/codemirror-language.js";
import {
  Decoration,
  EditorView,
  ViewPlugin,
  keymap,
} from "./vendor/codemirror-view.js";

// Group 1: what comes before (the start of a word); group 2: the tag.
const PART = "[\\p{L}\\p{M}\\p{N}_-]{1,100}";
const TAG = new RegExp(
  `(^|[\\s(\\[*_~"'])#(${PART}(?:/${PART}){0,20})(?![\\p{L}\\p{M}\\p{N}_-]|/[\\p{L}\\p{M}\\p{N}_-])`,
  "gu",
);
const LETTER = /\p{L}/u;
const MAX_TAG_LENGTH = 100;
const TYPING = /(?:^|[\s(\[*_~"'])#[\p{L}\p{M}\p{N}_/-]*$/u;
// Where a # is text, as in the reading view.
const NO_TAGS = /^(?:InlineCode|FencedCode|CodeBlock|CodeText|ATXHeading\d|SetextHeading\d|Link|Image|URL|Autolink|HTMLBlock|CommentBlock)$/;

// `open(url)`: go there, after saving.
export function tagFeatures(open) {
  const openAt = (view, pos) => {
    const tag = tagAt(view.state, pos);
    if (tag === null) {
      return false;
    }
    open(`/notes?tag=${encodeURIComponent(tag.toLowerCase())}`);
    return true;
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

// The tags written in a text, roughly: to tell whether a save changed them.
export function tagsWritten(text) {
  const found = new Set();
  for (const match of text.matchAll(TAG)) {
    found.add(match[2].toLowerCase());
  }
  return [...found].sort().join("\n");
}

// --- which # is a tag -----------------------------------------------------

function* tagsOnLine(state, line) {
  for (const match of line.text.matchAll(TAG)) {
    const tag = match[2];
    const from = line.from + match.index + match[1].length; // at the #
    if (tag.length <= MAX_TAG_LENGTH && LETTER.test(tag) && !inNoTagPlace(state, from)) {
      yield { from, to: from + 1 + tag.length, tag };
    }
  }
}

function inNoTagPlace(state, pos) {
  for (let node = syntaxTree(state).resolveInner(pos, 1); node; node = node.parent) {
    if (NO_TAGS.test(node.name)) {
      return true;
    }
  }
  return false;
}

function tagAt(state, pos) {
  for (const found of tagsOnLine(state, state.doc.lineAt(pos))) {
    if (found.from <= pos && pos <= found.to) {
      return found.tag;
    }
  }
  return null;
}

// --- a tag looks like one ---------------------------------------------------

const mark = Decoration.mark({ class: "cm-tag" });

// Again on every change, for what is on screen only: a ``` far above can
// make a tag code, so only marking the changed lines would not do.
const highlight = ViewPlugin.fromClass(
  class {
    constructor(view) {
      this.decorations = marks(view);
    }

    update(update) {
      const parsed = syntaxTree(update.state) !== syntaxTree(update.startState);
      if (update.docChanged || update.viewportChanged || parsed) {
        this.decorations = marks(update.view);
      }
    }
  },
  { decorations: (plugin) => plugin.decorations },
);

function marks(view) {
  const ranges = [];
  for (const { from, to } of view.visibleRanges) {
    for (let pos = from; pos <= to;) {
      const line = view.state.doc.lineAt(pos);
      for (const found of tagsOnLine(view.state, line)) {
        ranges.push(mark.range(found.from, found.to));
      }
      pos = line.to + 1;
    }
  }
  return Decoration.set(ranges);
}

// --- completing # -----------------------------------------------------------

export function completeTag(context) {
  const typed = context.matchBefore(TYPING);
  if (!typed) {
    return null;
  }
  const hash = typed.text.lastIndexOf("#");
  // A lone # is often a heading being typed: the list waits for a letter.
  if (hash === typed.text.length - 1 && !context.explicit) {
    return null;
  }
  const at = typed.from + hash;
  if (inNoTagPlace(context.state, at)) {
    return null;
  }
  const options = [];
  for (const name of document.querySelectorAll("nav.tag-section .tag-name")) {
    const tag = name.textContent.replace(/^#/, "");
    options.push({ label: tag, type: "text" });
  }
  return { from: at + 1, options, validFor: /^[\p{L}\p{M}\p{N}_/-]*$/u };
}
