import { packager } from '@electron/packager';
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const projectRoot = path.resolve(__dirname, '..');

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg.startsWith('--')) {
      const key = arg.slice(2);
      const val = argv[i + 1] && !argv[i + 1].startsWith('--') ? argv[++i] : 'true';
      out[key] = val;
    }
  }
  return out;
}

const args = parseArgs(process.argv.slice(2));
const platform = args.platform || process.platform; // win32 | darwin | linux
const arch = args.arch || process.arch; // x64 | arm64
const backendDir = path.resolve(args.backend || path.join(projectRoot, 'dist', 'hnfnu-monitor'));
const outDir = path.resolve(args.out || path.join(projectRoot, 'dist', 'electron'));

if (!fs.existsSync(backendDir)) {
  console.error(`Backend directory does not exist: ${backendDir}`);
  process.exit(1);
}

const stagingDir = path.join(outDir, '_staging');
fs.rmSync(stagingDir, { recursive: true, force: true });
fs.mkdirSync(stagingDir, { recursive: true });

// Minimal clean app folder (no devDependencies / node_modules needed by main.js)
fs.copyFileSync(path.join(__dirname, 'main.js'), path.join(stagingDir, 'main.js'));
fs.copyFileSync(path.join(__dirname, 'preload.js'), path.join(stagingDir, 'preload.js'));
const pkg = JSON.parse(fs.readFileSync(path.join(__dirname, 'package.json'), 'utf-8'));
const appVersion = args.version || pkg.version;
const prodPkg = {
  name: pkg.name,
  productName: pkg.productName,
  version: appVersion,
  description: pkg.description,
  author: 'hnfnu-monitor',
  main: 'main.js',
};
fs.writeFileSync(path.join(stagingDir, 'package.json'), JSON.stringify(prodPkg, null, 2));

const electronPkg = JSON.parse(
  fs.readFileSync(path.join(__dirname, 'node_modules', 'electron', 'package.json'), 'utf-8')
);
const electronVersion = electronPkg.version;

const backendStage = path.join(outDir, '_backend_stage', 'backend', 'hnfnu-monitor');
fs.rmSync(path.join(outDir, '_backend_stage'), { recursive: true, force: true });
fs.mkdirSync(path.dirname(backendStage), { recursive: true });
fs.cpSync(backendDir, backendStage, { recursive: true, verbatimSymlinks: true });
if (platform !== 'win32') {
  const backendBin = path.join(backendStage, 'hnfnu-monitor');
  if (fs.existsSync(backendBin)) {
    fs.chmodSync(backendBin, 0o755);
  }
}

const extraResources = [path.join(outDir, '_backend_stage', 'backend')];
const pngIcon = path.join(projectRoot, 'packaging', 'app.png');
if (fs.existsSync(pngIcon)) {
  extraResources.push(pngIcon);
}

const icnsIcon = path.join(projectRoot, 'packaging', 'app.icns');
const iconOption = platform === 'win32'
  ? path.join(projectRoot, 'packaging', 'app.ico')
  : platform === 'darwin'
    ? (fs.existsSync(icnsIcon) ? icnsIcon : undefined)
    : (fs.existsSync(pngIcon) ? pngIcon : undefined);

const appPaths = await packager({
  dir: stagingDir,
  name: 'hnfnu-monitor-electron',
  executableName: 'hnfnu-monitor-electron',
  platform,
  arch,
  electronVersion,
  out: outDir,
  overwrite: true,
  asar: false,
  icon: iconOption,
  appBundleId: platform === 'darwin' ? 'edu.hnfnu.monitor' : undefined,
  extraResource: extraResources,
  appVersion,
});

fs.rmSync(stagingDir, { recursive: true, force: true });
fs.rmSync(path.join(outDir, '_backend_stage'), { recursive: true, force: true });

console.log('PACKAGED_APP_DIR=' + appPaths[0]);
