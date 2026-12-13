// Clean-machine smoke test for the packaged Windows installer (NSIS .exe).
//
//   node e2e-windows-clean-install.js --installer <Setup.exe> --out <evidence dir>
//
// Meant for a throwaway Windows machine (a GitHub-hosted runner): it really
// installs, really registers the scheduled task and firewall rule, really
// starts the server, and really uninstalls. Never run it on a family PC.
//
// What it does, in order:
//   1. proves the machine has no Constellation on it;
//   2. installs silently (/S) and checks what landed on disk;
//   3. drives the real first-run wizard to "Start my sky" (nothing stubbed
//      except the native folder dialog, which no script can click);
//   4. checks the scheduled task, the firewall rule and the listener;
//   5. checks the pages over HTTP and HTTPS, and takes browser screenshots;
//   6. kills the server and checks that it comes back;
//   7. uninstalls silently and checks what is left behind.
//
// Every check is recorded as PASS, FAIL, INFO or SKIP in results.json and
// matrix.md. A FAIL is a finding about the product, not about the test: the
// test keeps going so one run gives the whole picture. Exit code: 0 = no
// FAIL, 1 = at least one FAIL, 2 = the test itself broke.
//
// Deviations from a person doing this by hand (also written to matrix.md):
//   - Playwright starts the installed app, which adds two debugging switches
//     to its command line;
//   - the native "choose a folder" dialog is answered by the test;
//   - when the system drive has less than the 200 GB the wizard asks for, the
//     library goes on a freshly created virtual disk (the refusal on the
//     small drive is checked first);
//   - photos are synthetic, the backup step is skipped ("Skip for now").
"use strict";
const fs = require("fs"), os = require("os"), path = require("path");
const http = require("http"), https = require("https"), crypto = require("crypto");
const { execFileSync, spawnSync } = require("child_process");

const TASK = "Constellation";
const PIN = "582946";                       // synthetic, for this throwaway install only
const HTTP_PORT = 8484, TLS_PORT = 8485;
const PHOTO_COUNT = 24;
const VHD_LETTER = "V";

function arg(name) {
  const i = process.argv.indexOf(`--${name}`);
  return i > 0 ? process.argv[i + 1] : null;
}
const INSTALLER = arg("installer");
const OUT = arg("out");

const results = [];
const deviations = [];
function record(area, name, status, detail = "") {
  const d = String(detail == null ? "" : detail).replace(/\s+/g, " ").trim().slice(0, 600);
  results.push({ area, name, status, detail: d });
  console.log(`${status.padEnd(4)} [${area}] ${name}${d ? "  -- " + d : ""}`);
}
const check = (area, name, cond, detail = "") => { record(area, name, cond ? "PASS" : "FAIL", detail); return !!cond; };
const info = (area, name, detail = "") => record(area, name, "INFO", detail);
const skip = (area, name, detail = "") => record(area, name, "SKIP", detail);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// --- small Windows helpers ---------------------------------------------------
function run(cmd, args, opts = {}) {
  const r = spawnSync(cmd, args, { encoding: "utf8", windowsHide: true, timeout: opts.timeout || 120000,
    maxBuffer: 32 * 1024 * 1024 });
  return { code: r.status, out: String(r.stdout || ""), err: String(r.stderr || ""), error: r.error ? String(r.error.message) : "" };
}
function ps(script, opts = {}) {
  return run("powershell.exe", ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script], opts);
}
function psJson(script) {
  const r = ps(script);
  if (r.code !== 0 || r.error) throw new Error(`PowerShell inspection failed (exit ${r.code}): ${r.err || r.error}`);
  const t = r.out.trim();
  if (!t) throw new Error("PowerShell inspection returned no JSON output");
  try {
    const value = JSON.parse(t);
    if (value === null) throw new Error("null is not a valid inventory response");
    return value;
  } catch (e) { throw new Error(`PowerShell inspection returned invalid JSON: ${e.message}`); }
}
const asList = (v) => (v == null ? [] : Array.isArray(v) ? v : [v]);
function save(name, text) { fs.writeFileSync(path.join(OUT, name), text); }
function sha256File(f) { return crypto.createHash("sha256").update(fs.readFileSync(f)).digest("hex"); }

