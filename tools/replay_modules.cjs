// Replay a historical update using the real resources and a disposable key.
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const {execFileSync} = require("node:child_process");
const asar = require("../app/node_modules/@electron/asar");
const {inspectRelease, stageRelease} = require("../app/main/modules");
const [baseRoot, candidate] = process.argv.slice(2).map(p => path.resolve(p));
if (!baseRoot || !candidate) throw Error("Pass trusted old and new resources directories for this platform");
const target = {platform:process.platform, arch:process.arch, base:"0.9.9", electron:"test"};
const python = path.join(baseRoot, "python", process.platform === "darwin" ? "bin/python3" : "python.exe");
const prefix = "Neos75Screen-1.0.1-" + target.platform + "-" + target.arch;
const home = fs.mkdtempSync(path.join(os.tmpdir(), "neos-file-test-"));
const {privateKey,publicKey} = crypto.generateKeyPairSync("ed25519");
const dir = path.join(home, "versions", target.platform + "-" + target.arch);
function sign(version, packed) {
  const payload = JSON.stringify({schema:1, ...target, version, ...packed});
  return {payload, signature:crypto.sign(null, Buffer.from(payload), privateKey).toString("base64")};
}

// Use the installed bootstrap's slot format and public-key lookup. Never change
// the real installation, the production key, or any user profile.
function installedStore() {
  process.resourcesPath = path.join(home, "installed");
  const app = path.join(process.resourcesPath, "app.asar");
  for (const file of ["shell/store.js", "shell/payload.py", "main/updater.js"]) {
    const dest = path.join(app, file);
    fs.mkdirSync(path.dirname(dest), {recursive:true});
    fs.writeFileSync(dest, asar.extractFile(path.join(baseRoot, "app.asar"), file));
  }
  fs.writeFileSync(path.join(app, "shell/release.pub"), publicKey.export({type:"spki",format:"pem"}));
  fs.symlinkSync(path.join(baseRoot, "python"), path.join(process.resourcesPath, "python"),
    process.platform === "win32" ? "junction" : "dir");
  const {createStore} = require(path.join(app, "shell/store.js"));
  return () => createStore({dir,baseRoot,target,publicKey,python});
}

async function replay() {
  const open = installedStore();
  const pack = (command, root, name) => JSON.parse(execFileSync(python, ["-I", "-B", "-S",
    path.resolve(__dirname, "../app/shell/payload.py"), command, root, path.join(home, name)]));
  const old = sign("1.0.0", {modules:pack("pack", baseRoot, "base")});
  (await open().prepare(old, "1.0.0", async required => assert.equal(required.length, 0),
    new AbortController().signal))();
  const bootstrap = open();
  const running = bootstrap.select();
  assert(running?.trial);
  bootstrap.commit();
  const packed = pack("indexed-pack", candidate, prefix);
  const version = "1.0.1";
  fs.writeFileSync(path.join(home,prefix+"-modules.txt"),JSON.stringify(sign(version,packed)));
  const assets = fs.readdirSync(home).map(name=>({name}));
  const release = {tag_name:"v"+version,assets};
  let bytes=0, requests=0;
  const assetUrl = (_, name) => "https://test.invalid/"+name;
  async function fetcher(url, {headers}) {
    const name = path.basename(url);
    const buf = fs.readFileSync(path.join(home,name));
    const [a,b] = headers ? headers.Range.slice(6).split("-").map(Number) : [0,buf.length-1];
    const body = buf.subarray(a,b+1);
    bytes += body.length;
    requests++;
    console.log(name.slice(prefix.length+1),headers?.Range || "full",body.length);
    return new Response(body, {status:headers?206:200,headers:{"content-range":"bytes "+a+"-"+b+"/"+buf.length}});
  }
  const store = open();
  assert.equal(store.select().id, running.id);
  const plan = await inspectRelease({info:{hasUpdate:true,latest:version},release,store,fetcher,assetUrl,timeout:10000});
  (await stageRelease({store,plan,version,fetcher,assetUrl,signal:new AbortController().signal,progress(){},
    runtime:{root:running.root, version:"1.0.0", trial:false}, dataDir:()=>home}))();
  const next = open();
  const trial = next.select();
  assert(trial?.trial);
  next.commit();
  assert.equal(open().select().manifest.version,version);
  assert.equal(JSON.parse(fs.readFileSync(path.join(dir, "state.json"))).previous, running.id);
  console.log("Verified",target.platform,target.arch,requests,"requests",bytes,"bytes", "bundledHelper",trial.useBundledHelper);
}
replay().catch(e=>{console.error(e);process.exitCode=1}).finally(()=>fs.rmSync(home,{recursive:true,force:true,maxRetries:4}));
