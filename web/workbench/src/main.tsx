import { StrictMode } from "react";
import { createRoot } from "react-dom/client";

import { App } from "./App";
import { startI18n } from "./i18n";
import "./styles.css";

// Translation is loaded before the first render, so no screen ever paints in a language the user
// did not ask for and then swap - which, in a right-to-left locale, means the whole layout
// jumping once the dictionary arrives.

const element = document.getElementById("root");
if (element === null) {
  throw new Error("the page has no #root element to mount into");
}

void startI18n().then(() => {
  createRoot(element).render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
});
