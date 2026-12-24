// The graph of one's notes (ADR-0006, N6d): points for notes, lines for the
// [[links]] between them, laid out by a small force simulation of our own
// (no library): points push each other away, a link pulls its two together,
// and everything is drawn gently towards the middle.
//
// Drag the background to move, scroll to zoom, drag a point to move it, and
// click one to open its note (Ctrl or Cmd: in a new tab). The data comes
// from the page (type="application/json", never run); titles are drawn as
// text on the canvas, never parsed as HTML.
//
// Colours are design tokens: the CSS sets them on the canvas as colours the
// browser computes (light or dark), and this reads them back.

const canvas = document.getElementById("graph");
const source = document.getElementById("graph-data");
if (canvas && source) {
  start(canvas, JSON.parse(source.textContent));
}

const REPULSION = 900; // how hard two points push each other away
const LINK_LENGTH = 60; // where a link neither pulls nor pushes
const SPRING = 0.04;
const GRAVITY = 0.01; // towards the middle: unlinked notes stay near
const DAMPING = 0.6;
const COOLING = 0.985; // each step a little calmer, until it stops
const STOP_AT = 0.005;
const CLICK_DISTANCE = 4; // pixels: more is a drag, not a click
const LABELS_FROM_SCALE = 0.9; // zoomed out further: only some names

