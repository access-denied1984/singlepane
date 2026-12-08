// Imports singlepane/web/frame.js and prints the type of each helper it exports.
// usage: node page_frame_exports.js <web directory>
"use strict";
const path = require("path");
const { pathToFileURL } = require("url");
import(pathToFileURL(path.join(process.argv[2], "frame.js")).href).then((frame) => {
  const names = ["el", "button", "guard", "notice", "footer", "makePages"];
  console.log(JSON.stringify(Object.fromEntries(names.map((name) => [name, typeof frame[name]]))));
});