function uninstallEntries() {
  return asList(psJson(
    "$roots=@('HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall'," +
    "'HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall'," +
    "'HKLM:\\Software\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall');" +
    "$items=@(); foreach($root in $roots) { if(Test-Path -LiteralPath $root -ErrorAction Stop) { " +
    "$items += @(Get-ItemProperty -Path ($root+'\\*') -ErrorAction Stop | Where-Object { $_.DisplayName -like 'Constellation*' } | " +
    "Select-Object DisplayName,DisplayVersion,InstallLocation,UninstallString,QuietUninstallString,PSPath) } };" +
    "ConvertTo-Json -InputObject $items -Compress"));
}
function taskQuery() {
  const r = run("schtasks.exe", ["/Query", "/TN", TASK, "/XML"]);
  const output = `${r.out}\n${r.err}`;
  if (r.code !== 0 && !/cannot find the file specified|the system cannot find the path specified/i.test(output)) {
    throw new Error(`Task Scheduler inspection failed (exit ${r.code}): ${output.trim() || r.error}`);
  }
  return r;
}
function taskExists() { return taskQuery().code === 0; }
function taskStatus() {
  const r = run("schtasks.exe", ["/Query", "/TN", TASK, "/FO", "LIST", "/V"]);
  const m = /^Status:\s*(.+)$/m.exec(r.out);
  return m ? m[1].trim() : "";
}
function firewallRule() {
  const r = run("netsh", ["advfirewall", "firewall", "show", "rule", `name=${TASK}`, "verbose"]);
  const output = `${r.out}\n${r.err}`;
  const found = /^Rule Name:\s+Constellation\s*$/m.test(r.out);
  const absent = /no rules match the specified criteria/i.test(output);
  if (absent && !found) return r;
  if (r.code !== 0 || !found) {
    throw new Error(`Windows Firewall inspection failed (exit ${r.code}): ${output.trim() || r.error}`);
  }
  return r;
}
function firewallExists() { return /^Rule Name:\s+Constellation\s*$/m.test(firewallRule().out); }
function listeners(port) {
  return asList(psJson(
    `try { $c=@(Get-NetTCPConnection -State Listen -LocalPort ${port} -ErrorAction Stop | ForEach-Object { ` +
    "$pr=Get-CimInstance Win32_Process -Filter \"ProcessId=$($_.OwningProcess)\" -ErrorAction Stop; " +
    "[pscustomobject]@{ address=$_.LocalAddress; pid=$_.OwningProcess; exe=$pr.ExecutablePath; cmd=$pr.CommandLine } });" +
    "ConvertTo-Json -InputObject $c -Compress } catch { " +
    "if ($_.FullyQualifiedErrorId -like 'CmdletizationQuery_NotFound*') { '[]' } else { throw } }"));
}
function backendProcesses() {
  return asList(psJson(
    "$c=@(Get-CimInstance Win32_Process -Filter \"Name='memoryvault-brain.exe'\" -ErrorAction Stop | " +
    "Select-Object ProcessId,ExecutablePath,CommandLine); ConvertTo-Json -InputObject $c -Compress"));
}
// The overnight steps: any server-program or cmd process that is not the web server itself.
function backgroundChain() {
  return asList(psJson(
    "$c=@(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { " +
    "$_.CommandLine -like '*memoryvault-brain*' -and $_.CommandLine -notlike '* constellation --*' -and $_.Name -ne 'powershell.exe' } | " +
    "Select-Object Name,ProcessId,CommandLine); ConvertTo-Json -InputObject $c -Compress")).map((p) => ({ ...p, CommandLine: String(p.CommandLine || "").slice(0, 400) }));
}
function shortcuts() {
  const r = ps(
    "$roots=@([Environment]::GetFolderPath('Desktop'),[Environment]::GetFolderPath('CommonDesktopDirectory')," +
    "[Environment]::GetFolderPath('Programs'),[Environment]::GetFolderPath('CommonPrograms')) | Where-Object { $_ -and (Test-Path $_) };" +
    "Get-ChildItem -Path $roots -Recurse -Filter '*.lnk' -ErrorAction SilentlyContinue | " +
    "Where-Object { $_.Name -like '*Constellation*' } | ForEach-Object { $_.FullName }");
  return r.out.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
}
function freeGB(driveLetter) {
  const r = ps(`[math]::Round((Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='${driveLetter}:'").FreeSpace/1e9)`);
  const n = Number(r.out.trim());
  return Number.isFinite(n) ? n : null;
}
function desktopShot(name) {
  const file = path.join(OUT, name);
  const r = ps(
    "Add-Type -AssemblyName System.Windows.Forms,System.Drawing;" +
    "$b=[System.Windows.Forms.SystemInformation]::VirtualScreen;" +
    "$bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height;" +
    "$g=[System.Drawing.Graphics]::FromImage($bmp);$g.CopyFromScreen($b.Left,$b.Top,0,0,$bmp.Size);" +
    `$bmp.Save('${file.replace(/'/g, "''")}');"$($b.Width)x$($b.Height)"`, { timeout: 60000 });
  return r.code === 0 && fs.existsSync(file) ? r.out.trim() : null;
}

// --- HTTP --------------------------------------------------------------------
function request(mod, url, { method = "GET", headers = {}, body = null, agent } = {}) {
  return new Promise((resolve) => {
    const req = mod.request(url, { method, headers, agent, timeout: 15000 }, (res) => {
      const chunks = [];
      res.on("data", (c) => chunks.push(c));
      res.on("end", () => resolve({ status: res.statusCode, headers: res.headers, buf: Buffer.concat(chunks),
        body: Buffer.concat(chunks).toString("utf8") }));
      res.on("error", (e) => resolve({ status: 0, error: e.message, headers: {}, body: "", buf: Buffer.alloc(0) }));
    });
    req.on("timeout", () => req.destroy(new Error("timeout")));
    req.on("error", (e) => resolve({ status: 0, error: e.message, headers: {}, body: "", buf: Buffer.alloc(0) }));
    if (body != null) req.write(body);
    req.end();
  });
}
const base = `http://127.0.0.1:${HTTP_PORT}`;
const getHttp = (p) => request(http, base + p);
async function waitWall(ms) {
  const t0 = Date.now();
  while (Date.now() - t0 < ms) {
    const r = await getHttp("/wall");
    if (r.status === 200 && r.body.includes("<title>Constellation — the wall</title>")) return Math.round((Date.now() - t0) / 1000);
    await sleep(2000);
  }
  return null;
}

// --- synthetic photos ----------------------------------------------------------
// Camera-shaped JPEGs (4:3, not a screen size, each a different picture taken
// months apart) so the product's own junk, screenshot and burst rules leave
// them alone. Nothing here is a real photo.
function makePhotos(dir) {
  fs.mkdirSync(dir, { recursive: true });
  const script = path.join(OUT, "make-photos.ps1");
  fs.writeFileSync(script, `
$ErrorActionPreference = 'Stop'
Add-Type -ReferencedAssemblies System.Drawing -TypeDefinition @"
using System; using System.Drawing; using System.Drawing.Imaging; using System.Runtime.InteropServices;
public static class CstSmokePhotos {
  static int Clamp(int v) { return v < 0 ? 0 : v > 255 ? 255 : v; }
  public static void Make(string file, int seed) {
    int w = 1800, h = 1350; var rnd = new Random(seed);
    using (var bmp = new Bitmap(w, h, PixelFormat.Format24bppRgb)) {
      var data = bmp.LockBits(new Rectangle(0, 0, w, h), ImageLockMode.WriteOnly, PixelFormat.Format24bppRgb);
      var buf = new byte[data.Stride * h];
      int r0 = rnd.Next(40, 200), g0 = rnd.Next(40, 200), b0 = rnd.Next(40, 200);
      for (int y = 0; y < h; y++) for (int x = 0; x < w; x++) {
        int i = y * data.Stride + x * 3; int n = rnd.Next(-14, 15);
        buf[i] = (byte)Clamp(b0 + x * 50 / w + n); buf[i + 1] = (byte)Clamp(g0 + y * 50 / h + n); buf[i + 2] = (byte)Clamp(r0 - x * 30 / w + n);
      }
      Marshal.Copy(buf, 0, data.Scan0, buf.Length); bmp.UnlockBits(data);
      using (var g = Graphics.FromImage(bmp)) {
        for (int k = 0; k < 7; k++) using (var br = new SolidBrush(Color.FromArgb(rnd.Next(256), rnd.Next(256), rnd.Next(256))))
          g.FillEllipse(br, rnd.Next(w - 500), rnd.Next(h - 500), rnd.Next(150, 500), rnd.Next(150, 500));
        using (var f = new Font("Arial", 64)) g.DrawString("Synthetic test photo " + seed, f, Brushes.White, 60, 60);
      }
      ImageCodecInfo jpeg = null;
      foreach (var c in ImageCodecInfo.GetImageEncoders()) if (c.MimeType == "image/jpeg") jpeg = c;
      var ep = new EncoderParameters(1); ep.Param[0] = new EncoderParameter(System.Drawing.Imaging.Encoder.Quality, 92L);
      bmp.Save(file, jpeg, ep);
    }
  }
}
"@
for ($i = 0; $i -lt ${PHOTO_COUNT}; $i++) {
  $f = Join-Path '${dir.replace(/'/g, "''")}' ("IMG_{0}.jpg" -f (1000 + $i))
  [CstSmokePhotos]::Make($f, 385 + $i)
  (Get-Item $f).LastWriteTime = (Get-Date -Year (2016 + ($i % 8)) -Month (1 + ($i % 12)) -Day (1 + $i) -Hour 12 -Minute 0 -Second 0)
}
`);
  const r = run("powershell.exe", ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script], { timeout: 300000 });
  if (r.code !== 0) throw new Error("could not create synthetic photos: " + (r.err || r.out).slice(0, 400));
  const out = {};
  for (const f of fs.readdirSync(dir)) out[f] = sha256File(path.join(dir, f));
  return out;
}

