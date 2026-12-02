// The service port may change on restart. Remember navigation in the workspace.
window.desktopDraft = (() => {
  let current = null;
  let pending = Promise.resolve();

  function store(sessionId, end) {
    const write = pending.then(async () => {
      const response = await fetch('/api/desktop-session', {
        method: 'POST', keepalive: true, credentials: 'same-origin',
        headers: {'Content-Type': 'application/json', 'X-Glassbox-Token': BOOT.token},
        body: JSON.stringify({session_id: sessionId, end})
      });
      const result = await response.json();
      if (!response.ok) throw Error(result.error || '无法记录上次打开的草稿');
      BOOT.lastSession = result.lastSession;
    });
    pending = write.catch(() => {});
    return write;
  }

  return {
    last(browserKey) {
      if (Object.hasOwn(BOOT, 'lastSession')) return BOOT.lastSession;
      try { return localStorage.getItem(browserKey); } catch { return null; }
    },
    opened(id) {
      if (id === current) return;
      current = id;
      store(id, false).catch(error => {
        if (current === id) {
          current = null;
          notice('未能记录上次打开的草稿，可从最近任务继续。' + error.message, true);
        }
      });
    },
    async ended(id) {
      await store(id, true);
      if (current === id) current = null;
    }
  };
})();
