// Offline Ed25519 release key. Never send the private key to a build worker or put it in dist.
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const crypto = require("node:crypto");
const home = require("node:os").homedir();
const secret = process.env.NEOS75_SIGNING_KEY || path.join(home, ".config/neos75screen/signing/update.pem");
const pin = path.resolve(__dirname, "../app/shell/release.pub");
const pem = key => crypto.createPublicKey(key).export({ type: "spki", format: "pem" });
const [command, file] = process.argv.slice(2);
if (command === "init") {
  if (fs.existsSync(pin)) throw Error("已有发布公钥，拒绝覆盖");
  fs.mkdirSync(path.dirname(secret), { recursive: true, mode: 0o700 });
  const { privateKey } = crypto.generateKeyPairSync("ed25519");
  fs.writeFileSync(secret, privateKey.export({ type: "pkcs8", format: "pem" }), { flag: "wx", mode: 0o600 });
  fs.writeFileSync(pin, pem(privateKey), { flag: "wx" });
} else if (command === "verify") {
  const { payload, signature } = JSON.parse(fs.readFileSync(file, "utf8"));
  if (!crypto.verify(null, Buffer.from(payload), fs.readFileSync(pin), Buffer.from(signature, "base64")))
    throw Error("更新清单签名错误");
} else if (command === "sign" || command === "fingerprint") {
  if (process.platform !== "win32" && (fs.statSync(secret).mode & 0o077)) throw Error("私钥权限必须为 0600");
  const key = crypto.createPrivateKey(fs.readFileSync(secret));
  if (pem(key) !== fs.readFileSync(pin, "utf8").replace(/\r\n/g, "\n")) throw Error("签名密钥与应用公钥不匹配");
  if (command === "sign") {
    const payload = fs.readFileSync(file, "utf8");
    const signature = crypto.sign(null, Buffer.from(payload), key).toString("base64");
    fs.writeFileSync(file, JSON.stringify({ payload, signature }) + "\n");
  } else console.log(crypto.createHash("sha256").update(pem(key)).digest("hex"));
} else throw Error("用法：node tools/update_key.cjs init | fingerprint | sign FILE | verify FILE");