function start(canvas, data) {
  const nodes = data.nodes.map((node, index) => ({
    id: node.id,
    title: node.title,
    // A sunflower: spread out from the start, no two on one spot.
    x: Math.cos(index * 2.4) * Math.sqrt(index + 1) * 20,
    y: Math.sin(index * 2.4) * Math.sqrt(index + 1) * 20,
    vx: 0,
    vy: 0,
    neighbours: new Set(),
  }));
  const links = [];
  for (const [from, to] of data.links) {
    const a = nodes[from];
    const b = nodes[to];
    if (a && b && a !== b) {
      links.push([a, b]);
      a.neighbours.add(b);
      b.neighbours.add(a);
    }
  }
  const current = data.current === null ? null : nodes[data.current] || null;
  for (const node of nodes) {
    node.radius = 4 + Math.sqrt(node.neighbours.size) * 1.5;
  }

  const context = canvas.getContext("2d");
  const view = { x: 0, y: 0, scale: 1 }; // the world point in the middle
  let fitting = true; // until the user moves or zooms: keep it all in view
  let heat = 1;
  let running = false;
  let hovered = null;
  let colours = readColours(canvas);

  canvas.hidden = false;
  document.getElementById("graph-help").hidden = false;

  // --- the simulation -----------------------------------------------------

  function step() {
    for (let i = 0; i < nodes.length; i++) {
      const a = nodes[i];
      for (let j = i + 1; j < nodes.length; j++) {
        const b = nodes[j];
        const dx = a.x - b.x;
        const dy = a.y - b.y;
        const squared = Math.max(dx * dx + dy * dy, 1);
        const force = (REPULSION * heat) / squared;
        const distance = Math.sqrt(squared);
        const fx = (dx / distance) * force;
        const fy = (dy / distance) * force;
        a.vx += fx;
        a.vy += fy;
        b.vx -= fx;
        b.vy -= fy;
      }
    }
    for (const [a, b] of links) {
      const dx = b.x - a.x;
      const dy = b.y - a.y;
      const distance = Math.max(Math.sqrt(dx * dx + dy * dy), 1);
      const force = (distance - LINK_LENGTH) * SPRING * heat;
      const fx = (dx / distance) * force;
      const fy = (dy / distance) * force;
      a.vx += fx;
      a.vy += fy;
      b.vx -= fx;
      b.vy -= fy;
    }
    for (const node of nodes) {
      node.vx -= node.x * GRAVITY * heat;
      node.vy -= node.y * GRAVITY * heat;
      if (node === dragged) {
        node.vx = node.vy = 0;
        continue;
      }
      node.vx *= DAMPING;
      node.vy *= DAMPING;
      node.x += node.vx;
      node.y += node.vy;
    }
    heat *= COOLING;
  }

  function run() {
    if (running) {
      return;
    }
    running = true;
    const frame = () => {
      step();
      if (fitting) {
        fit();
      }
      draw();
      if (heat > STOP_AT) {
        requestAnimationFrame(frame);
      } else {
        running = false;
      }
    };
    requestAnimationFrame(frame);
  }

  function warm(to) {
    heat = Math.max(heat, to);
    run();
  }

  // --- drawing ------------------------------------------------------------

  function size() {
    const ratio = window.devicePixelRatio || 1;
    canvas.width = Math.round(canvas.clientWidth * ratio);
    canvas.height = Math.round(canvas.clientHeight * ratio);
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
  }

  function fit() {
    if (!nodes.length) {
      return;
    }
    let left = Infinity;
    let right = -Infinity;
    let top = Infinity;
    let bottom = -Infinity;
    for (const node of nodes) {
      left = Math.min(left, node.x);
      right = Math.max(right, node.x);
      top = Math.min(top, node.y);
      bottom = Math.max(bottom, node.y);
    }
    const margin = 40;
    const width = Math.max(right - left, 1);
    const height = Math.max(bottom - top, 1);
    view.x = (left + right) / 2;
    view.y = (top + bottom) / 2;
    view.scale = Math.min(
      2,
      (canvas.clientWidth - margin * 2) / width,
      (canvas.clientHeight - margin * 2) / height,
    );
  }

  const toScreen = (node) => [
    (node.x - view.x) * view.scale + canvas.clientWidth / 2,
    (node.y - view.y) * view.scale + canvas.clientHeight / 2,
  ];

  const toWorld = (x, y) => [
    (x - canvas.clientWidth / 2) / view.scale + view.x,
    (y - canvas.clientHeight / 2) / view.scale + view.y,
  ];

  function draw() {
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    context.clearRect(0, 0, width, height);
    const focus = hovered || current;
    context.lineWidth = 1;
    for (const [a, b] of links) {
      const near = focus && (a === focus || b === focus);
      context.strokeStyle = near ? colours.accent : colours.line;
      const [ax, ay] = toScreen(a);
      const [bx, by] = toScreen(b);
      context.beginPath();
      context.moveTo(ax, ay);
      context.lineTo(bx, by);
      context.stroke();
    }
    for (const node of nodes) {
      const [x, y] = toScreen(node);
      const near = focus && (node === focus || focus.neighbours.has(node));
      context.fillStyle = node === focus || node === current ? colours.accent : colours.node;
      context.globalAlpha = focus && !near ? 0.45 : 1;
      context.beginPath();
      context.arc(x, y, node.radius * Math.min(view.scale, 1.5), 0, Math.PI * 2);
      context.fill();
    }
    context.globalAlpha = 1;
    context.fillStyle = colours.text;
    context.font = `12px ${colours.font}`;
    context.textAlign = "center";
    context.textBaseline = "top";
    for (const node of nodes) {
      const near = focus && (node === focus || focus.neighbours.has(node));
      if (view.scale < LABELS_FROM_SCALE && !near && node !== current) {
        continue;
      }
      const [x, y] = toScreen(node);
      if (x < -100 || x > width + 100 || y < -20 || y > height + 20) {
        continue;
      }
      context.fillText(node.title, x, y + node.radius * Math.min(view.scale, 1.5) + 3);
    }
  }

  // --- the mouse, a pen or a finger ----------------------------------------

  let dragged = null;
  let pressed = null; // where the pointer went down, and what was there

  function nodeAt(x, y) {
    const [wx, wy] = toWorld(x, y);
    let best = null;
    let bestDistance = Infinity;
    for (const node of nodes) {
      const distance = Math.hypot(node.x - wx, node.y - wy);
      const reach = node.radius + 4 / view.scale;
      if (distance <= reach && distance < bestDistance) {
        best = node;
        bestDistance = distance;
      }
    }
    return best;
  }

  const point = (event) => {
    const box = canvas.getBoundingClientRect();
    return [event.clientX - box.left, event.clientY - box.top];
  };

  canvas.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) {
      return;
    }
    const [x, y] = point(event);
    const node = nodeAt(x, y);
    pressed = { x, y, node, view: { ...view }, moved: false };
    canvas.setPointerCapture(event.pointerId);
    if (node) {
      dragged = node;
    }
  });

  canvas.addEventListener("pointermove", (event) => {
    const [x, y] = point(event);
    if (!pressed) {
      const node = nodeAt(x, y);
      if (node !== hovered) {
        hovered = node;
        canvas.style.cursor = node ? "pointer" : "";
        draw();
      }
      return;
    }
    if (Math.hypot(x - pressed.x, y - pressed.y) > CLICK_DISTANCE) {
      pressed.moved = true;
    }
    if (!pressed.moved) {
      return;
    }
    fitting = false;
    if (dragged) {
      [dragged.x, dragged.y] = toWorld(x, y);
      warm(0.3);
    } else {
      view.x = pressed.view.x - (x - pressed.x) / view.scale;
      view.y = pressed.view.y - (y - pressed.y) / view.scale;
    }
    draw();
  });

  canvas.addEventListener("pointerup", (event) => {
    if (!pressed) {
      return;
    }
    const { node, moved } = pressed;
    pressed = null;
    dragged = null;
    if (node && !moved) {
      const url = `/notes/${encodeURIComponent(node.id)}`;
      if (event.ctrlKey || event.metaKey) {
        window.open(url, "_blank", "noopener");
      } else {
        location.assign(url);
      }
    }
  });

  canvas.addEventListener("pointercancel", () => {
    pressed = null;
    dragged = null;
  });

  canvas.addEventListener(
    "wheel",
    (event) => {
      event.preventDefault(); // zoom the graph, not scroll the page
      fitting = false;
      const [x, y] = point(event);
      const [wx, wy] = toWorld(x, y);
      const factor = Math.exp(-event.deltaY * 0.0015);
      view.scale = Math.min(8, Math.max(0.05, view.scale * factor));
      // The point under the pointer stays under it.
      const [ax, ay] = toWorld(x, y);
      view.x += wx - ax;
      view.y += wy - ay;
      draw();
    },
    { passive: false },
  );

  // --- the page around it ---------------------------------------------------

  new ResizeObserver(() => {
    size();
    if (fitting) {
      fit();
    }
    draw();
  }).observe(canvas);
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    colours = readColours(canvas);
    draw();
  });

  size();
  run();
}

// The tokens, as the browser computed them for the canvas (graph CSS).
function readColours(canvas) {
  const style = getComputedStyle(canvas);
  return {
    text: style.color,
    accent: style.caretColor,
    node: style.columnRuleColor,
    line: style.textDecorationColor,
    font: style.fontFamily,
  };
}
