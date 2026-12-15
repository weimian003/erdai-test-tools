const fs = require("node:fs");
const path = require("node:path");
const root = path.resolve(__dirname, "..");
const destination = path.join(root, "web/vendor");
const resources = {
  "@xterm/xterm": { "lib/xterm.js": "xterm.js", "css/xterm.css": "xterm.css", "LICENSE": "XTERM-LICENSE.txt" },
  "@xterm/addon-fit": { "lib/addon-fit.js": "addon-fit.js", "LICENSE": "XTERM-FIT-LICENSE.txt" },
};
const dependencies = require(path.join(root, "package.json")).devDependencies;
for (const [name, files] of Object.entries(resources)) {
  const directory = path.join(root, "node_modules", name);
  const version = JSON.parse(fs.readFileSync(path.join(directory, "package.json"), "utf8")).version;
  if (version !== dependencies[name]) throw new Error(`Unexpected ${name} version: ${version}`);
  for (const [source, target] of Object.entries(files)) fs.copyFileSync(path.join(directory, source), path.join(destination, target));
  console.log(`Vendored ${name} ${version} with license`);
}
