// The outline next to the editor (ADR-0006, N4a): the headings of the text,
// kept up to date while typing; a click puts the cursor on that heading.
// An address ending in #kop-… ([[Notitie#Kop]]) opens at that heading.
// The headings come from CodeMirror's own Markdown parse, so a "#" in code
// is no heading, as in the reading view.

import { ensureSyntaxTree, syntaxTree } from "./vendor/codemirror-language.js";
import { EditorView, ViewPlugin } from "./vendor/codemirror-view.js";

const UPDATE_AFTER_MS = 300; // after typing stops: not on every key
const HEADING = /^(?:ATXHeading|SetextHeading)([1-6])$/;
const PARSE_MS = 200; // the longest a full parse may take, for 15000 characters

export function outlineFeature(nav) {
  const list = nav.querySelector("ol");
  return ViewPlugin.fromClass(
    class {
      constructor(view) {
        this.timer = null;
        this.positions = [];
        this.onClick = (event) => {
          const button = event.target.closest("button[data-index]");
          if (button) {
            jump(view, this.positions[Number(button.dataset.index)]);
          }
        };
        list.addEventListener("click", this.onClick);
        this.show(view);
        // After the editor is in place: then it can scroll.
        requestAnimationFrame(() => this.openAt(view, decodeURIComponent(location.hash.slice(1))));
      }

      openAt(view, anchor) {
        if (!anchor.startsWith("kop")) {
          return;
        }
        const used = new Set();
        for (const heading of headingsOf(view.state)) {
          const id = unique(anchorOf(heading.text), used);
          if (id === anchor) {
            jump(view, heading.from);
            return;
          }
        }
      }

      update(update) {
        if (update.docChanged) {
          clearTimeout(this.timer);
          this.timer = setTimeout(() => this.show(update.view), UPDATE_AFTER_MS);
        }
      }

      destroy() {
        clearTimeout(this.timer);
        list.removeEventListener("click", this.onClick);
      }

      show(view) {
        const headings = headingsOf(view.state);
        this.positions = headings.map((heading) => heading.from);
        const top = Math.min(...headings.map((heading) => heading.level));
        list.replaceChildren(
          ...headings.map((heading, index) => {
            const item = document.createElement("li");
            item.dataset.depth = String(heading.level - top);
            const button = document.createElement("button");
            button.type = "button";
            button.dataset.index = String(index);
            // textContent: never parsed as HTML.
            button.textContent = heading.text || "(zonder tekst)";
            item.append(button);
            return item;
          }),
        );
        nav.hidden = headings.length < 2; // one heading is no outline
      }
    },
  );
}

function headingsOf(state) {
  const tree = ensureSyntaxTree(state, state.doc.length, PARSE_MS) || syntaxTree(state);
  const headings = [];
  tree.iterate({
    enter(node) {
      const level = HEADING.exec(node.name);
      if (!level) {
        return true;
      }
      const line = state.doc.lineAt(node.from).text;
      headings.push({ level: Number(level[1]), from: node.from, text: plainText(line) });
      return false; // nothing inside a heading is another heading
    },
  });
  return headings;
}

// As markdown.py makes them (anchor_of): "kop" and the words, by dashes;
// the same heading again gets -2, -3, ...
function anchorOf(text) {
  return ["kop", ...(text.toLowerCase().match(/[\p{L}\p{N}_]+/gu) || [])].join("-");
}

function unique(base, used) {
  let anchor = base;
  for (let number = 2; used.has(anchor); number += 1) {
    anchor = `${base}-${number}`;
  }
  used.add(anchor);
  return anchor;
}

// The heading as it reads: without the # marks, *, _ and `.
function plainText(line) {
  const text = line
    .replace(/^\s{0,3}#{1,6}(?:\s+|$)/, "")
    .replace(/\s+#+\s*$/, "")
    .replace(/\[\[([^[\]|\n]*)\|([^[\]\n]*)\]\]/g, "$2")
    .replace(/\[\[([^[\]\n]*)\]\]/g, "$1")
    .replace(/[*_`]/g, "")
    .trim();
  return text;
}

function jump(view, pos) {
  if (pos === undefined) {
    return;
  }
  view.dispatch({
    selection: { anchor: pos },
    effects: EditorView.scrollIntoView(pos, { y: "start", yMargin: belowTopBar() }),
  });
  view.focus();
}

// The page scrolls under the top bar: a heading jumped to goes below it.
function belowTopBar() {
  const style = getComputedStyle(document.documentElement);
  return (parseFloat(style.getPropertyValue("--topbar-height")) || 0) + 16;
}
