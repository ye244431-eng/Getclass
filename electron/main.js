const { app, BrowserWindow, WebContentsView, dialog, ipcMain, session, shell } = require('electron');
const { spawn, spawnSync } = require('child_process');
const http = require('http');
const net = require('net');
const path = require('path');
const fs = require('fs');

const EAMS_HOME_URL = 'https://jwgl.hnfnu.edu.cn:9080/eams/home.action';
const EAMS_PARTITION = 'persist:hnfnu-eams';

let mainWindow = null;
let eamsView = null;
let eamsVisible = false;
let eamsLoaded = false;
let backendProcess = null;
let backendReady = false;
let quitting = false;
let cleanupDone = false;
let capturedUrls = {
  course_list_url: '',
  course_count_url: '',
};

const ALLOWED_QR_HOSTS = new Set([
  'open.weixin.qq.com',
  'lp.open.weixin.qq.com',
  'open.work.weixin.qq.com',
  'login.work.weixin.qq.com',
]);

function isAllowedSchoolUrl(rawUrl) {
  try {
    const parsed = new URL(rawUrl);
    const host = (parsed.hostname || '').toLowerCase();
    if (!host) return false;
    if (host === 'jwgl.hnfnu.edu.cn') return parsed.protocol === 'https:';
    if (ALLOWED_QR_HOSTS.has(host)) return parsed.protocol === 'https:';
    return host.endsWith('.hnfnu.edu.cn') && parsed.protocol === 'https:';
  } catch (_) {
    return false;
  }
}

function isCourseSelectionUrl(rawUrl) {
  try {
    const parsed = new URL(rawUrl);
    return (
      parsed.protocol === 'https:' &&
      parsed.hostname.toLowerCase() === 'jwgl.hnfnu.edu.cn' &&
      parsed.port === '9080' &&
      parsed.pathname.startsWith('/eams/stdElectCourse')
    );
  } catch (_) {
    return false;
  }
}

function findFreePort(startPort = 8765) {
  return new Promise((resolve) => {
    const tryPort = (port) => {
      const server = net.createServer();
      server.unref();
      server.on('error', () => {
        if (port < startPort + 50) tryPort(port + 1);
        else {
          const fallback = net.createServer();
          fallback.listen(0, '127.0.0.1', () => {
            const addr = fallback.address();
            fallback.close(() => resolve(addr.port));
          });
        }
      });
      server.listen(port, '127.0.0.1', () => {
        server.close(() => resolve(port));
      });
    };
    tryPort(startPort);
  });
}

function resolveBackendCommand() {
  const exeName = process.platform === 'win32' ? 'hnfnu-monitor.exe' : 'hnfnu-monitor';
  if (app.isPackaged) {
    const packagedExe = path.join(process.resourcesPath, 'backend', 'hnfnu-monitor', exeName);
    if (fs.existsSync(packagedExe)) {
      return { command: packagedExe, args: [] };
    }
  }
  const localDist = path.join(__dirname, '..', 'dist', 'hnfnu-monitor', exeName);
  if (fs.existsSync(localDist)) {
    return { command: localDist, args: [] };
  }
  const pyScript = path.join(__dirname, '..', 'main.py');
  return { command: process.platform === 'win32' ? 'python' : 'python3', args: [pyScript] };
}

function waitForBackend(port, timeoutMs = 25000) {
  const deadline = Date.now() + timeoutMs;
  return new Promise((resolve, reject) => {
    const check = () => {
      if (backendProcess && backendProcess.exitCode !== null) {
        return reject(new Error(`后端进程意外退出（退出码 ${backendProcess.exitCode}）`));
      }
      const req = http.get(`http://127.0.0.1:${port}/api/state`, (res) => {
        res.resume();
        if (res.statusCode === 200) {
          resolve();
        } else if (Date.now() < deadline) {
          setTimeout(check, 200);
        } else {
          reject(new Error(`后端返回异常状态码 ${res.statusCode}`));
        }
      });
      req.setTimeout(1500, () => req.destroy());
      req.on('error', () => {
        if (Date.now() < deadline) setTimeout(check, 200);
        else reject(new Error('等待本地监控服务启动超时'));
      });
    };
    check();
  });
}

function stopBackend() {
  if (!backendProcess || backendProcess.killed || backendProcess.exitCode !== null) {
    backendProcess = null;
    return Promise.resolve();
  }
  const proc = backendProcess;
  backendProcess = null;
  if (process.platform === 'win32') {
    try {
      spawnSync('taskkill', ['/PID', String(proc.pid), '/T'], { windowsHide: true, timeout: 1500 });
      if (proc.exitCode === null) {
        spawnSync('taskkill', ['/PID', String(proc.pid), '/T', '/F'], { windowsHide: true, timeout: 3000 });
      }
    } catch (_) {}
    return Promise.resolve();
  }
  return new Promise((resolve) => {
    let settled = false;
    const finish = () => {
      if (settled) return;
      settled = true;
      clearTimeout(killTimer);
      resolve();
    };
    proc.once('exit', finish);
    try {
      proc.kill('SIGTERM');
    } catch (_) {
      finish();
      return;
    }
    const killTimer = setTimeout(() => {
      try {
        if (proc.exitCode === null) proc.kill('SIGKILL');
      } catch (_) {}
      finish();
    }, 1500);
    killTimer.unref();
  });
}

