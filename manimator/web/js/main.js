import { html, render } from "./lib.js";
import { App } from "./app.js";
import { boot } from "./store.js";
import { finishEmailLink, showFlash } from "./account.js";
import { openLinkedProject } from "./home.js";
import { centerButtons } from "./ui.js";

const root = document.getElementById("app");
// Phones see style.css's "not made for mobile" screen, so the app isn't started behind it (same query as there),
// except on the links that finish something for an account, such as resetting a password or paying: AccountLink.js
// marks those before the page is drawn, and there the app starts so they can finish.
const PHONE = "(hover: none) and (pointer: coarse) and (max-width: 700px), (hover: none) and (pointer: coarse) and (max-height: 500px)";
const accountLink = document.documentElement.classList.contains("account-link");

// Checked again whenever the screen changes, so a tablet that loads in a narrow split view starts once it grows.
const phone = matchMedia(PHONE);
let started = false;

function start() {
  if (started || (phone.matches && !accountLink)) return;
  started = true;
  phone.removeEventListener("change", start);
  boot()
    .then(() => {
      centerButtons();
      render(html`<${App} />`, root);
      showFlash();
      finishEmailLink();
      openLinkedProject();
    })
    .catch((err) => {
      root.innerHTML = "";
      const box = document.createElement("div");
      box.className = "boot";
      box.textContent = `Manimator couldn't start: ${err.message}`;
      root.appendChild(box);
    });
}

phone.addEventListener("change", start);
start();
