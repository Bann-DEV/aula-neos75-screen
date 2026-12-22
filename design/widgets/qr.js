// Load qrcode-generator before this script. Keep a four-module quiet zone on each side.
function widgetQRCode(canvas, text, minCell = 3) {
  const ctx = canvas.getContext("2d");
  const { width, height } = canvas;
  ctx.fillStyle = "#fff";
  ctx.fillRect(0, 0, width, height);
  qrcode.stringToBytes = qrcode.stringToBytesFuncs["UTF-8"];
  if (new TextEncoder().encode(text).length > 2953) return false;
  const code = qrcode(0, "L");
  code.addData(text, "Byte");
  code.make();
  const n = code.getModuleCount();
  const cell = Math.floor(Math.min(width, height) / (n + 8));
  if (cell < minCell) return false;
  const x = Math.floor((width - cell * n) / 2), y = Math.floor((height - cell * n) / 2);
  ctx.fillStyle = "#0e1015";
  for (let r = 0; r < n; r++) {
    for (let c = 0; c < n; c++) {
      if (code.isDark(r, c)) ctx.fillRect(x + c * cell, y + r * cell, cell, cell);
    }
  }
  return true;
}