function emitEamsState(extra = {}) {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  const url = eamsView && !eamsView.webContents.isDestroyed() ? eamsView.webContents.getURL() : '';
  const looksLoggedIn = Boolean(
    url &&
    url.startsWith('https://jwgl.hnfnu.edu.cn:9080/eams/') &&
    !url.includes('login')
  );
  mainWindow.webContents.send('eams:state', {
    visible: eamsVisible,
    url,
    loggedIn: looksLoggedIn,
    capturedUrls: { ...capturedUrls },
    ...extra,
  });
}

function sanitizeBounds(bounds) {
  if (!bounds || typeof bounds !== 'object') return null;
  const x = Math.max(0, Math.round(Number(bounds.x) || 0));
  const y = Math.max(0, Math.round(Number(bounds.y) || 0));
  const width = Math.max(0, Math.round(Number(bounds.width) || 0));
  const height = Math.max(0, Math.round(Number(bounds.height) || 0));
  if (width < 40 || height < 40) return null;
  return { x, y, width, height };
}

function ensureEamsView() {
  if (eamsView || !mainWindow || mainWindow.isDestroyed()) return eamsView;
  const eamsSession = session.fromPartition(EAMS_PARTITION);

  eamsSession.webRequest.onBeforeRequest(
    { urls: ['https://jwgl.hnfnu.edu.cn:9080/eams/*'] },
    (details, callback) => {
      try {
        const reqUrl = details.url || '';
        let changed = false;
        if (isCourseSelectionUrl(reqUrl)) {
          if (reqUrl.includes('stdElectCourse!data.action') && capturedUrls.course_list_url !== reqUrl) {
            capturedUrls.course_list_url = reqUrl;
            capturedUrls.course_count_url = '';
            changed = true;
          } else if (reqUrl.includes('stdElectCourse!queryStdCount.action') && capturedUrls.course_count_url !== reqUrl) {
            capturedUrls.course_count_url = reqUrl;
            changed = true;
          }
        }
        if (changed) emitEamsState({ urlCaptured: true });
      } catch (_) {}
      callback({});
    }
  );

  eamsView = new WebContentsView({
    webPreferences: {
      partition: EAMS_PARTITION,
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
    },
  });
  eamsView.setVisible(false);
  mainWindow.contentView.addChildView(eamsView);

  eamsView.webContents.setWindowOpenHandler(({ url: target }) => {
    if (isAllowedSchoolUrl(target)) {
      eamsView.webContents.loadURL(target).catch(() => {});
    }
    return { action: 'deny' };
  });

  eamsView.webContents.on('did-navigate', (_event, navUrl) => {
    const lowered = String(navUrl || '').toLowerCase();
    if (lowered.includes('login') || /stdelectcourse(?:\!index)?\.action(?:$|\?)/i.test(lowered)) {
      capturedUrls = { course_list_url: '', course_count_url: '' };
    }
    emitEamsState();
  });
  eamsView.webContents.on('did-navigate-in-page', () => emitEamsState());
  eamsView.webContents.on('did-finish-load', () => emitEamsState({ finished: true }));
  return eamsView;
}

