// Runs the page's script against a stand-in page, one poll per answer on stdin, and prints what
// it asked for and showed.
const { script, answers } = JSON.parse(require("fs").readFileSync(0, "utf8"));
const did = { shown: [], asked: [], states: [], scrolls: [] };
const state = { set textContent(text) { did.states.push(text); } };
const said = { append: (element) => did.shown.push(element) };
const documentElement = { scrollHeight: 100 };
Object.assign(globalThis, {
  location: { pathname: "/o/r/loop/7" }, innerHeight: 100, scrollY: 0,
  document: {
    getElementById: (id) => ({ state, said })[id],
    createElement: (tag) => ({ tag }), documentElement,
  },
  scrollTo: (x, y) => did.scrolls.push(y),
  setTimeout: (next) => (answers.length ? next() : console.log(JSON.stringify(did))),
  fetch: async (url) => {
    did.asked.push(url);
    const { status = 200, height = 100, ...body } = answers.shift();
    documentElement.scrollHeight = height;
    return { ok: status === 200, status, json: async () => body };
  },
});
(0, eval)(script);
