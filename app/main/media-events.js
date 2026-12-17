const http = require("http");

// Media follows the service, independently of whether the visible settings window exists.
function createMediaEvents({ audio, pip }) {
  /** @type {http.ClientRequest | null} */
  let current = null;
  /** @type {NodeJS.Timeout | undefined} */
  let retry;

  function close() {
    clearTimeout(retry);
    const old = current;
    current = null;
    old?.destroy();
    pip.close();
    audio.close();
  }

  function connect(svc) {
    close();
    const base = "http://127.0.0.1:" + svc.port;
    const req = current = http.get({
      host: "127.0.0.1", port: svc.port, path: "/api/events?media=1",
      headers: { "X-Neos75-Token": svc.token },
    }, res => {
      if (res.statusCode !== 200) return reconnect();
      let buffer = "";
      let revision = -1;
      res.setEncoding("utf8");
      res.on("data", chunk => {
        if (req !== current) return;
        const lines = (buffer + chunk).split("\n");
        buffer = lines.pop() || "";
        for (const line of lines) {
          if (!line.startsWith("data: ")) continue;
          try {
            const state = JSON.parse(line.slice(6));
            if (state.type === "radio") audio.sync({ base, token: svc.token, state });
            if (state.type === "pip" && state.revision >= revision) {
              revision = state.revision;
              pip.sync(svc, state);
            }
          } catch { /* Ignore malformed events. */ }
        }
      });
      res.on("error", reconnect);
      res.on("close", reconnect);
    });
    function reconnect() {
      if (current !== req) return;
      close();
      retry = setTimeout(() => connect(svc), 2000);
    }
    req.on("error", reconnect);
    req.setTimeout(35000, reconnect);
  }

  return { connect, close };
}
module.exports = { createMediaEvents };
