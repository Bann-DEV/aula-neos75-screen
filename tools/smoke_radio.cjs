// Use actual media progress, not HTTP status or a playlist header, to count a pass.
const { app, BrowserWindow } = require("electron");
const fs = require("node:fs");
const path = require("node:path");
const { setTimeout: sleep } = require("node:timers/promises");
const { createRadioAudioController } = require("../app/main/radio-audio");
const file = process.argv[2];
const duration = Number(process.argv[3]);
app.setPath("userData", path.dirname(file));
app.commandLine.appendSwitch("mute-audio");
app.dock?.hide();
const jobs = JSON.parse(fs.readFileSync(file, "utf8"));
let failed = 0;
const report = (...args) => fs.appendFileSync(file + ".log", args.join(" ") + "\n");

async function check(job) {
  const controller = createRadioAudioController({ BrowserWindow });
  try {
    let win;
    app.once("browser-window-created", (_, created) => { win = created; });
    controller.sync(job);
    for (let n = 0; n < (18 + duration) * 4; ++n) {
      await sleep(250);
      const state = await win.webContents.executeJavaScript(`(() => {
        const audio = document.querySelector("audio");
        if (!audio || audio.paused || audio.readyState < 2) return 0;
        let seconds = 0;
        for (let i = 0; i < audio.played.length; ++i) seconds += audio.played.end(i) - audio.played.start(i);
        return seconds;
      })()`);
      if (state >= duration) {
        report("PASS", job.label, state.toFixed(2), "seconds");
        return;
      }
    }
    report("FAIL", job.label, "no sustained playback");
    failed++;
  } finally {
    controller.close();
  }
}

app.on("window-all-closed", () => {});
app.whenReady().then(async () => {
  const count = jobs.length;
  async function worker() {
    while (jobs.length) await check(jobs.shift());
  }
  await Promise.all(Array.from({ length: 4 }, worker));
  report("Radio:", count - failed, "/", count);
  app.exit(failed ? 1 : 0);
}).catch(err => { report(err.message); app.exit(1); });
