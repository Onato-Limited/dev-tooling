const state = document.getElementById("state");
const said = document.getElementById("said");
let log = "";
let offset = 0;

async function follow() {
  try {
    const query = new URLSearchParams({ log, offset });
    const answer = await fetch(`${location.pathname}/said?${query}`, {
      cache: "no-store",
      signal: AbortSignal.timeout(10000),
    });
    if (!answer.ok) throw new Error(`the inbox answered ${answer.status}`);
    const next = await answer.json();
    const atEnd = innerHeight + scrollY >= document.documentElement.scrollHeight - 50;
    if (next.log !== log) add("h2", next.log);
    for (const entry of next.entries) add("pre", entry);
    ({ log, offset } = next);
    if (atEnd) scrollTo(0, document.documentElement.scrollHeight);
    state.textContent = next.running ? "Running. This page follows it." : "This loop isn't running.";
  } catch (error) {
    state.textContent = `Can't read the loop's log, retrying: ${error.message}`;
  }
  setTimeout(follow, 2000);
}

// As text: a log may hold anything, and this page can approve as the owner.
function add(tag, text) {
  const element = document.createElement(tag);
  element.textContent = text;
  said.append(element);
}

follow();