function registerIpcHandlers() {
  ipcMain.handle('eams:show', async (_event, payload = {}) => {
    const view = ensureEamsView();
    if (!view) return { ok: false };
    const clean = sanitizeBounds(payload.bounds);
    if (clean) view.setBounds(clean);
    view.setVisible(true);
    eamsVisible = true;
    const requestedUrl = typeof payload.url === 'string' && payload.url.trim() ? payload.url.trim() : '';
    if (requestedUrl && isAllowedSchoolUrl(requestedUrl)) {
      eamsLoaded = true;
      await view.webContents.loadURL(requestedUrl).catch(() => {});
    } else if (!eamsLoaded) {
      eamsLoaded = true;
      await view.webContents.loadURL(EAMS_HOME_URL).catch(() => {});
    }
    emitEamsState();
    const finalUrl = view.webContents.isDestroyed() ? '' : view.webContents.getURL();
    return { ok: true, url: finalUrl, capturedUrls: { ...capturedUrls } };
  });

  ipcMain.handle('eams:hide', async () => {
    if (eamsView) eamsView.setVisible(false);
    eamsVisible = false;
    emitEamsState();
    return { ok: true };
  });

  ipcMain.handle('eams:bounds', async (_event, bounds) => {
    if (!eamsView) return { ok: false };
    const clean = sanitizeBounds(bounds);
    if (clean) eamsView.setBounds(clean);
    return { ok: Boolean(clean) };
  });

  ipcMain.handle('eams:navigate', async (_event, targetUrl) => {
    const view = ensureEamsView();
    if (!view) return { ok: false };
    const url = typeof targetUrl === 'string' && isAllowedSchoolUrl(targetUrl.trim())
      ? targetUrl.trim()
      : EAMS_HOME_URL;
    eamsLoaded = true;
    await view.webContents.loadURL(url).catch(() => {});
    emitEamsState();
    const finalUrl = view.webContents.isDestroyed() ? '' : view.webContents.getURL();
    return { ok: true, url: finalUrl };
  });

  ipcMain.handle('eams:reload', async () => {
    if (eamsView && !eamsView.webContents.isDestroyed()) {
      eamsView.webContents.reload();
    }
    return { ok: true };
  });

  ipcMain.handle('eams:back', async () => {
    if (eamsView && !eamsView.webContents.isDestroyed() && eamsView.webContents.canGoBack()) {
      eamsView.webContents.goBack();
    }
    return { ok: true };
  });

  ipcMain.handle('eams:get-session-data', async () => {
    const eamsSession = session.fromPartition(EAMS_PARTITION);
    const urlsToQuery = [EAMS_HOME_URL];
    if (capturedUrls.course_list_url) urlsToQuery.push(capturedUrls.course_list_url);
    const dedup = new Map();
    for (const targetUrl of urlsToQuery) {
      const list = await eamsSession.cookies.get({ url: targetUrl });
      for (const cookie of list) {
        const key = `${cookie.name}\0${cookie.domain || ''}\0${cookie.path || '/'}`;
        dedup.set(key, {
          name: String(cookie.name || ''),
          value: String(cookie.value || ''),
          domain: String(cookie.domain || 'jwgl.hnfnu.edu.cn'),
          path: String(cookie.path || '/'),
        });
      }
    }
    // Sort more specific paths first so flat Cookie headers prefer /eams over / when names collide.
    const schoolCookies = [...dedup.values()].sort((a, b) => b.path.length - a.path.length);
    const cookieHeader = schoolCookies.map((c) => `${c.name}=${c.value}`).join('; ');
    const currentUrl = eamsView && !eamsView.webContents.isDestroyed() ? eamsView.webContents.getURL() : '';
    return {
      cookies: schoolCookies,
      cookieHeader,
      cookieCount: schoolCookies.length,
      capturedUrls: { ...capturedUrls },
      currentUrl,
    };
  });
}

function createWindow(url) {
  const iconCandidate = app.isPackaged
    ? path.join(process.resourcesPath, 'app.png')
    : path.join(__dirname, '..', 'packaging', 'app.png');

  mainWindow = new BrowserWindow({
    width: 1360,
    height: 860,
    minWidth: 960,
    minHeight: 640,
    title: 'hnfnu-monitor · EAMS 选课工作台',
    backgroundColor: '#0f1613',
    autoHideMenuBar: true,
    icon: fs.existsSync(iconCandidate) ? iconCandidate : undefined,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
    },
  });

  mainWindow.webContents.setWindowOpenHandler(({ url: target }) => {
    if (target.startsWith('http://') || target.startsWith('https://')) {
      shell.openExternal(target);
    }
    return { action: 'deny' };
  });

  mainWindow.loadURL(url);
  mainWindow.on('closed', () => {
    eamsView = null;
    eamsVisible = false;
    mainWindow = null;
  });
}

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (mainWindow) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.focus();
    }
  });

  app.whenReady().then(async () => {
    try {
      registerIpcHandlers();
      const port = await findFreePort(8765);
      const { command, args } = resolveBackendCommand();
      const stderrChunks = [];
      backendProcess = spawn(
        command,
        [...args, 'web', '--no-browser', '--host', '127.0.0.1', '--port', String(port)],
        {
          windowsHide: true,
          stdio: ['ignore', 'ignore', 'pipe'],
        }
      );
      if (backendProcess.stderr) {
        backendProcess.stderr.on('data', (chunk) => {
          stderrChunks.push(chunk.toString('utf-8'));
          if (stderrChunks.length > 20) stderrChunks.shift();
        });
      }
      backendProcess.on('exit', (code, signal) => {
        if (!quitting && backendReady) {
          const reason = signal ? `信号 ${signal}` : `退出码 ${code}`;
          dialog.showErrorBox(
            'hnfnu-monitor 后端已退出',
            `本地服务异常退出（${reason}）。\n${stderrChunks.join('').slice(-500)}`
          );
          quitting = true;
          app.quit();
        }
      });

      await waitForBackend(port);
      backendReady = true;
      createWindow(`http://127.0.0.1:${port}/`);
    } catch (error) {
      dialog.showErrorBox('启动失败', String(error && error.message ? error.message : error));
      quitting = true;
      await stopBackend();
      app.quit();
    }
  });

  app.on('before-quit', (event) => {
    quitting = true;
    if (cleanupDone || !backendProcess) return;
    event.preventDefault();
    stopBackend().finally(() => {
      cleanupDone = true;
      app.quit();
    });
  });

  app.on('window-all-closed', () => {
    quitting = true;
    app.quit();
  });
}
