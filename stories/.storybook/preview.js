// Every story answers the page's calls from fixtures (MSW); a call with no handler is an error, never a request to a daemon.
import { initialize, mswLoader } from "msw-storybook-addon";
import { loadStrings } from "../../singlepane/web/strings.js";

initialize({ onUnhandledRequest: "error", serviceWorker: { url: "./mockServiceWorker.js" } });

// The vendored Ionic, the page's style sheets and the theme, served from `singlepane/web` as the page loads them.
const once = (make) => { const node = make(); document.head.append(node); return node; };
for (const href of ["vendor/css/ionic.bundle.css", "vendor/css/dark.class.css", "style.css"]) {
  once(() => Object.assign(document.createElement("link"), { rel: "stylesheet", href }));
}
once(() => Object.assign(document.createElement("script"), { type: "module", src: "vendor/ionic/ionic.esm.js" }));

export default {
  loaders: [mswLoader, () => loadStrings("en")],
};
