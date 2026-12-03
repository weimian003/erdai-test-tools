const { chromium } = require("playwright");
const fs = require("node:fs");
const path = require("node:path");

(async () => {
  const root = path.resolve(__dirname, "..");
  fs.mkdirSync(path.join(root, "assets"), { recursive: true });
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1024, height: 1024 } });
    await page.setContent(`<style>
      *{box-sizing:border-box}body{margin:0;background:transparent}
      #icon{position:relative;width:1024px;height:1024px}
      .tile{position:absolute;inset:80px;border-radius:192px;background:#16805c}
      .route{position:absolute;left:236px;top:168px;width:588px;height:588px;color:#fff}
      .route svg{width:100%;height:100%;fill:#fff;stroke-width:1.3}
      .badge{position:absolute;left:164px;bottom:152px;width:244px;height:244px;border:20px solid #f4f7f5;border-radius:50%;background:#4278b9;display:grid;place-items:center;color:#fff}
      .badge svg{width:168px;height:168px;stroke-width:3.1}
    </style><div id="icon"><div class="tile"></div><div class="route"><i data-lucide="navigation"></i></div><div class="badge"><i data-lucide="check"></i></div></div>`);
    await page.addScriptTag({ path: path.join(root, "web/vendor/lucide.js") });
    await page.evaluate(() => lucide.createIcons());
    await page.locator("#icon").screenshot({ path: path.join(root, "assets/app-icon.png"), omitBackground: true });
    console.log("Created assets/app-icon.png from the existing Lucide navigation and check marks");
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exitCode = 1; });