// A dynamically growing virtual disk: reports 300 GB free, uses almost none.
function mountBigDrive() {
  const dir = path.join(process.env.SystemDrive || "C:", "\\cst-smoke-vhd");
  fs.mkdirSync(dir, { recursive: true });
  const vhd = path.join(dir, "library.vhdx");
  const script = path.join(dir, "diskpart.txt");
  fs.writeFileSync(script, [
    `create vdisk file="${vhd}" maximum=307200 type=expandable`,
    `select vdisk file="${vhd}"`, "attach vdisk", "create partition primary",
    'format fs=ntfs quick label="CSTLIB"', `assign letter=${VHD_LETTER}`, ""].join("\r\n"));
  const r = run("diskpart.exe", ["/s", script], { timeout: 180000 });
  save("diskpart.log", r.out + r.err);
  return r.code === 0 && fs.existsSync(`${VHD_LETTER}:\\`);
}

// --- phases --------------------------------------------------------------------
const ctx = { installed: false, entry: null, installDir: null, mainExe: null, libraryRoot: null,
  photos: null, photoDir: null, finish: null, serverRunning: false };

function phaseEnvironment() {
  const osInfo = psJson("Get-CimInstance Win32_OperatingSystem | Select-Object Caption,Version,BuildNumber,OSArchitecture | ConvertTo-Json -Compress") || {};
  info("machine", "operating system", `${osInfo.Caption || "?"} ${osInfo.Version || ""} build ${osInfo.BuildNumber || "?"} ${osInfo.OSArchitecture || ""}`);
  const elevated = /S-1-16-12288|S-1-16-16384/.test(run("whoami.exe", ["/groups"]).out);
  info("machine", "the test user is an elevated administrator", elevated
    ? "yes. A family PC normally runs the wizard without elevation, so the firewall result below does not prove that case."
    : "no");
  ctx.elevated = elevated;
  info("machine", "installer under test", `${path.basename(INSTALLER)} sha256 ${sha256File(INSTALLER)} (${fs.statSync(INSTALLER).size} bytes)`);
}

function phasePreState() {
  const A = "clean machine";
  let clean = true;
  clean = check(A, "no Constellation entry in installed programs", uninstallEntries().length === 0) && clean;
  clean = check(A, "no scheduled task named Constellation", !taskExists()) && clean;
  clean = check(A, "no firewall rule named Constellation", !firewallExists()) && clean;
  clean = check(A, "no Constellation folder in the home folder", !fs.existsSync(path.join(os.homedir(), "Constellation"))) && clean;
  clean = check(A, `nothing listening on ${HTTP_PORT} or ${TLS_PORT}`, listeners(HTTP_PORT).length === 0 && listeners(TLS_PORT).length === 0) && clean;
  clean = check(A, "no Constellation server process", backendProcesses().length === 0) && clean;
  return clean;
}

function phaseInstall() {
  const A = "install";
  const t0 = Date.now();
  const r = run(INSTALLER, ["/S"], { timeout: 900000 });
  check(A, "silent install (/S) exits 0", r.code === 0, `exit ${r.code}${r.error ? " " + r.error : ""} in ${Math.round((Date.now() - t0) / 1000)} s`);
  const entries = uninstallEntries();
  save("uninstall-registry-after-install.json", JSON.stringify(entries, null, 2));
  if (!check(A, "one entry in installed programs", entries.length === 1, entries.map((e) => `${e.DisplayName} ${e.DisplayVersion}`).join("; "))) {
    if (!entries.length) return;
  }
  const e = entries[0];
  ctx.entry = e;
  const m = /^"([^"]+)"\s*(.*)$/.exec(e.UninstallString || "");
  ctx.uninstaller = m ? m[1] : null;
  ctx.uninstallArgs = m && m[2] ? m[2].split(/\s+/).filter(Boolean) : [];
  ctx.installDir = e.InstallLocation || (ctx.uninstaller ? path.dirname(ctx.uninstaller) : null);
  if (!ctx.installDir || !fs.existsSync(ctx.installDir)) { check(A, "install folder exists", false, String(ctx.installDir)); return; }
  const perUser = /HKEY_CURRENT_USER/i.test(e.PSPath || "");
  info(A, "where it installed", `${ctx.installDir} (${perUser ? "this user only" : "all users"})`);
  const exes = fs.readdirSync(ctx.installDir).filter((f) => /\.exe$/i.test(f) && !/^uninstall/i.test(f));
  ctx.mainExe = exes.length ? path.join(ctx.installDir, exes[0]) : null;
  check(A, "program file is in the install folder", !!ctx.mainExe, exes.join(", "));
  check(A, "uninstaller is in the install folder", !!ctx.uninstaller && fs.existsSync(ctx.uninstaller), ctx.uninstaller || "");
  const backend = path.join(ctx.installDir, "resources", "backend", "memoryvault-brain.exe");
  check(A, "Windows server program is bundled (resources\\backend)", fs.existsSync(backend));
  if (fs.existsSync(backend)) {
    const v = run(backend, ["--help"], { timeout: 120000 });
    check(A, "bundled server program starts (--help)", v.code === 0, `exit ${v.code} ${v.err.slice(0, 200)}`);
  }
  check(A, "photo screening model is bundled (resources\\models)", fs.existsSync(path.join(ctx.installDir, "resources", "models", "nsfw-screen.onnx")));
  const links = shortcuts();
  check(A, "desktop and Start menu shortcuts exist", links.length >= 2, links.join("; "));
  ctx.installed = !!ctx.mainExe;
}

