const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('hnfnuDesktop', {
  isDesktop: true,
  showEamsView: (bounds, url) => ipcRenderer.invoke('eams:show', { bounds, url }),
  hideEamsView: () => ipcRenderer.invoke('eams:hide'),
  setEamsBounds: (bounds) => ipcRenderer.invoke('eams:bounds', bounds),
  navigateEams: (url) => ipcRenderer.invoke('eams:navigate', url),
  reloadEams: () => ipcRenderer.invoke('eams:reload'),
  eamsBack: () => ipcRenderer.invoke('eams:back'),
  getEmbeddedSession: () => ipcRenderer.invoke('eams:get-session-data'),
  onEamsState: (listener) => {
    if (typeof listener !== 'function') return () => {};
    const wrapped = (_event, payload) => listener(payload);
    ipcRenderer.on('eams:state', wrapped);
    return () => ipcRenderer.removeListener('eams:state', wrapped);
  },
});
