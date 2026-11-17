// Small helpers shared by the phone pages. No framework, no build.
(function () {
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];

  let toastTimer;
  function toast(text, bad) {
    let t = $('.toast');
    if (!t) { t = document.createElement('div'); t.className = 'toast'; document.body.appendChild(t); }
    t.textContent = text;
    t.classList.toggle('bad', !!bad);
    t.classList.add('on');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => t.classList.remove('on'), 2600);
  }

  function nice(detail) {
    if (!detail) return 'Something went wrong';
    if (typeof detail === 'string') return detail.charAt(0).toUpperCase() + detail.slice(1);
    if (Array.isArray(detail)) return 'Check the form';
    return String(detail);
  }

  async function api(method, url, body) {
    const opt = { method, headers: {}, credentials: 'same-origin' };
    if (body !== undefined) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
    let r;
    try { r = await fetch(url, opt); } catch (e) { throw new Error('No connection'); }
    let data = null;
    try { data = await r.json(); } catch (e) { /* empty */ }
    if (!r.ok) {
      const err = new Error(nice(data && (data.detail || data.error)));
      err.status = r.status;
      throw err;
    }
    return data;
  }

  // Multipart upload with progress. onProgress(fraction 0..1, or -1 while the server works).
  function upload(url, form, onProgress) {
    return new Promise((resolve, reject) => {
      const x = new XMLHttpRequest();
      x.open('POST', url);
      x.withCredentials = true;
      x.upload.onprogress = (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); };
      x.upload.onload = () => onProgress(-1);
      x.onload = () => {
        let data = null;
        try { data = JSON.parse(x.responseText); } catch (e) { /* not json */ }
        if (x.status >= 200 && x.status < 300 && !(data && data.error)) resolve(data);
        else {
          const err = new Error(nice(data && (data.error || data.detail)) || 'Upload failed');
          err.status = x.status;
          reject(err);
        }
      };
      x.onerror = () => reject(new Error('No connection'));
      x.send(form);
    });
  }

  // Busy state on a button while a promise runs.
  async function busy(btn, label, fn) {
    const old = btn.innerHTML;
    btn.disabled = true;
    if (label) btn.textContent = label;
    try { return await fn(); } finally { btn.disabled = false; btn.innerHTML = old; }
  }

  window.S = { $, $$, toast, api, upload, busy };
})();