async function phaseWizard(pw) {
  const A = "wizard";
  const shot = async (w, name) => { try { await w.screenshot({ path: path.join(OUT, name) }); } catch (e) { info(A, `screenshot ${name} failed`, e.message); } };
  const home = os.homedir();
  const homeDrive = home.slice(0, 1).toUpperCase();
  ctx.photoDir = path.join(home, "Pictures", "Family");
  ctx.photos = makePhotos(ctx.photoDir);
  info(A, "synthetic photos created", `${Object.keys(ctx.photos).length} JPEGs in ${ctx.photoDir}`);

  const free = freeGB(homeDrive);
  const small = free != null && free < 200;
  let bigDrive = false;
  if (small) {
    bigDrive = mountBigDrive();
    info(A, "library drive", `drive ${homeDrive}: has ${free} GB free, under the wizard's 200 GB floor; ` +
      (bigDrive ? `mounted a 300 GB virtual disk as ${VHD_LETTER}: for the library` : "could not mount a virtual disk"));
    deviations.push(`The runner's drive ${homeDrive}: had ${free} GB free (the wizard asks for 200 GB), so the library was put on a virtual disk ${VHD_LETTER}: created for this run.`);
  } else {
    info(A, "library drive", `drive ${homeDrive}: has ${free} GB free; using the wizard's default folder`);
  }

  const env = Object.fromEntries(Object.entries(process.env)
    .filter(([k]) => !k.startsWith("MEMORYVAULT_") && !k.startsWith("CONSTELLATION_") && k !== "NODE_PATH" && k !== "NODE_OPTIONS"));
  let app;
  try {
    app = await pw._electron.launch({ executablePath: ctx.mainExe, env, timeout: 120000 });
  } catch (e) {
    check(A, "installed app starts", false, e.message);
    return;
  }
  ctx.app = app;
  deviations.push("The installed app was started by Playwright, which adds --inspect and --remote-debugging-port to its command line.");
  try {
    const w = await app.firstWindow();
    w.on("console", (m) => { if (m.type() === "error") console.log("  wizard console error:", m.text().slice(0, 200)); });
    await w.waitForSelector("text=Where are your photos?", { timeout: 60000 });
    check(A, "installed app starts and shows the first question", true, await w.title());
    await w.waitForFunction(() => /This computer:|System check failed/.test(document.getElementById("detailText").textContent), null, { timeout: 180000 });
    const sysLine = await w.evaluate(() => document.getElementById("detailText").textContent);
    check(A, "system check completes", /This computer:/.test(sysLine), sysLine);
    await shot(w, "w1-where.png");

    await w.click("#cScan");
    await w.waitForFunction(() => /We found photos|We didn't find photos/.test(document.getElementById("main").innerText), null, { timeout: 120000 });
    const found = await w.innerText("#main");
    await shot(w, "w2-found.png");
    const okFound = check(A, "scan finds the Pictures folder with the photos", new RegExp(`Pictures[\\s\\S]*${PHOTO_COUNT} photos`).test(found), found.slice(0, 300));
    if (!okFound) return;
    const ticked = await w.evaluate(() => [...document.querySelectorAll("#found input[type=checkbox]")].filter((c) => c.checked).map((c) => c.dataset.path));
    check(A, "only the Pictures folder is ticked by default", ticked.length === 1 && /\\Pictures$/i.test(ticked[0]), ticked.join("; "));
    await w.click("#next");

    await w.waitForSelector("text=Where should Constellation keep its copy?", { timeout: 30000 });
    if (small) {
      let refused = true;
      try { await w.waitForFunction(() => /needs about 200 GB/.test(document.getElementById("main").innerText) && document.getElementById("next").disabled, null, { timeout: 20000 }); }
      catch { refused = false; }
      await shot(w, "w3a-keep-small-drive-refused.png");
      check(A, "a drive with under 200 GB free is refused with a plain sentence", refused, (await w.innerText("#main")).slice(-300));
      if (!bigDrive) { skip(A, "rest of the wizard", "no drive with 200 GB free could be provided on this runner"); return; }
      await app.evaluate(({ dialog }, p) => { dialog.showOpenDialog = async () => ({ canceled: false, filePaths: [p] }); }, `${VHD_LETTER}:\\`);
      deviations.push("The native folder dialog was answered by the test (it cannot be clicked by a script).");
      await w.click("#k2");
      await w.waitForFunction(() => !document.getElementById("next").disabled, null, { timeout: 30000 });
    } else {
      await w.waitForFunction(() => !document.getElementById("next").disabled, null, { timeout: 30000 });
    }
    await shot(w, "w3-keep.png");
    await w.click("#next");

    await w.waitForSelector("text=Pick a family PIN.", { timeout: 30000 });
    const typePin = async (a, b) => { await w.fill("#pin1", a); await w.fill("#pin2", b); };
    await typePin("1111", "1111");
    check(A, "an easy-to-guess PIN is refused", /less easy to guess/.test(await w.innerText("#pinmsg")) && await w.isDisabled("#next"));
    await typePin(PIN, PIN);
    await w.waitForFunction(() => !document.getElementById("next").disabled, null, { timeout: 10000 });
    await shot(w, "w4-pin.png");
    await w.click("#next");

    await w.waitForSelector("text=Pick a backup drive.", { timeout: 30000 });
    await w.click("#bSkip");
    check(A, "skipping the backup states the consequence", await w.isVisible("text=your sky has one copy"));
    deviations.push("The backup step was answered with \"Skip for now\": the runner has no second drive.");
    await shot(w, "w5-backup.png");
    await w.click("#next");                                   // Start my sky

    // prepare -> first sweep -> finish (autostart, launch, readiness)
    await w.waitForFunction(() => {
      const n = document.getElementById("next");
      return (n && !n.hidden && /Open the sky|Try again/.test(n.textContent)) || /Pick a family PIN|Where should Constellation keep/.test(document.getElementById("main").innerText);
    }, null, { timeout: 600000 });
    // what the wizard left running for the overnight steps, seen straight away
    const chain = [];
    for (let i = 0; i < 4; i++) { chain.push({ afterMs: i * 2500, processes: backgroundChain() }); await sleep(2500); }
    save("background-processes-after-finish.json", JSON.stringify(chain, null, 2));
    ctx.chainSeen = chain.some((c) => c.processes.length > 0);
    await shot(w, "w6-sky.png");
    const st = await w.evaluate(() => ({ screen: state.screen, finish: state.finish, error: state.error, pinError: state.pinError,
      libError: state.libError, swept: state.swept, lan: state.lan, log: state.log, libraryRoot: state.cfg.libraryRoot, sources: state.cfg.sources }));
    save("wizard-state.json", JSON.stringify(st, null, 2));
    save("wizard-final-screen.txt", (await w.innerText("body")) + "\n\n--- details ---\n" + (await w.evaluate(() => document.getElementById("detailText").textContent)));
    ctx.finish = st.finish;
    ctx.libraryRoot = st.libraryRoot;
    const f = st.finish || {};
    check(A, "library, PIN and family certificate were created", st.screen === "sky", st.pinError || st.libError || "");
    check(A, "first sweep read the photos", st.swept > 0, `${st.swept} counted`);
    check(A, "wizard reports the server running (\"You're all set\")", f.ok === true && f.serverUp === true, `${f.headline || ""} ${f.error || st.error || ""}`);
    check(A, "wizard reports start-at-sign-in set up", f.autostart === true && f.startsOnLogin === true, f.autostartError || "");
    check(A, `wizard got the first-choice ports ${HTTP_PORT}/${TLS_PORT}`, f.httpPort === HTTP_PORT && f.tlsPort === TLS_PORT, `${f.httpPort}/${f.tlsPort}`);
    info(A, "start with nobody signed in", f.startsOnBoot ? "claimed" : "not offered on Windows: the wizard says it starts when this user signs in");

    if (f.ok) {
      await w.click("#next");                                 // Open the sky -> default browser
      await sleep(8000);
      const size = desktopShot("desktop-after-open-the-sky.png");
      info(A, "\"Open the sky\" clicked", size ? `desktop screenshot ${size} saved (shows whatever the default browser did)` : "no desktop screenshot could be taken");
    }
  } catch (e) {
    try { const w = await app.firstWindow(); await w.screenshot({ path: path.join(OUT, "w-error.png") }); } catch { /* window gone */ }
    check(A, "wizard ran to the end", false, e.message);
  }
}

function phaseSystemState() {
  const A = "start at sign-in";
  const q = taskQuery();
  save("scheduled-task.xml", q.out);
  const dataDir = path.join(os.homedir(), "Constellation");
  const launcher = path.join(dataDir, "start-constellation.cmd");
  if (check(A, "scheduled task \"Constellation\" exists", q.code === 0, q.err.trim())) {
    check(A, "task runs at sign-in (logon trigger)", /<LogonTrigger>/.test(q.out));
    check(A, "task runs the launcher in the Constellation folder", q.out.toLowerCase().includes(launcher.toLowerCase()), launcher);
    // Task Scheduler leaves the default (LeastPrivilege) out of what it exports.
    check(A, "task does not ask for administrator rights", !/<RunLevel>HighestAvailable<\/RunLevel>/.test(q.out));
    const s = taskStatus();
    check(A, "task is running now", /^Running$/i.test(s), `Status: ${s}`);
  }
  if (check(A, "launcher file exists", fs.existsSync(launcher))) {
    const text = fs.readFileSync(launcher, "utf8");
    save("start-constellation.cmd.txt", text);
    check(A, "launcher starts the bundled server on the wall port",
      !!ctx.installDir && text.toLowerCase().includes(path.join(ctx.installDir, "resources", "backend", "memoryvault-brain.exe").toLowerCase()) &&
      text.includes(`--port ${HTTP_PORT} --tls-port ${TLS_PORT}`));
  }
  const envFile = path.join(dataDir, ".env");
  const secrets = [launcher, envFile, path.join(dataDir, "constellation-task.xml")].filter((f) => fs.existsSync(f));
  check("privacy", "the PIN is not in the settings file, launcher or task file",
    secrets.length > 0 && secrets.every((f) => !fs.readFileSync(f).includes(PIN) && !fs.readFileSync(f).toString("utf16le").includes(PIN)), `${secrets.length} files read`);
  if (ctx.libraryRoot) {
    const pinFile = path.join(ctx.libraryRoot, ".auth", "pin.json");
    check("privacy", "the PIN is stored only as a hash in the library", fs.existsSync(pinFile) && !fs.readFileSync(pinFile, "utf8").includes(PIN));
    if (fs.existsSync(envFile)) {
      const cfg = fs.readFileSync(envFile, "utf8");
      check("privacy", "photo descriptions (AI download) are off unless the family says yes", /^MEMORYVAULT_VISION=off$/m.test(cfg));
    }
  }

  const F = "firewall";
  const fw = firewallRule();
  save("firewall-rule.txt", fw.out + fw.err);
  if (check(F, "firewall rule \"Constellation\" exists", /^Rule Name:\s+Constellation\s*$/m.test(fw.out), fw.out.trim().slice(0, 200))) {
    const field = (n) => { const m = new RegExp(`^${n}:\\s+(.*)$`, "m").exec(fw.out); return m ? m[1].trim() : ""; };
    check(F, "rule allows inbound TCP on the two Constellation ports only",
      field("Direction") === "In" && field("Action") === "Allow" && field("Protocol") === "TCP" && field("LocalPort") === `${HTTP_PORT},${TLS_PORT}` && field("Enabled") === "Yes",
      `Direction ${field("Direction")}, Action ${field("Action")}, Protocol ${field("Protocol")}, LocalPort ${field("LocalPort")}, Enabled ${field("Enabled")}`);
    check(F, "rule applies to private (home) networks only", field("Profiles") === "Private", `Profiles ${field("Profiles")}`);
  }

  const L = "server";
  const ls = listeners(HTTP_PORT);
  save("listeners.json", JSON.stringify({ http: ls, tls: listeners(TLS_PORT) }, null, 2));
  ctx.serverRunning = ls.length > 0;
  if (check(L, `something listens on ${HTTP_PORT}`, ls.length > 0)) {
    const mine = ls.every((l) => l.exe && ctx.installDir && l.exe.toLowerCase().startsWith(ctx.installDir.toLowerCase()));
    check(L, "the listener is the server from the install folder", mine, ls.map((l) => `${l.address} pid ${l.pid} ${l.exe}`).join("; "));
  }
}

async function phaseHttp() {
  const A = "pages";
  const seen = [];
  const page = async (p) => { const r = await getHttp(p); seen.push(`${p} ${r.status}${r.error ? " " + r.error : ""}`); return r; };

  const root = await page("/");
  check(A, "GET / answers 200 with an HTML page", root.status === 200 && /text\/html/i.test(root.headers["content-type"] || ""), `status ${root.status} ${root.error || ""}`);
  check(A, "/ has the menu link and the way-home script in its markup", root.body.includes('href="/menu"') && root.body.includes("/static/nav.js"));
  const menu = await page("/menu");
  const wanted = ["/start", "/", "/wall", "/gallery", "/memories", "/progress", "/people", "/curation"];
  const missing = wanted.filter((h) => !menu.body.includes(`href="${h}"`));
  check(A, "/menu answers 200 and links every page", menu.status === 200 && missing.length === 0, missing.length ? "missing " + missing.join(", ") : `status ${menu.status}`);
  const wall = await page("/wall");
  check(A, "/wall answers 200 with the wall page", wall.status === 200 && wall.body.includes("<title>Constellation — the wall</title>"), `status ${wall.status}`);
  for (const p of ["/start", "/gallery", "/progress", "/memories", "/static/nav.js"]) {
    const r = await page(p);
    check(A, `${p} answers 200`, r.status === 200, `status ${r.status}`);
  }

  // the family certificate, and the private pages behind the PIN over HTTPS
  let ca = null;
  if (ctx.libraryRoot) { try { ca = fs.readFileSync(path.join(ctx.libraryRoot, ".tls", "ca.pem")); } catch { ca = null; } }
  const served = await page("/ca.pem");
  check(A, "/ca.pem serves this install's own family certificate", !!ca && served.status === 200 && served.body.trim() === ca.toString("utf8").trim(), `status ${served.status}`);
  for (const p of ["/people", "/curation"]) {
    const r = await page(p);
    info(A, `${p} over plain HTTP without the PIN`, `status ${r.status}${r.headers.location ? " -> " + r.headers.location : ""}`);
  }
  if (ca) {
    // 127.0.0.1, not "localhost": the server listens on IPv4 and Node may try ::1 first.
    const agent = new https.Agent({ ca, servername: "localhost" });
    const tls = `https://127.0.0.1:${TLS_PORT}`;
    const hs = async (p, opts = {}) => { const r = await request(https, tls + p, { agent, ...opts }); seen.push(`https ${p} ${r.status}${r.error ? " " + r.error : ""}`); return r; };
    const tmenu = await hs("/menu");
    check(A, "HTTPS answers with a certificate signed by the family certificate", tmenu.status === 200, `status ${tmenu.status} ${tmenu.error || ""}`);
    const closed = await hs("/api/curation");
    check(A, "private data over HTTPS is refused without the PIN", closed.status === 401, `status ${closed.status}`);
    const body = JSON.stringify({ pin: PIN });
    const login = await hs("/api/auth/login", { method: "POST", body, headers: { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(body) } });
    const cookie = (login.headers["set-cookie"] || []).map((c) => c.split(";")[0]).join("; ");
    if (check(A, "the PIN typed in the wizard signs in over HTTPS", login.status === 200 && !!cookie, `status ${login.status}`)) {
      for (const p of ["/people", "/curation", "/api/curation"]) {
        const r = await hs(p, { headers: { Cookie: cookie } });
        check(A, `${p} answers 200 after the PIN`, r.status === 200, `status ${r.status}`);
      }
    }
  } else {
    skip(A, "HTTPS and PIN checks", "the library's family certificate was not found");
  }

  // photos on the wall: the screening step runs in the background after setup
  const W = "wall";
  const gallery = async () => { const r = await getHttp("/api/gallery?limit=200"); try { return JSON.parse(r.body).photos || []; } catch { return []; } };
  const progress = async () => { const r = await getHttp("/api/progress"); try { return JSON.parse(r.body); } catch { return {}; } };
  let photos = [], waited = 0, pr = {};
  const t0 = Date.now();
  while (Date.now() - t0 < 300000) {
    photos = await gallery();
    pr = await progress();
    waited = Math.round((Date.now() - t0) / 1000);
    if (photos.length >= PHOTO_COUNT) break;
    await sleep(5000);
  }
  seen.push(`/api/gallery ${photos.length} photos`);
  info(W, "overnight steps seen running right after setup", ctx.chainSeen ? "yes" : "no process for them was seen in the 10 s after the wizard finished (background-processes-after-finish.json)");
  check(W, "photos reach the wall on their own, with no PIN (the wizard's background steps)", photos.length > 0,
    `${photos.length} of ${PHOTO_COUNT} on the wall after ${waited} s; the server's own count: found ${pr.discovered}, checked ${pr.screen_done}, ready to view ${pr.viewable}`);
  if (!photos.length) {
    // Tell "the background steps never ran" apart from "screening does not work
    // here": run the screening step once by hand, as the upstream Linux test does.
    const envFile = path.join(os.homedir(), "Constellation", ".env");
    const exe = ctx.installDir && path.join(ctx.installDir, "resources", "backend", "memoryvault-brain.exe");
    if (exe && fs.existsSync(exe) && fs.existsSync(envFile)) {
      const env = { ...process.env };
      for (const line of fs.readFileSync(envFile, "utf8").split(/\r?\n/)) { const m = /^([A-Z0-9_]+)=(.*)$/.exec(line); if (m) env[m[1]] = m[2]; }
      const r = spawnSync(exe, ["screen"], { env, encoding: "utf8", windowsHide: true, timeout: 600000 });
      save("screen-by-hand.log", String(r.stdout || "") + String(r.stderr || ""));
      ctx.screenedByHand = true;
      deviations.push("No photo reached the wall on its own, so the test ran the server program's screening step once by hand to check the rest of the path.");
      photos = await gallery();
      pr = await progress();
      check(W, "photos reach the wall after the screening step is run by hand (bundled model, no graphics card)", r.status === 0 && photos.length > 0,
        `exit ${r.status}; ${photos.length} of ${PHOTO_COUNT} on the wall; checked ${pr.screen_done}, ready to view ${pr.viewable}`);
    }
  } else if (photos.length < PHOTO_COUNT) {
    info(W, "not every photo was on the wall when the wait ended", `${photos.length} of ${PHOTO_COUNT}`);
  }
  if (photos.length) {
    const t = await request(http, base + photos[0].thumb);
    check(W, "a wall thumbnail is served as a JPEG", t.status === 200 && /image\/jpeg/.test(t.headers["content-type"] || "") && t.buf.length > 1000, `status ${t.status}, ${t.buf.length} bytes`);
    const d = await request(http, base + photos[0].display);
    check(W, "a full-size wall picture is served", d.status === 200 && d.buf.length > 10000, `status ${d.status}, ${d.buf.length} bytes`);
  }
  const prog = await getHttp("/api/progress");
  save("api-progress.json", prog.body);
  const bad = seen.filter((s) => / 5\d\d/.test(s));
  check(A, "no page answered with a server error (5xx)", bad.length === 0, bad.join("; "));
  save("http-statuses.txt", seen.join("\n") + "\n");
  if (ctx.photos && ctx.photoDir) {
    const now = {};
    for (const f of fs.readdirSync(ctx.photoDir)) now[f] = sha256File(path.join(ctx.photoDir, f));
    check("privacy", "the original photos are unchanged", JSON.stringify(now) === JSON.stringify(ctx.photos), `${Object.keys(now).length} files`);
  }
}

async function phaseBrowser(pw) {
  const A = "browser";
  let browser = null, channel = null;
  for (const c of ["msedge", "chrome"]) {
    try { browser = await pw.chromium.launch({ channel: c, headless: true }); channel = c; break; } catch (e) { console.log(`  ${c} not usable: ${e.message.split("\n")[0]}`); }
  }
  if (!browser) { check(A, "headless browser available for menu and wall screenshots", false, "neither Edge nor Chrome could be started"); return; }
  try {
    const c = await browser.newContext({ viewport: { width: 1920, height: 1080 } });
    const errors = [], serverErrors = [];
    const visit = async (p, name, wait) => {
      const pg = await c.newPage();
      pg.on("pageerror", (e) => errors.push(`${p}: ${e.message}`));
      pg.on("response", (r) => { if (r.status() >= 500) serverErrors.push(`${r.status()} ${r.url()}`); });
      const resp = await pg.goto(base + p, { waitUntil: "load", timeout: 60000 });
      await pg.waitForTimeout(wait);
      await pg.screenshot({ path: path.join(OUT, name) });
      return { pg, status: resp ? resp.status() : 0 };
    };
    const menu = await visit("/menu", "b1-menu.png", 3000);
    const cards = await menu.pg.evaluate(() => [...document.querySelectorAll("a.card")].filter((a) => a.offsetParent !== null).map((a) => a.getAttribute("href")));
    check(A, "the menu page shows its cards in a real browser", menu.status === 200 && cards.length >= 8, `${channel}: ${cards.length} cards: ${cards.join(" ")}`);
    const home = await visit("/", "b2-home.png", 6000);
    const homeMenu = await home.pg.evaluate(() => { const a = document.querySelector('a[href="/menu"]'); return !!a && a.offsetParent !== null; });
    check(A, "/ opens in a real browser with a visible Menu link", home.status === 200 && homeMenu, `status ${home.status}`);
    const wall = await visit("/wall", "b3-wall.png", 15000);
    const w = await wall.pg.evaluate(() => ({ frames: document.querySelectorAll(".aframe").length,
      // library pictures only: the frame artwork is an <img> too
      loaded: [...document.querySelectorAll(".aframe img")].filter((i) => /\/(display|thumb)\//.test(i.src) && i.complete && i.naturalWidth > 0).length,
      empty: (() => { const e = document.getElementById("empty"); return !!e && e.offsetParent !== null ? e.innerText.replace(/\s+/g, " ").slice(0, 200) : ""; })(),
      menu: !!document.querySelector('a[href="/menu"]') }));
    check(A, `the wall shows the family's pictures in its frames${ctx.screenedByHand ? " (after the screening step was run by hand)" : ""} (checked by script, not by a person)`,
      w.frames > 0 && w.loaded > 0, `${w.frames} frames, ${w.loaded} library pictures loaded${w.empty ? "; the page says: " + w.empty : ""}`);
    check(A, "the wall has a way back to the menu", w.menu);
    for (const [p, name] of [["/gallery", "b4-gallery.png"], ["/progress", "b5-progress.png"], ["/start", "b6-start.png"]]) {
      const v = await visit(p, name, 4000);
      const hasMenu = await v.pg.evaluate(() => !!document.querySelector('a[href="/menu"]'));
      check(A, `${p} opens with a way back to the menu`, v.status === 200 && hasMenu, `status ${v.status}`);
    }
    check(A, "no script errors and no server errors while browsing", errors.length === 0 && serverErrors.length === 0, [...errors, ...serverErrors].join("; "));
  } catch (e) {
    check(A, "headless browser pass ran to the end", false, e.message);
  } finally {
    await browser.close().catch(() => {});
  }
}

async function phaseRestart() {
  const A = "start at sign-in";
  const ls = listeners(HTTP_PORT);
  if (!ls.length || !taskExists()) { skip(A, "server comes back after being killed", "no running server or no scheduled task to test"); return; }
  run("taskkill.exe", ["/PID", String(ls[0].pid), "/F"]);
  await sleep(3000);
  if (listeners(HTTP_PORT).length) { info(A, "could not stop the server for the restart check"); return; }
  const self = await waitWall(150000);
  check(A, "server comes back by itself after being killed (task restart-on-failure, 1 minute)", self != null,
    self != null ? `back after ${self} s` : `not back after 150 s; task status: ${taskStatus()}`);
  if (self == null) {
    const r = run("schtasks.exe", ["/Run", "/TN", TASK]);
    const again = await waitWall(90000);
    check(A, "the scheduled task starts the server when run again", again != null, again != null ? `up after ${again} s` : `schtasks /Run exit ${r.code} ${r.err.trim()}; not up after 90 s`);
  }
  ctx.serverRunning = listeners(HTTP_PORT).length > 0;
  info(A, "not tested", "an actual sign-out and sign-in or a reboot: a hosted runner cannot do either");
}

async function phaseUninstall() {
  const A = "uninstall";
  if (ctx.app) { await ctx.app.close().catch(() => {}); ctx.app = null; await sleep(3000); }
  if (!ctx.uninstaller || !fs.existsSync(ctx.uninstaller)) { skip(A, "uninstall", "no uninstaller was found"); return; }
  const before = { server: listeners(HTTP_PORT).length > 0, task: taskExists(), firewall: firewallExists() };
  info(A, "state before uninstall", `server running: ${before.server}, scheduled task: ${before.task}, firewall rule: ${before.firewall}`);
  const args = [...ctx.uninstallArgs.filter((a) => a.toLowerCase() !== "/s"), "/S"];
  const r = run(ctx.uninstaller, args, { timeout: 300000 });
  // The NSIS uninstaller hands over to a copy of itself and returns at once.
  const t0 = Date.now();
  while (Date.now() - t0 < 180000) {
    if (!uninstallEntries().length && !fs.existsSync(ctx.mainExe)) break;
    await sleep(3000);
  }
  await sleep(10000);
  check(A, "silent uninstall (/S) exits 0", r.code === 0, `exit ${r.code} ${r.error}`);
  check(A, "entry removed from installed programs", uninstallEntries().length === 0);
  check(A, "program file removed", !fs.existsSync(ctx.mainExe));
  let left = [];
  if (fs.existsSync(ctx.installDir)) {
    try { left = fs.readdirSync(ctx.installDir, { recursive: true }); } catch { left = ["(unreadable)"]; }
  }
  save("install-folder-after-uninstall.txt", left.join("\n") + "\n");
  check(A, "install folder removed", !fs.existsSync(ctx.installDir), left.length ? `${left.length} entries left, e.g. ${left.slice(0, 4).join(", ")}` : "folder exists but is empty");
  const links = shortcuts();
  check(A, "desktop and Start menu shortcuts removed", links.length === 0, links.join("; "));
  const procs = backendProcesses();
  check(A, "server process stopped", procs.length === 0, procs.map((p) => `pid ${p.ProcessId} ${p.ExecutablePath}`).join("; "));
  check(A, `nothing listening on ${HTTP_PORT} any more`, listeners(HTTP_PORT).length === 0);
  const q = taskQuery();
  check(A, "scheduled task \"Constellation\" removed", q.code !== 0, q.code === 0 ? "the task is still registered and points at a launcher for a program that was uninstalled" : "");
  check(A, "firewall rule \"Constellation\" removed", !firewallExists(), firewallExists() ? "the inbound allow rule is still there" : "");
  if (ctx.libraryRoot) {
    const kept = fs.existsSync(path.join(ctx.libraryRoot, "photos.db"));
    check(A, "the library database is kept after uninstall", kept, ctx.libraryRoot);
  }
  if (ctx.photos && ctx.photoDir) {
    const after = {};
    if (fs.existsSync(ctx.photoDir)) {
      for (const f of fs.readdirSync(ctx.photoDir)) after[f] = sha256File(path.join(ctx.photoDir, f));
    }
    check(A, "the original photos are still present and unchanged after uninstall",
      JSON.stringify(after) === JSON.stringify(ctx.photos), `${Object.keys(after).length} files`);
  }
  const dataDir = path.join(os.homedir(), "Constellation");
  info(A, "left in the home folder", fs.existsSync(dataDir) ? `${dataDir}: ${fs.readdirSync(dataDir).join(", ")}` : "nothing");
}

function writeMatrix(crash) {
  const counts = {};
  for (const r of results) counts[r.status] = (counts[r.status] || 0) + 1;
  const cell = (s) => String(s).replace(/\|/g, "\\|");
  const lines = ["# Windows clean-install smoke: pass/fail matrix", "",
    `Result: ${counts.PASS || 0} PASS, ${counts.FAIL || 0} FAIL, ${counts.SKIP || 0} SKIP, ${counts.INFO || 0} INFO${crash ? " (the test itself broke: " + cell(crash) + ")" : ""}`, "",
    "| Area | Check | Result | Detail |", "|---|---|---|---|",
    ...results.map((r) => `| ${cell(r.area)} | ${cell(r.name)} | ${r.status} | ${cell(r.detail)} |`), "",
    "## How this differs from a person doing it by hand", "",
    ...(deviations.length ? deviations : ["Nothing recorded."]).map((d) => `- ${d}`),
    "- Nobody looked at the screen: page and wall checks are done by script, screenshots are saved for a person to look at.",
    "- Signing out and in again, and rebooting, were not tested.", ""];
  save("matrix.md", lines.join("\n"));
  save("results.json", JSON.stringify({ results, deviations, counts, crash: crash || null }, null, 2));
  if (process.env.GITHUB_STEP_SUMMARY) fs.appendFileSync(process.env.GITHUB_STEP_SUMMARY, lines.join("\n") + "\n");
  return counts;
}

async function main() {
  if (process.platform !== "win32") throw new Error("this test only runs on Windows");
  if (!INSTALLER || !OUT || !fs.existsSync(INSTALLER)) throw new Error("usage: --installer <Setup.exe> --out <dir>");
  if (process.env.GITHUB_ACTIONS !== "true" && process.env.CONSTELLATION_SMOKE_DISPOSABLE !== "1") {
    throw new Error("refusing to run: this test installs and uninstalls for real. Use a throwaway machine and set CONSTELLATION_SMOKE_DISPOSABLE=1.");
  }
  fs.mkdirSync(OUT, { recursive: true });
  const pw = require("playwright-core");
  let crash = null;
  try {
    phaseEnvironment();
    if (!phasePreState()) {
      skip("safety", "install, wizard, server and uninstall", "clean-machine preconditions failed; stopped before making changes");
    } else {
      phaseInstall();
      if (ctx.installed) {
        await phaseWizard(pw);
        phaseSystemState();
        if (ctx.serverRunning) {
          await phaseHttp();
          await phaseBrowser(pw);
          await phaseRestart();
        } else {
          skip("pages", "page, wall and browser checks", "no server is running");
        }
        await phaseUninstall();
      } else {
        skip("wizard", "everything after install", "the install did not produce a program to start");
      }
    }
  } catch (e) {
    crash = String((e && e.stack) || e);
    console.error("test broke:", crash);
    if (ctx.app) await ctx.app.close().catch(() => {});
  }
  const counts = writeMatrix(crash && crash.split("\n")[0]);
  console.log(`\n${counts.PASS || 0} PASS, ${counts.FAIL || 0} FAIL, ${counts.SKIP || 0} SKIP, ${counts.INFO || 0} INFO`);
  return crash ? 2 : counts.FAIL ? 1 : 0;
}

main().then((code) => process.exit(code)).catch((e) => { console.error("test broke:", e); process.exit(2); });
